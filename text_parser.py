"""粘贴文本批量解析 —— 把多段招聘信息拆成岗位池记录。

输入示例：
    【腾讯】
    简历请发送至：xxx@163.com
    邮件主题和简历命名格式：姓名+学校+专业

    【经纬创投】
    1.投递邮箱: yyy@mpc.vc
    2.邮件&简历PDF均命名: ...

规则：
1. 独占一行的【公司名】作为新岗位的起始标题（【重要!!】等提示语除外）
2. 没有【公司名】标题时按空行分段
3. 每段用 AI 提取投递邮箱（含抄送地址，合并为直接收件人）、命名格式、岗位
4. AI 填充失败/缺少命名格式时用本地规则兜底，并提示用户检查

本模块不依赖 tkinter，可在后台线程中调用。
"""
import hashlib
import json
import re

import ai_extractor
import excel_parser
from job_pool import STATUS_NEEDS_REVIEW, STATUS_PENDING

DEFAULT_POSITION = "实习生"

# 常见邮箱后缀白名单，避免把 "xxx.comSubject" 这类粘连文本整段当成邮箱
_TLD_PATTERN = (
    r"(?:com|net|org|cn|edu|gov|io|co|ai|me|cc|tv|info|biz|top|xyz|dev|app|"
    r"hk|tw|mo|jp|kr|sg|uk|de|fr|us|ca|au|in|ru|vc|pe|so|site|online|tech|"
    r"club|work|pro|live|store)"
)
EMAIL_RE = re.compile(
    r"[A-Za-z0-9._%+\-]+@(?:[A-Za-z0-9\-]+\.)+" + _TLD_PATTERN
    + r"(?:\.[A-Za-z]{2})?",
    re.IGNORECASE,
)

_HEADER_RE = re.compile(r"^\s*【([^】\n]{1,60})】\s*$")
_NON_COMPANY_HINTS = (
    "重要", "注意", "提示", "备注", "要求", "说明", "福利", "待遇",
    "投递", "简历", "邮件", "附件", "招聘",
)

_FORMAT_LABEL_RE = re.compile(
    r"^(?:邮件主题和简历命名格式|邮件主题及简历命名格式|邮件&简历PDF均命名|"
    r"邮件和简历命名格式|邮件及简历标题|邮件主题|简历命名格式|命名格式|"
    r"简历命名|文件命名|邮件标题|命名要求|Subject|主题)\s*[:：]?\s*",
    re.IGNORECASE,
)
_LABEL_WITH_COLON_RE = re.compile(
    r"(?:邮件主题和简历命名格式|邮件主题及简历命名格式|邮件&简历PDF均命名|"
    r"邮件和简历命名格式|邮件及简历标题|邮件主题|简历命名格式|命名格式|"
    r"简历命名|文件命名|邮件标题|命名要求|Subject|主题)\s*[:：]\s*([^\n]+)",
    re.IGNORECASE,
)
_FORMAT_STOP_RE = re.compile(
    r"[，,。；;]\s*(?:邮件|并|请|有意|附件|正文|注|如|其他|应聘|简历|主题)|"
    r"\s*[-—–]\s*(?:邮件|正文|请|有意|附件)|"
    r"\n"
)
_FORMAT_HINTS_RE = re.compile(
    r"姓名|名字|学校|院校|大学|专业|岗位|职位|年级|电话|手机|邮箱|联系方式|"
    r"到岗|入职|毕业|实习|时长|Name|University|School|College|Major|"
    r"Graduation|Available|Availability|Phone|Email|Duration|Subject",
    re.IGNORECASE,
)


def _match_header(line):
    """整行只有一个【...】时视为公司标题；提示语类标题不算。"""
    m = _HEADER_RE.match(line)
    if not m:
        return None
    name = m.group(1).strip()
    if not name:
        return None
    low = name.lower()
    if low.endswith("!!") or low.endswith("！！"):
        return None
    if low in ("ps", "p.s.", "ps:", "tips"):
        return None
    if any(hint in name for hint in _NON_COMPANY_HINTS):
        return None
    return name


def split_jd_blocks(text):
    """拆分多个招聘信息，返回 [{"index", "company", "text"}, ...]。"""
    text = (text or "").replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        return []

    blocks = []
    current = None
    preamble = []

    def _flush():
        nonlocal current
        if current is not None:
            content = "\n".join(current["lines"]).strip()
            if content:
                blocks.append({"company": current["company"], "text": content})
            current = None

    for line in text.split("\n"):
        header = _match_header(line)
        if header is not None:
            _flush()
            current = {"company": header, "lines": [line]}
        elif current is not None:
            current["lines"].append(line)
        else:
            preamble.append(line)
    _flush()

    if not blocks:
        # 没有【公司】标题：按空行分段
        parts = re.split(r"\n\s*\n+", text.strip())
        blocks = [{"company": "", "text": part.strip()}
                  for part in parts if part.strip()]
    else:
        pre = "\n".join(preamble).strip()
        if pre and EMAIL_RE.search(pre):
            blocks.insert(0, {"company": "", "text": pre})

    return [
        {"index": i, "company": block["company"], "text": block["text"]}
        for i, block in enumerate(blocks, 1)
    ]


def _clean_format(fmt):
    """去掉“邮件主题和简历命名格式：”等引导词和尾部附加说明。"""
    s = str(fmt or "").strip()
    s = re.sub(r"^\s*\d+\s*[.、)）]\s*", "", s)
    s = s.strip("\"'“”‘’「」『』 \t")
    for _ in range(3):
        new = _FORMAT_LABEL_RE.sub("", s, count=1).strip()
        if new == s:
            break
        s = new
    s = _FORMAT_STOP_RE.split(s)[0]
    return s.strip().strip("，,。；;、 ")


def _looks_like_format(s):
    if not s or len(s) > 120:
        return False
    return bool(_FORMAT_HINTS_RE.search(s))


def _regex_naming_format(text):
    """AI 未返回命名格式时，从原文按标签行兜底提取。"""
    for m in _LABEL_WITH_COLON_RE.finditer(text):
        cand = _clean_format(m.group(1))
        if _looks_like_format(cand):
            return cand
    return ""


def _collect_emails(info, text):
    """合并投递邮箱与抄送邮箱（去重、校验确实出现在原文中）。"""
    found = []
    seen = set()
    text_low = text.lower()
    for value in (info.get("email", ""), info.get("cc", "")):
        for addr in EMAIL_RE.findall(str(value or "")):
            low = addr.lower()
            if low in seen or low not in text_low:
                continue
            seen.add(low)
            found.append(addr)
    if not found:
        for addr in EMAIL_RE.findall(text):
            low = addr.lower()
            if low not in seen:
                seen.add(low)
                found.append(addr)
    return found


def with_job_context(user_info, company="", position=""):
    info = dict(user_info or {})
    info["company"] = company or ""
    info["position"] = position or ""
    return info


def fill_sig(user_info):
    """个人信息 + 公司/岗位的签名，用于判断预填充结果是否仍有效。"""
    blob = json.dumps(user_info or {}, ensure_ascii=False, sort_keys=True,
                      default=str)
    return hashlib.sha1(blob.encode("utf-8")).hexdigest()


def _parse_block(block, ai_config, user_info=None, corrections=None):
    text = block["text"]
    label = block.get("company") or f"第{block.get('index', 1)}段"
    warnings = []

    info = {"email": "", "cc": "", "naming_format": "", "company": "", "position": ""}
    try:
        info = ai_extractor.extract_info_ai(text, ai_config) or info
    except Exception as exc:
        warnings.append(f"{label}：AI 解析失败（{exc}），已改用本地规则提取，请检查结果")

    company = ((block.get("company") or "").strip()
               or str(info.get("company") or "").strip() or "未知公司")
    position = str(info.get("position") or "").strip() or DEFAULT_POSITION
    naming_format = _clean_format(info.get("naming_format"))
    if not naming_format:
        naming_format = _regex_naming_format(text)
    emails = _collect_emails(info, text)

    raw = {
        "company": company,
        "positions": [position],
        "emails": emails,
        "naming_format": naming_format,
        "jd_text": text,
        "city": [],
        "remote": False,
        "other_channels": "",
        "channel_type": "email",
        "deadline": "",
        "confidence": 0.9,
    }
    job = excel_parser.validate_job(
        raw, text, {"sheet": "", "row": block.get("index", 1)},
        source_path="粘贴文本",
    )
    # 抄送地址已并入收件人：全部作为直接收件人发送，不再视为需确认项
    job["emails"] = emails
    job["email_mode"] = "all"
    job["source_file"] = "粘贴文本"
    job["source_sheet"] = ""
    if emails:
        job["flags"] = [
            flag for flag in (job.get("flags") or [])
            if flag not in ("multi_email", "multi_position", "low_confidence",
                            "missing_email", "missing_position")
        ]
        job["status"] = STATUS_PENDING
    else:
        job["status"] = STATUS_NEEDS_REVIEW
    if not naming_format:
        warnings.append(f"{label}：未识别到命名格式，发送时将使用默认命名")

    # 预填充命名格式（发送时若个人信息未变可直接使用，避免发送时卡界面）
    filled = ""
    sig = ""
    if naming_format and user_info is not None:
        ui = with_job_context(user_info, company, position)
        sig = fill_sig(ui)
        try:
            filled = (ai_extractor.fill_template_ai(
                naming_format, ui, ai_config, corrections, text) or "").strip()
        except Exception as exc:
            warnings.append(f"{label}：AI 填充失败（{exc}），发送时将用本地规则填充")
    job["filled_naming_format"] = filled
    job["fill_sig"] = sig
    return job, warnings


def parse_text(text, ai_config, user_info=None, progress=None):
    """解析粘贴的多段招聘信息。返回 {"ok", "jobs", "errors", "warnings", "blocks"}。"""
    blocks = split_jd_blocks(text)
    if not blocks:
        return {"ok": False, "jobs": [], "errors": ["没有识别到招聘信息"],
                "warnings": [], "blocks": 0}

    try:
        corrections = ai_extractor.load_corrections()
    except Exception:
        corrections = []

    jobs, errors, warnings = [], [], []
    for i, block in enumerate(blocks, 1):
        label = block.get("company") or f"第{i}段"
        if progress:
            progress(f"正在解析 [{label}]（{i}/{len(blocks)}）…")
        try:
            job, block_warnings = _parse_block(
                block, ai_config, user_info, corrections)
        except Exception as exc:
            errors.append(f"{label}：{exc}")
            continue
        jobs.append(job)
        warnings.extend(block_warnings)

    return {"ok": bool(jobs), "jobs": jobs, "errors": errors,
            "warnings": warnings, "blocks": len(blocks)}
