"""批量发送调度器 —— 分批、限速、冷却、暂停/取消/断点恢复。

安全设计：
- 串行发送，每封之间 30~60 秒随机间隔
- 均分批次（31 -> 16+15，65 -> 22+22+21），批间冷却
- 单封非致命失败重试 2 次（3 秒 / 6 秒退避）；风控类错误立即暂停，不重试
- 连续失败 3 封或命中邮箱服务商风控关键字 → 自动暂停
- 进度实时写 batch_state.json（不含授权码等敏感信息），重启后可继续
- 所有等待都按绝对时间戳计算，电脑休眠唤醒后不会乱套
"""
import datetime as _dt
import itertools
import json
import os
import random
import re
import shutil
import tempfile
import threading
import time

# 命中这些关键字说明触发了邮箱服务商风控/认证问题，应立即暂停整批
FATAL_PATTERNS = (
    "554", "dt:spm", "421", "too many", "rate limit", "throttl",
    "authentication", "authorization", "login", "认证", "5.7.", "rejected",
)


# ---------------------------------------------------------------------------
# 计划计算
# ---------------------------------------------------------------------------

def split_batches(total, batch_size):
    """把 total 封均分成 ceil(total/batch_size) 批。

    30 -> [30]
    31 -> [16, 15]
    60 -> [30, 30]
    65 -> [22, 22, 21]
    """
    if total <= 0:
        return []
    batch_size = max(1, int(batch_size or 1))
    batch_count = (total + batch_size - 1) // batch_size
    base, remainder = divmod(total, batch_count)
    return [base + (1 if i < remainder else 0) for i in range(batch_count)]


def estimate_seconds(total, batch_size, interval_min, interval_max, cooldown_minutes):
    """粗略估算总耗时（秒）。"""
    if total <= 0:
        return 0
    batches = split_batches(total, batch_size)
    avg_interval = (float(interval_min) + float(interval_max)) / 2.0
    cooldown = max(0, len(batches) - 1) * float(cooldown_minutes) * 60
    return total * avg_interval + cooldown


def format_duration(seconds):
    seconds = max(0, int(seconds))
    hours, rem = divmod(seconds, 3600)
    minutes, secs = divmod(rem, 60)
    if hours:
        return f"{hours} 小时 {minutes} 分钟"
    if minutes:
        return f"{minutes} 分钟"
    return f"{secs} 秒"


# ---------------------------------------------------------------------------
# 状态文件
# ---------------------------------------------------------------------------

def load_state(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
    except (FileNotFoundError, json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None
    if not isinstance(data.get("tasks"), list) or not data["tasks"]:
        return None
    return data


def delete_state(path):
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass


def _atomic_write_json(path, data):
    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".batch-", suffix=".tmp", dir=directory)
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


_UNSAFE_FILENAME = re.compile(r'[\\/:*?"<>|\r\n\t]+')


def sanitize_filename(name, fallback="简历"):
    name = _UNSAFE_FILENAME.sub("_", str(name or "")).strip(" ._")
    return name or fallback


# ---------------------------------------------------------------------------
# 发送器
# ---------------------------------------------------------------------------

class BatchSender:
    def __init__(self, tasks, params, send_func, state_path, event_cb,
                 resume_state=None):
        """
        tasks: [{"job_id","to","subject","company","position",
                 "naming_fmt","target_filename","jd_text",...}]
        params: {"sender","auth","cc","body","resume_path","resumes_dir",
                 "interval_min","interval_max","batch_size","cooldown_minutes",
                 "quiet_hours"}
        send_func: main.send_email 签名的函数
        event_cb: 回调，参数是 dict（从后台线程调用，UI 需用队列接收）
        resume_state: 之前 load_state() 的结果；传入则从断点继续
        """
        self.tasks = list(tasks)
        self.params = dict(params)
        self.send_func = send_func
        self.state_path = state_path
        self.event_cb = event_cb

        self._pause = threading.Event()
        self._cancel = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

        if resume_state:
            self.state = resume_state
            self.tasks = list(resume_state.get("tasks") or [])
            self.state.setdefault("sent_count", 0)
            self.state.setdefault("failed_count", 0)
            if resume_state.get("paused"):
                self._pause.set()
        else:
            now = time.time()
            self.state = {
                "version": 1,
                "created_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "tasks": self.tasks,
                "current_index": 0,
                "next_send_at": now,
                "batch_size": int(self.params.get("batch_size", 30) or 30),
                "params": {
                    "body": self.params.get("body", ""),
                    "cc": self.params.get("cc", ""),
                    "resume_path": self.params.get("resume_path", ""),
                    "resumes_dir": self.params.get("resumes_dir", ""),
                    "interval_min": self.params.get("interval_min", 30),
                    "interval_max": self.params.get("interval_max", 60),
                    "cooldown_minutes": self.params.get("cooldown_minutes", 20),
                    "quiet_hours": self.params.get("quiet_hours") or {},
                },
                "sent_count": 0,
                "failed_count": 0,
                "paused": False,
            }

    # -- 对外控制 ---------------------------------------------------------

    def start(self):
        if self._thread and self._thread.is_alive():
            return
        # 先落盘，保证即使第一封之前崩溃/关软件也能恢复
        self._save_state()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="BatchSender")
        self._thread.start()

    def pause(self):
        self._pause.set()
        self.state["paused"] = True
        self._save_state()

    def resume(self):
        self._pause.clear()
        self.state["paused"] = False
        self._save_state()

    def cancel(self):
        self._cancel.set()
        self._pause.clear()

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())

    def is_paused(self):
        return self._pause.is_set()

    # -- 内部 -------------------------------------------------------------

    def _emit(self, event):
        if not self.event_cb:
            return
        try:
            self.event_cb(event)
        except Exception:
            pass

    def _save_state(self):
        try:
            with self._lock:
                _atomic_write_json(self.state_path, self.state)
        except Exception:
            pass

    def _wait(self, seconds):
        """可暂停/取消的等待。暂停时倒计时冻结，恢复后继续。"""
        if seconds <= 0:
            return not self._cancel.is_set()
        end = time.time() + seconds
        while True:
            if self._cancel.is_set():
                return False
            if self._pause.is_set():
                paused_at = time.time()
                while self._pause.is_set():
                    if self._cancel.is_set():
                        return False
                    time.sleep(0.2)
                end += time.time() - paused_at
                continue
            remaining = end - time.time()
            if remaining <= 0:
                return True
            time.sleep(min(0.5, remaining))

    def _quiet_wait_seconds(self):
        quiet = self.params.get("quiet_hours") or {}
        if not quiet.get("enabled"):
            return 0
        try:
            start = int(quiet.get("start", 20))
            end = int(quiet.get("end", 8))
        except (TypeError, ValueError):
            return 0
        if start == end:
            return 0

        now = _dt.datetime.now()
        hour = now.hour

        def inside(h):
            if start < end:
                return start <= h < end
            return h >= start or h < end

        if not inside(hour):
            return 0

        base = now.replace(minute=0, second=0, microsecond=0)
        if start < end:
            target = base.replace(hour=end)
        elif hour >= start:
            target = (base + _dt.timedelta(days=1)).replace(hour=end)
        else:
            target = base.replace(hour=end)
        return max(0.0, (target - now).total_seconds())

    def _max_attempts(self):
        try:
            return max(1, int(self.params.get("max_attempts", 3)))
        except (TypeError, ValueError):
            return 1

    def _retry_delay(self, attempt):
        """第 attempt 次失败后的退避秒数（默认 3s、6s）。"""
        raw = self.params.get("retry_backoff_seconds")
        if raw is None:
            delays = [3.0, 6.0]
        elif isinstance(raw, (int, float)):
            delays = [float(raw)]
        else:
            try:
                delays = [float(x) for x in raw]
            except (TypeError, ValueError):
                delays = [3.0, 6.0]
        if not delays:
            return 0.0
        return max(0.0, delays[min(max(0, attempt - 1), len(delays) - 1)])

    @staticmethod
    def _is_fatal(error):
        lowered = (error or "").lower()
        if any(pattern in lowered for pattern in FATAL_PATTERNS):
            return True
        # 本地原因（简历被移动/删除）：重试没有意义，直接暂停
        return "简历文件不存在" in (error or "")

    def _send_one(self, task, sender, auth, body, cc, idx, total):
        """带重试地发送一封，返回 (ok, error, fatal)。"""
        attempts = self._max_attempts()
        error = ""
        for attempt in range(1, attempts + 1):
            if self._cancel.is_set():
                return False, error, False
            try:
                attachment = self._prepare_attachment(task)
                self.send_func(
                    sender, auth, task.get("to", ""), task.get("subject", ""),
                    body, attachment, cc,
                )
                return True, "", False
            except Exception as e:
                error = str(e) or e.__class__.__name__
                fatal = self._is_fatal(error)
                if fatal or attempt >= attempts:
                    return False, error, fatal
                delay = self._retry_delay(attempt)
                self._emit({
                    "type": "retry",
                    "task": task,
                    "error": error,
                    "attempt": attempt + 1,
                    "max_attempts": attempts,
                    "delay": delay,
                    "index": idx,
                    "total": total,
                })
                if not self._wait(delay):
                    return False, error, False
        return False, error, False

    def _prepare_attachment(self, task):
        resume_path = self.params.get("resume_path", "")
        resumes_dir = self.params.get("resumes_dir", "")
        if not resume_path or not os.path.exists(resume_path):
            raise RuntimeError("简历文件不存在，请在主界面重新选择简历")
        if not resumes_dir:
            resumes_dir = os.path.dirname(resume_path) or "."
        os.makedirs(resumes_dir, exist_ok=True)

        filename = sanitize_filename(
            task.get("target_filename") or
            f"简历_{task.get('position', '') or ''}"
        )
        root, ext = os.path.splitext(filename)
        if not ext:
            _, source_ext = os.path.splitext(resume_path)
            filename = root + (source_ext or ".pdf")

        target = os.path.join(resumes_dir, filename)
        if os.path.abspath(target) != os.path.abspath(resume_path):
            shutil.copy2(resume_path, target)
        return target

    def _run(self):
        tasks = self.tasks
        total = len(tasks)
        idx = int(self.state.get("current_index", 0) or 0)
        if idx < 0:
            idx = 0
        next_at = float(self.state.get("next_send_at", 0) or 0)
        batch_size = int(self.state.get("batch_size", 30) or 30)
        boundaries = set(itertools.accumulate(split_batches(total, batch_size)))

        interval_min = float(self.params.get("interval_min", 30))
        interval_max = float(self.params.get("interval_max", 60))
        if interval_max < interval_min:
            interval_min, interval_max = interval_max, interval_min
        cooldown = float(self.params.get("cooldown_minutes", 20))
        sender = self.params.get("sender", "")
        auth = self.params.get("auth", "")
        body = self.params.get("body", "")
        cc = self.params.get("cc", "")

        consecutive_failures = 0

        while idx < total:
            if self._cancel.is_set():
                self.state["current_index"] = idx
                self._save_state()
                self._emit({"type": "cancelled", "index": idx, "total": total})
                return

            # 暂停等待
            while self._pause.is_set():
                if self._cancel.is_set():
                    break
                time.sleep(0.2)
            if self._cancel.is_set():
                self.state["current_index"] = idx
                self._save_state()
                self._emit({"type": "cancelled", "index": idx, "total": total})
                return

            # 夜间暂停
            quiet_wait = self._quiet_wait_seconds()
            if quiet_wait > 0:
                self._emit({"type": "quiet", "seconds": quiet_wait})
                if not self._wait(quiet_wait):
                    continue
                continue

            # 间隔/冷却等待
            wait_seconds = next_at - time.time()
            if wait_seconds > 0:
                self._emit({
                    "type": "waiting",
                    "seconds": wait_seconds,
                    "index": idx,
                    "total": total,
                })
                if not self._wait(wait_seconds):
                    continue
                if self._pause.is_set() or self._cancel.is_set():
                    continue

            task = tasks[idx]
            ok, error, fatal = self._send_one(
                task, sender, auth, body, cc, idx, total)
            if self._cancel.is_set():
                # 顶部循环会走 cancelled 分支，不能把取消算作发送失败
                continue
            if not ok:
                consecutive_failures += 1
                self.state["failed_count"] = int(self.state.get("failed_count", 0)) + 1
                self._emit({
                    "type": "failed",
                    "task": task,
                    "error": error,
                    "time": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "index": idx,
                    "total": total,
                })
                if fatal or consecutive_failures >= 3:
                    self.state["current_index"] = idx
                    self.state["next_send_at"] = 0
                    self.state["paused"] = True
                    self._save_state()
                    self._pause.set()
                    if "简历文件不存在" in (error or ""):
                        reason = f"简历文件不可用，已暂停：{error[:120]}"
                    elif fatal:
                        reason = f"检测到邮箱服务商风控/认证错误，已自动暂停：{error[:120]}"
                    else:
                        reason = "连续失败 3 封，已自动暂停"
                    self._emit({
                        "type": "paused",
                        "reason": reason,
                        "index": idx,
                        "total": total,
                    })
                    return
            else:
                consecutive_failures = 0
                self.state["sent_count"] = int(self.state.get("sent_count", 0)) + 1
                self._emit({
                    "type": "sent",
                    "task": task,
                    "time": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "index": idx,
                    "total": total,
                })

            idx += 1
            self.state["current_index"] = idx

            if idx < total:
                if idx in boundaries:
                    next_at = time.time() + cooldown * 60
                    self.state["next_send_at"] = next_at
                    self._emit({
                        "type": "batch_done",
                        "index": idx,
                        "total": total,
                        "cooldown_minutes": cooldown,
                    })
                else:
                    next_at = time.time() + random.uniform(interval_min, interval_max)
                    self.state["next_send_at"] = next_at
            else:
                next_at = 0
                self.state["next_send_at"] = 0

            self._save_state()

        delete_state(self.state_path)
        self._emit({
            "type": "finished",
            "total": total,
            "sent": int(self.state.get("sent_count", 0)),
            "failed": int(self.state.get("failed_count", 0)),
        })
