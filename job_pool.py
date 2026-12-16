"""岗位池 —— 持久化、去重、状态管理。

岗位池保存在 exe/源码同目录下的 jobs.json，结构为：
    {"version": 1, "jobs": [ {...}, ... ]}

本模块不依赖 tkinter，可在后台线程/测试中安全使用。
"""
import hashlib
import json
import os
import re
import tempfile
from datetime import datetime

EMAIL_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")

# 岗位状态
STATUS_PENDING = "pending"          # 待投
STATUS_NEEDS_REVIEW = "needs_review"  # 需确认
STATUS_QUEUED = "queued"            # 排队中
STATUS_SENDING = "sending"          # 发送中（预留）
STATUS_SENT = "sent"                # 已投
STATUS_FAILED = "failed"            # 发送失败
STATUS_SKIPPED = "skipped"          # 不可投/重复/用户跳过

STATUS_LABELS = {
    STATUS_PENDING: "待投",
    STATUS_NEEDS_REVIEW: "需确认",
    STATUS_QUEUED: "排队中",
    STATUS_SENDING: "发送中",
    STATUS_SENT: "已投",
    STATUS_FAILED: "失败",
    STATUS_SKIPPED: "不可投",
}

# 会阻止直接批量发送的标记（other_channel 只提示、不阻塞：有邮箱仍可投）
BLOCKING_FLAGS = {"multi_position", "multi_email", "missing_email",
                  "missing_position", "low_confidence", "parse_error"}

# AI 岗位归类的缓存格式版本；prompt/字段调整时 +1 让旧结果自动失效
AI_CLASSIFY_VERSION = 1
TYPE_UNCLASSIFIED = "__unclassified__"

# 关键词筛选的同义词扩展，让「行研」也能搜到 AI 标注为「行业研究」的岗位
KEYWORD_ALIASES = {
    "行研": ("行业研究",),
    "行业研究": ("行研",),
    "投研": ("投资分析", "行业研究"),
    "投资分析": ("投研",),
    "数分": ("数据分析",),
    "数据分析": ("数分",),
    "hr": ("人力资源",),
    "人力资源": ("hr", "人力"),
    "新媒体": ("内容运营",),
    "内容运营": ("新媒体",),
}

FLAG_LABELS = {
    "multi_position": "多个岗位",
    "multi_email": "多个邮箱",
    "other_channel": "含其他投递方式",
    "missing_email": "缺少邮箱",
    "missing_position": "缺少岗位",
    "low_confidence": "识别置信度低",
    "parse_error": "解析失败",
    "history_duplicate": "历史已投过",
    "duplicate": "重复岗位",
    "email_position_map": "邮箱与岗位对应",
}


# ---------------------------------------------------------------------------
# 基础工具
# ---------------------------------------------------------------------------

def _norm(text):
    """归一化用于比较的文本：去空白、标点、大小写。"""
    if not text:
        return ""
    text = str(text).lower()
    return re.sub(r"[\s\-_/\\（）()【】\[\]《》<>，,。.、;；:：]+", "", text)


def split_emails(value):
    """从字符串/列表里提取邮箱，去重保序，统一小写。"""
    if isinstance(value, (list, tuple)):
        items = list(value)
    elif not value:
        return []
    else:
        items = re.split(r"[,;，；、\s]+", str(value))
    result = []
    for item in items:
        for email in EMAIL_RE.findall(str(item)):
            email = email.lower()
            if email not in result:
                result.append(email)
    return result


def make_job_id(company, positions, emails, jd_text=""):
    """稳定的岗位 ID：邮箱 + 公司 + 首个岗位；全部为空时退回 JD 哈希。"""
    emails = split_emails(emails)
    positions = positions or []
    primary_position = positions[0] if positions else ""
    key = "|".join([
        ",".join(sorted(emails)),
        _norm(company),
        _norm(primary_position),
    ])
    if not key.replace("|", ""):
        key = _norm(jd_text[:500])
    if not key:
        key = datetime.now().isoformat()
    return hashlib.sha1(key.encode("utf-8")).hexdigest()[:16]


def job_content_hash(job):
    """岗位语义内容哈希：公司 + 岗位 + JD 原文。用于 AI 归类缓存失效判断。"""
    if not job:
        return ""
    positions = [
        str(p).strip() for p in (job.get("positions") or []) if str(p).strip()
    ]
    text = "\n".join([
        str(job.get("company", "") or "").strip(),
        "、".join(positions),
        str(job.get("jd_text", "") or ""),
    ])
    text = re.sub(r"[ \t\r\f\v]+", " ", text).strip()
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def ai_types_fresh(job):
    """归类结果是否仍然对应当前岗位内容。"""
    if not job or not job.get("ai_types"):
        return False
    if job.get("ai_types_hash") != job_content_hash(job):
        return False
    try:
        version = int(job.get("ai_types_version", 0))
    except (TypeError, ValueError):
        version = 0
    return version == AI_CLASSIFY_VERSION


def fresh_ai_types(job):
    """返回仍然有效的 AI 类型标签，过期或缺失时返回 []。"""
    return list(job.get("ai_types") or []) if ai_types_fresh(job) else []


def is_sendable(job):
    """是否允许勾选/发送。"""
    if not job:
        return False
    if job.get("status") != STATUS_PENDING:
        return False
    if not split_emails(job.get("emails")):
        return False
    positions = job.get("selected_positions") or job.get("positions") or []
    return bool(positions)


def _history_index(records):
    """构建历史记录的 (邮箱, 岗位) 索引，用于交叉去重。"""
    index = set()
    for record in records or []:
        position = _norm(record.get("position", ""))
        if not position:
            continue
        for email in split_emails(record.get("email", "")):
            index.add((email, position))
    return index


def _pool_index(jobs):
    index = set()
    for job in jobs or []:
        positions = job.get("selected_positions") or job.get("positions") or []
        norm_positions = {_norm(p) for p in positions if p}
        for email in split_emails(job.get("emails", [])):
            for position in norm_positions:
                index.add((email, position))
    return index


def _atomic_write_json(path, data):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".jobs-", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            try:
                os.remove(tmp)
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 岗位池
# ---------------------------------------------------------------------------

class JobPool:
    def __init__(self, path):
        self.path = path
        self.jobs = []
        self.load()

    def load(self):
        try:
            with open(self.path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (FileNotFoundError, json.JSONDecodeError, OSError):
            self.jobs = []
            return
        if isinstance(data, dict):
            jobs = data.get("jobs", [])
        elif isinstance(data, list):
            jobs = data
        else:
            jobs = []
        self.jobs = [j for j in jobs if isinstance(j, dict)]
        # 兼容旧数据：补齐缺失字段
        for job in self.jobs:
            job.setdefault("status", STATUS_PENDING)
            job.setdefault("emails", [])
            job.setdefault("positions", [])
            job.setdefault("city", [])
            job.setdefault("flags", [])
            job.setdefault("selected_positions", [])
            job.setdefault("email_mode", "unresolved")

    def save(self):
        _atomic_write_json(self.path, {"version": 1, "jobs": self.jobs})

    def all(self):
        return self.jobs

    def get(self, job_id):
        for job in self.jobs:
            if job.get("id") == job_id:
                return job
        return None

    def update(self, job_id, **fields):
        job = self.get(job_id)
        if not job:
            return None
        job.update(fields)
        return job

    def remove(self, job_id):
        before = len(self.jobs)
        self.jobs = [j for j in self.jobs if j.get("id") != job_id]
        return len(self.jobs) != before

    def add_many(self, new_jobs, history_records=None):
        """批量加入岗位，自动去重。

        返回 (added, duplicate_pool, history_duplicate)。
        - 池内重复：直接跳过，不改变已有数据
        - 历史已投过：仍然加入，但标记为 skipped + history_duplicate，方便用户看到
        """
        existing_ids = {j.get("id") for j in self.jobs}
        pool_index = _pool_index(self.jobs)
        history_index = _history_index(history_records)
        added = duplicate_pool = history_duplicate = 0

        for job in new_jobs:
            job_id = job.get("id") or make_job_id(
                job.get("company", ""), job.get("positions", []),
                job.get("emails", []), job.get("jd_text", ""),
            )
            job["id"] = job_id

            if job_id in existing_ids:
                duplicate_pool += 1
                continue

            emails = split_emails(job.get("emails", []))
            positions = job.get("positions") or []
            norm_positions = {_norm(p) for p in positions if p}
            keys = {(email, pos) for email in emails for pos in norm_positions}

            # 与岗位池交叉去重
            if keys & pool_index:
                duplicate_pool += 1
                continue

            # 与历史投递记录交叉去重
            if keys & history_index:
                flags = set(job.get("flags", []))
                flags.add("history_duplicate")
                job["flags"] = sorted(flags)
                job["status"] = STATUS_SKIPPED
                job["skip_reason"] = "历史记录中已投递过该岗位"
                history_duplicate += 1

            self.jobs.append(job)
            existing_ids.add(job_id)
            pool_index |= keys
            added += 1

        return added, duplicate_pool, history_duplicate

    def counts(self):
        result = {
            "total": len(self.jobs),
            "pending": 0,
            "needs_review": 0,
            "sent": 0,
            "failed": 0,
            "skipped": 0,
            "queued": 0,
        }
        for job in self.jobs:
            status = job.get("status", STATUS_PENDING)
            if status in result:
                result[status] += 1
        return result

    def cities(self):
        cities = {}
        for job in self.jobs:
            for city in job.get("city", []) or []:
                if city:
                    cities[city] = cities.get(city, 0) + 1
        return sorted(cities.items(), key=lambda kv: (-kv[1], kv[0]))

    def filter(self, city_filter=None, keyword="", only_remote=False,
               only_unsubmitted=False, only_review=False,
               type_filter=None, match_ids=None):
        """按界面筛选条件返回岗位，保持导入顺序。

        type_filter: AI 类型标签集合，多选为 OR；TYPE_UNCLASSIFIED 命中未归类岗位。
        match_ids:   自定义方向的 AI 匹配结果集合；非 None 时只保留集合内岗位。
        """
        city_filter = set(city_filter or [])
        type_filter = set(type_filter or [])
        selected_types = type_filter - {TYPE_UNCLASSIFIED}
        include_unclassified = TYPE_UNCLASSIFIED in type_filter
        keyword = (keyword or "").strip().lower()
        result = []
        for job in self.jobs:
            status = job.get("status", STATUS_PENDING)

            if only_review and status != STATUS_NEEDS_REVIEW:
                continue
            if only_unsubmitted and status in (STATUS_SENT, STATUS_SKIPPED):
                continue
            if only_remote and not job.get("remote"):
                continue

            job_cities = set(job.get("city", []) or [])
            if city_filter and not (job_cities & city_filter):
                continue

            if match_ids is not None and job.get("id") not in match_ids:
                continue

            job_types = fresh_ai_types(job)
            if type_filter:
                matched = bool(set(job_types) & selected_types)
                if include_unclassified and not job_types:
                    matched = True
                if not matched:
                    continue

            if keyword:
                haystack_parts = [
                    str(job.get("company", "")),
                    " ".join(job.get("positions", []) or []),
                    " ".join(job.get("city", []) or []),
                    str(job.get("jd_text", "")),
                    " ".join(job_types),
                    str(job.get("ai_summary", "") or "") if job_types else "",
                ]
                haystack = " ".join(haystack_parts).lower()
                terms = [keyword]
                for alias in KEYWORD_ALIASES.get(keyword, ()):
                    if alias not in terms:
                        terms.append(alias)
                if not any(term in haystack for term in terms):
                    continue

            result.append(job)
        return result


# ---------------------------------------------------------------------------
# 历史记录当天计数
# ---------------------------------------------------------------------------

def count_sent_today(records, date_prefix=None):
    date_prefix = date_prefix or datetime.now().strftime("%Y-%m-%d")
    total = 0
    for record in records or []:
        if str(record.get("time", "")).startswith(date_prefix):
            total += 1
    return total
