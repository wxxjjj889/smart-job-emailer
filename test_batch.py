import os
import shutil
import sys
import tempfile
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import batch_sender
import excel_parser
import job_classifier
import job_pool
from job_pool import JobPool, make_job_id, split_emails

from main import _split_address_list

BASE = os.path.dirname(os.path.abspath(__file__))
SAMPLE_XLSX = os.path.join(BASE, "【⭐1201】实习信息整理（第二波）(1).xlsx")


# ---------------------------------------------------------------------------
# 分批 / 时间估算
# ---------------------------------------------------------------------------
class TestSplitBatches(unittest.TestCase):
    def test_even_split(self):
        cases = {
            0: [],
            1: [1],
            30: [30],
            31: [16, 15],
            60: [30, 30],
            65: [22, 22, 21],
            80: [27, 27, 26],
        }
        for total, expected in cases.items():
            self.assertEqual(batch_sender.split_batches(total, 30), expected,
                             f"total={total}")

    def test_no_batch_exceeds_limit(self):
        for total in range(1, 201):
            batches = batch_sender.split_batches(total, 30)
            self.assertEqual(sum(batches), total)
            self.assertLessEqual(max(batches), 30)

    def test_estimate_zero(self):
        self.assertEqual(batch_sender.estimate_seconds(0, 30, 30, 60, 20), 0)

    def test_format_duration(self):
        self.assertEqual(batch_sender.format_duration(45), "45 秒")
        self.assertEqual(batch_sender.format_duration(60 * 65), "1 小时 5 分钟")


class TestSanitizeFilename(unittest.TestCase):
    def test_illegal_chars(self):
        self.assertEqual(
            batch_sender.sanitize_filename('a/b:c*?"<>|d'), "a_b_c_d")

    def test_fallback(self):
        self.assertEqual(batch_sender.sanitize_filename("", "简历"), "简历")


# ---------------------------------------------------------------------------
# 岗位池
# ---------------------------------------------------------------------------
def _job(company, position, email, city=None, **extra):
    positions = [position] if isinstance(position, str) else list(position)
    emails = split_emails(email)
    job = {
        "id": make_job_id(company, positions, emails),
        "company": company,
        "positions": positions,
        "selected_positions": [],
        "city": city or [],
        "remote": False,
        "emails": emails,
        "email_mode": "first" if len(emails) == 1 else "unresolved",
        "email_position_map": {},
        "naming_format": "",
        "jd_text": "",
        "flags": [],
        "status": job_pool.STATUS_PENDING,
    }
    job.update(extra)
    return job


class TestJobPool(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="jobpool-")
        self.path = os.path.join(self.tmp, "jobs.json")
        self.pool = JobPool(self.path)

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_add_and_pool_dedupe(self):
        added, dup, hist = self.pool.add_many(
            [_job("甲公司", "运营实习生", "hr@a.com")])
        self.assertEqual((added, dup, hist), (1, 0, 0))

        added, dup, hist = self.pool.add_many(
            [_job("甲公司", "运营实习生", "hr@a.com")])
        self.assertEqual((added, dup, hist), (0, 1, 0))
        self.assertEqual(len(self.pool.all()), 1)

    def test_history_duplicate_marked_skipped(self):
        records = [{"email": "hr@b.com", "position": "产品实习生"}]
        added, dup, hist = self.pool.add_many(
            [_job("乙公司", "产品实习生", "hr@b.com")], records)
        self.assertEqual((added, dup, hist), (1, 0, 1))
        job = self.pool.all()[0]
        self.assertEqual(job["status"], job_pool.STATUS_SKIPPED)
        self.assertIn("history_duplicate", job["flags"])
        self.assertFalse(job_pool.is_sendable(job))

    def test_persist_reload(self):
        self.pool.add_many([_job("丙公司", "算法实习生", "hr@c.com")])
        self.pool.save()
        reloaded = JobPool(self.path)
        self.assertEqual(len(reloaded.all()), 1)
        self.assertEqual(reloaded.all()[0]["company"], "丙公司")

    def test_filter_city_keyword_status(self):
        self.pool.add_many([
            _job("丁公司", "数据实习生", "hr@d.com", ["北京"], remote=True),
            _job("戊公司", "运营实习生", "hr@e.com", ["上海"]),
        ])
        self.assertEqual(len(self.pool.filter(city_filter={"北京"})), 1)
        self.assertEqual(len(self.pool.filter(keyword="数据")), 1)
        self.assertEqual(len(self.pool.filter(only_remote=True)), 1)

        pending = self.pool.all()[0]
        pending["status"] = job_pool.STATUS_SENT
        self.assertEqual(len(self.pool.filter(only_unsubmitted=True)), 1)

    def test_counts_and_sent_today(self):
        self.pool.add_many([
            _job("甲公司", "A", "a@x.com"),
            _job("乙公司", "B", "b@x.com"),
        ])
        self.pool.all()[1]["status"] = job_pool.STATUS_SENT
        counts = self.pool.counts()
        self.assertEqual(counts["total"], 2)
        self.assertEqual(counts["pending"], 1)
        self.assertEqual(counts["sent"], 1)

        today = time.strftime("%Y-%m-%d")
        records = [{"time": f"{today} 10:00:00"}, {"time": "2000-01-01 10:00:00"}]
        self.assertEqual(job_pool.count_sent_today(records), 1)

    def test_email_splitting(self):
        self.assertEqual(
            split_emails("A@x.com; b@y.com，c@z.com"),
            ["a@x.com", "b@y.com", "c@z.com"])
        self.assertEqual(split_emails(""), [])


# ---------------------------------------------------------------------------
# 校验层
# ---------------------------------------------------------------------------
class TestValidateJob(unittest.TestCase):
    def test_drops_hallucinated_email(self):
        row = "投递邮箱：hr@real.com"
        job = excel_parser.validate_job(
            {
                "company": "真公司",
                "positions": ["运营实习生"],
                "emails": ["hr@real.com", "fake@evil.com"],
                "confidence": 0.95,
            },
            row,
            {"sheet": "Sheet1", "row": 8},
        )
        self.assertEqual(job["emails"], ["hr@real.com"])
        self.assertEqual(job["status"], job_pool.STATUS_PENDING)
        self.assertTrue(job_pool.is_sendable(job))

    def test_multi_position_needs_review(self):
        row = "凯丰投资招聘：量化研究实习生、股票研究实习生，投递 hr@kf.com"
        job = excel_parser.validate_job(
            {
                "company": "凯丰投资",
                "positions": ["量化研究实习生", "股票研究实习生"],
                "emails": ["hr@kf.com"],
                "confidence": 0.9,
            },
            row,
            {"sheet": "Sheet1", "row": 15},
        )
        self.assertIn("multi_position", job["flags"])
        self.assertEqual(job["status"], job_pool.STATUS_NEEDS_REVIEW)
        self.assertFalse(job_pool.is_sendable(job))

    def test_multi_email_needs_review(self):
        row = "投递：a@x.com / b@y.com"
        job = excel_parser.validate_job(
            {"company": "某公司", "positions": ["产品实习生"],
             "emails": ["a@x.com", "b@y.com"], "confidence": 0.9},
            row,
            {"sheet": "Sheet1", "row": 16},
        )
        self.assertEqual(job["email_mode"], "unresolved")
        self.assertIn("multi_email", job["flags"])
        self.assertEqual(job["status"], job_pool.STATUS_NEEDS_REVIEW)

    def test_city_aliases(self):
        self.assertEqual(
            excel_parser.normalize_cities("北上深"),
            ["北京", "上海", "深圳"])
        self.assertEqual(
            excel_parser.normalize_cities("北京、上海"),
            ["北京", "上海"])

    def test_other_channel_does_not_block(self):
        row = "投递邮箱 hr@x.com，也可以通过链接投递：https://example.com"
        job = excel_parser.validate_job(
            {"company": "某公司", "positions": ["运营实习生"],
             "emails": ["hr@x.com"], "confidence": 0.9,
             "other_channels": "https://example.com",
             "channel_type": "email_plus_other"},
            row,
            {"sheet": "Sheet1", "row": 19},
        )
        self.assertIn("other_channel", job["flags"])
        self.assertEqual(job["status"], job_pool.STATUS_PENDING)

    def test_missing_email_blocks(self):
        job = excel_parser.validate_job(
            {"company": "某公司", "positions": ["运营实习生"],
             "emails": [], "confidence": 0.9},
            "请将简历发送至官方招聘网站",
            {"sheet": "Sheet1", "row": 20},
        )
        self.assertIn("missing_email", job["flags"])
        self.assertFalse(job_pool.is_sendable(job))

    def test_position_dedupe(self):
        row = "岗位：运营实习生，投递 hr@x.com"
        job = excel_parser.validate_job(
            {"company": "某公司", "positions": ["运营实习生", "运营实习生"],
             "emails": ["hr@x.com"], "confidence": 0.9},
            row,
            {"sheet": "Sheet1", "row": 21},
        )
        self.assertEqual(job["positions"], ["运营实习生"])


# ---------------------------------------------------------------------------
# 分块
# ---------------------------------------------------------------------------
class TestChunks(unittest.TestCase):
    def test_char_budget(self):
        rows = [(i + 1, [], "x" * 1000) for i in range(100)]
        chunks = excel_parser._make_chunks(rows)
        self.assertEqual(sum(len(chunk) for chunk in chunks), 100)
        for chunk in chunks:
            self.assertLessEqual(len(chunk), 12)

    def test_single_huge_row(self):
        # 单行超长时按 ROW_TEXT_LIMIT 计费，不会产生空块
        huge = "x" * (excel_parser.CHUNK_CHAR_BUDGET * 2)
        chunks = excel_parser._make_chunks([(1, [], huge)])
        self.assertEqual(chunks, [[(1, [], huge)]])


# ---------------------------------------------------------------------------
# 样本表格结构层（不调用 AI）
# ---------------------------------------------------------------------------
class TestSampleExcel(unittest.TestCase):
    def test_read_sample(self):
        if not os.path.exists(SAMPLE_XLSX):
            self.skipTest("样本文件不存在")
        sheets, warnings = excel_parser.read_sheets(SAMPLE_XLSX)
        self.assertTrue(sheets)
        rows = sheets[0].rows
        self.assertTrue(rows)
        texts = {row[0]: row[2] for row in rows}
        self.assertIn(7, texts)
        self.assertIn("投递邮箱", texts[7])
        self.assertIn("地点", texts[7])
        self.assertTrue(any("@" in text for text in texts.values()))

    def test_fingerprint_stable(self):
        if not os.path.exists(SAMPLE_XLSX):
            self.skipTest("样本文件不存在")
        first = excel_parser.file_fingerprint(SAMPLE_XLSX)
        second = excel_parser.file_fingerprint(SAMPLE_XLSX)
        self.assertEqual(first, second)
        self.assertEqual(len(first), 64)


# ---------------------------------------------------------------------------
# 批量发送调度
# ---------------------------------------------------------------------------
class TestBatchSender(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="batch-")
        self.resume = os.path.join(self.tmp, "简历.pdf")
        with open(self.resume, "wb") as f:
            f.write(b"%PDF-1.4 test")
        self.state_path = os.path.join(self.tmp, "batch_state.json")
        self.sent_calls = []

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _params(self, **overrides):
        params = {
            "sender": "me@example.com",
            "auth": "secret",
            "cc": "",
            "body": "正文",
            "resume_path": self.resume,
            "resumes_dir": os.path.join(self.tmp, "resumes"),
            "interval_min": 0,
            "interval_max": 0,
            "batch_size": 30,
            "cooldown_minutes": 0,
            "quiet_hours": {"enabled": False},
            "retry_backoff_seconds": (0, 0),
        }
        params.update(overrides)
        return params

    def _tasks(self, count):
        return [{
            "job_id": f"job{i}",
            "to": f"hr{i}@example.com",
            "subject": f"应聘岗位{i}",
            "company": "公司",
            "position": f"岗位{i}",
            "naming_fmt": f"姓名-岗位{i}",
            "target_filename": f"姓名-岗位{i}.pdf",
            "jd_text": "",
        } for i in range(count)]

    def _wait(self, sender, timeout=8):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if not sender.is_alive():
                return True
            time.sleep(0.05)
        return False

    def test_sends_all_and_cleans_state(self):
        def fake_send(sender_addr, auth, to, subject, body, attachment, cc):
            self.sent_calls.append((to, subject, os.path.basename(attachment)))
            self.assertTrue(os.path.exists(attachment))

        events = []
        sender = batch_sender.BatchSender(
            self._tasks(3), self._params(), fake_send, self.state_path,
            events.append)
        sender.start()
        self.assertTrue(self._wait(sender))

        self.assertEqual(len(self.sent_calls), 3)
        self.assertEqual(self.sent_calls[0][0], "hr0@example.com")
        self.assertEqual(self.sent_calls[0][2], "姓名-岗位0.pdf")
        types = [event["type"] for event in events]
        self.assertEqual(types.count("sent"), 3)
        self.assertIn("finished", types)
        self.assertFalse(os.path.exists(self.state_path))

    def test_batch_boundary_event(self):
        def fake_send(*args):
            pass

        events = []
        sender = batch_sender.BatchSender(
            self._tasks(4), self._params(batch_size=2), fake_send,
            self.state_path, events.append)
        sender.start()
        self.assertTrue(self._wait(sender))
        self.assertIn("batch_done", [event["type"] for event in events])

    def test_fatal_error_pauses_and_keeps_state(self):
        calls = []

        def fake_send(*args):
            calls.append(1)
            raise RuntimeError("421 too many connections")

        events = []
        sender = batch_sender.BatchSender(
            self._tasks(3), self._params(), fake_send, self.state_path,
            events.append)
        sender.start()
        self.assertTrue(self._wait(sender))

        types = [event["type"] for event in events]
        self.assertIn("failed", types)
        self.assertIn("paused", types)
        # 风控类错误不重试，直接暂停
        self.assertEqual(len(calls), 1)
        self.assertNotIn("retry", types)
        self.assertTrue(os.path.exists(self.state_path))
        state = batch_sender.load_state(self.state_path)
        self.assertIsNotNone(state)
        self.assertEqual(state["current_index"], 0)
        self.assertTrue(state["paused"])
        self.assertNotIn("secret", str(state))

    def test_transient_failure_is_retried(self):
        calls = []

        def fake_send(*args):
            calls.append(1)
            if len(calls) == 1:
                raise RuntimeError("timed out")

        events = []
        sender = batch_sender.BatchSender(
            self._tasks(1), self._params(), fake_send, self.state_path,
            events.append)
        sender.start()
        self.assertTrue(self._wait(sender))

        types = [event["type"] for event in events]
        self.assertEqual(len(calls), 2)
        self.assertIn("retry", types)
        self.assertIn("sent", types)
        self.assertNotIn("failed", types)

    def test_three_consecutive_failures_pause(self):
        def fake_send(*args):
            raise RuntimeError("临时网络错误")

        events = []
        sender = batch_sender.BatchSender(
            self._tasks(5), self._params(), fake_send, self.state_path,
            events.append)
        sender.start()
        self.assertTrue(self._wait(sender))
        types = [event["type"] for event in events]
        self.assertEqual(types.count("failed"), 3)
        self.assertIn("paused", types)


# ---------------------------------------------------------------------------
# 收件人拆分（send_email 兼容单地址）
# ---------------------------------------------------------------------------
class TestAddressList(unittest.TestCase):
    def test_single(self):
        self.assertEqual(_split_address_list("a@x.com"), ["a@x.com"])

    def test_multiple(self):
        self.assertEqual(
            _split_address_list("a@x.com, b@y.com；c@z.com"),
            ["a@x.com", "b@y.com", "c@z.com"])

    def test_empty(self):
        self.assertEqual(_split_address_list(""), [])


# ---------------------------------------------------------------------------
# AI 语义筛选：岗位池过滤 / 缓存失效
# ---------------------------------------------------------------------------
class TestSemanticFilter(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="semantic-")
        self.pool = JobPool(os.path.join(self.tmp, "jobs.json"))

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    @staticmethod
    def _mark(job, types, summary=""):
        job["ai_types"] = list(types)
        job["ai_summary"] = summary
        job["ai_types_hash"] = job_pool.job_content_hash(job)
        job["ai_types_version"] = job_pool.AI_CLASSIFY_VERSION
        job["ai_types_at"] = "2026-12-02 10:00:00"

    def test_type_filter_and_unclassified(self):
        self.pool.add_many([
            _job("甲公司", "行研实习生", "a@x.com"),
            _job("乙公司", "数据分析实习生", "b@x.com"),
            _job("丙公司", "尚未分类岗位", "c@x.com"),
        ])
        a, b, c = self.pool.all()
        self._mark(a, ["行业研究"], "参与行业研究与报告撰写")
        self._mark(b, ["数据分析"], "负责数据清洗与看板")
        self.assertEqual(
            [j["company"] for j in self.pool.filter(type_filter={"行业研究"})],
            ["甲公司"])
        self.assertEqual(
            len(self.pool.filter(type_filter={"行业研究", "数据分析"})), 2)
        self.assertEqual(
            [j["company"] for j in self.pool.filter(
                type_filter={job_pool.TYPE_UNCLASSIFIED})],
            ["丙公司"])
        self.assertEqual(
            [j["company"] for j in self.pool.filter(match_ids={b["id"]})],
            ["乙公司"])

    def test_keyword_searches_fresh_ai_fields_only(self):
        self.pool.add_many([
            _job("甲公司", "研究员", "a@x.com"),
            _job("乙公司", "数据运营", "b@x.com"),
        ])
        a, b = self.pool.all()
        self._mark(a, ["行业研究"], "深度报告")
        self._mark(b, ["数据分析"], "业务分析看板")
        self.assertEqual(
            [j["company"] for j in self.pool.filter(keyword="行业研究")],
            ["甲公司"])
        # 关键词同义词：行研 -> 行业研究
        self.assertEqual(
            [j["company"] for j in self.pool.filter(keyword="行研")],
            ["甲公司"])
        self.assertEqual(
            [j["company"] for j in self.pool.filter(keyword="业务分析看板")],
            ["乙公司"])
        # 修改岗位内容后归类过期，不应再被关键词命中
        b["positions"] = ["市场推广"]
        self.assertEqual(self.pool.filter(keyword="数据分析"), [])

    def test_filter_combines_type_city_keyword(self):
        self.pool.add_many([
            _job("甲公司", "行研实习生", "a@x.com", ["北京"]),
            _job("乙公司", "行研分析师", "b@x.com", ["上海"]),
        ])
        a, b = self.pool.all()
        self._mark(a, ["行业研究"])
        self._mark(b, ["行业研究"])
        result = self.pool.filter(city_filter={"北京"},
                                  type_filter={"行业研究"})
        self.assertEqual([j["company"] for j in result], ["甲公司"])


# ---------------------------------------------------------------------------
# job_classifier：分块 / 解析 / 缓存
# ---------------------------------------------------------------------------
class TestClassifier(unittest.TestCase):
    @staticmethod
    def _job(i, title, jd=""):
        return {
            "id": f"job{i}",
            "company": f"公司{i}",
            "positions": [title],
            "jd_text": jd or f"{title} 日常工作内容",
            "emails": ["hr@x.com"],
            "status": job_pool.STATUS_PENDING,
        }

    def test_chunks_and_ids(self):
        jobs = [self._job(i, "岗位") for i in range(45)]
        snapshots = [job_classifier.make_snapshot(j) for j in jobs]
        chunks = job_classifier.make_chunks(snapshots)
        self.assertEqual([len(c) for c in chunks], [20, 20, 5])
        seen = [s["id"] for chunk in chunks for s in chunk]
        self.assertEqual(sorted(seen), sorted(s["id"] for s in snapshots))

    def test_chunk_char_budget(self):
        snapshots = [{
            "id": f"j{i}", "company": "公司", "positions": ["岗位"],
            "jd_excerpt": "x" * 700, "hash": "h",
        } for i in range(20)]
        chunks = job_classifier.make_chunks(snapshots)
        for chunk in chunks:
            if len(chunk) > 1:
                self.assertLessEqual(
                    sum(job_classifier._snapshot_size(s) for s in chunk),
                    job_classifier.CHUNK_CHAR_BUDGET)

    def test_label_alias_normalization(self):
        self.assertEqual(
            job_classifier.normalize_types(["行研", "HR", "量化研究"]),
            ["行业研究", "人力资源", "量化研究"])
        self.assertEqual(
            job_classifier.normalize_types("数分、投研"),
            ["数据分析", "投资分析"])

    def test_parse_reply_filters_and_normalizes(self):
        text = (
            "```json\n"
            '{"jobs":[{"id":"a","types":["行业研究","行业研究","投资分析"],'
            '"summary":" 研究 ","match":"true","reason":"做研究"},'
            '{"id":"unknown","types":["数据分析"]}]}\n'
            "```"
        )
        result = job_classifier.parse_reply(text, {"a"})
        self.assertEqual(set(result), {"a"})
        self.assertEqual(result["a"]["types"], ["行业研究", "投资分析"])
        self.assertTrue(result["a"]["match"])
        self.assertEqual(result["a"]["summary"], "研究")

    def test_query_key_and_cache(self):
        self.assertEqual(job_classifier.query_key(" 行研   投资 "),
                         job_classifier.query_key("行研 投资"))
        snapshots = [job_classifier.make_snapshot(self._job(i, "岗位"))
                     for i in range(2)]
        cache = job_classifier.empty_cache()
        job_classifier.put_cached_results(
            cache, "行研", snapshots,
            {snapshots[0]["id"]: {"match": True, "reason": "匹配"},
             snapshots[1]["id"]: {"match": False, "reason": ""}})
        got = job_classifier.get_cached_results(cache, " 行研 ", snapshots)
        self.assertEqual(len(got), 2)
        self.assertTrue(got[snapshots[0]["id"]]["match"])
        # 内容变化后缓存不命中
        changed = dict(snapshots[0])
        changed["hash"] = "different"
        got = job_classifier.get_cached_results(cache, "行研", [changed])
        self.assertEqual(got, {})

    def test_cache_prune(self):
        snapshots = [job_classifier.make_snapshot(self._job(1, "岗位"))]
        cache = job_classifier.empty_cache()
        for i in range(15):
            job_classifier.put_cached_results(
                cache, f"方向{i}", snapshots,
                {snapshots[0]["id"]: {"match": True, "reason": "x"}},
                now=f"2026-12-02 10:{i:02d}:00")
        self.assertLessEqual(len(cache["queries"]),
                             job_classifier.QUERY_CACHE_KEEP)

    def test_apply_result_and_invalidates(self):
        job = self._job(1, "行研实习生")
        snapshot = job_classifier.make_snapshot(job)
        result = {"types": ["行业研究"], "summary": "研究",
                  "match": True, "reason": "匹配"}
        self.assertTrue(job_classifier.apply_result(
            job, result, snapshot["hash"]))
        self.assertTrue(job_pool.ai_types_fresh(job))
        job["positions"] = ["市场推广"]
        self.assertFalse(job_pool.ai_types_fresh(job))
        # 用旧快照写回会被拒绝
        self.assertFalse(job_classifier.apply_result(
            job, result, snapshot["hash"]))

    def test_classify_and_match_with_mock_ai(self):
        jobs = [self._job(1, "行研实习生"), self._job(2, "数据分析")]
        snapshots = [job_classifier.make_snapshot(j) for j in jobs]
        first, second = snapshots

        def fake_call(messages, config):
            return {"jobs": [
                {"id": first["id"], "types": ["行业研究"],
                 "summary": "研究", "match": True, "reason": "方向一致"},
                {"id": second["id"], "types": ["数据分析"],
                 "summary": "分析", "match": False, "reason": "方向不同"},
            ]}

        original = job_classifier._call_ai_json
        job_classifier._call_ai_json = fake_call
        try:
            result = job_classifier.classify_and_match(
                snapshots, {"enabled": True, "api_key": "k"},
                query="行研")
        finally:
            job_classifier._call_ai_json = original
        self.assertEqual(result["failed_chunks"], 0)
        self.assertEqual(result["unknown_ids"], [])
        self.assertTrue(result["results"][first["id"]]["match"])
        self.assertIn("行业研究", result["labels"])

    def test_classify_unknown_ids_kept(self):
        jobs = [self._job(1, "甲"), self._job(2, "乙")]
        snapshots = [job_classifier.make_snapshot(j) for j in jobs]

        def fake_call(messages, config):
            return {"jobs": [{"id": snapshots[0]["id"],
                              "types": ["其他"], "summary": "",
                              "match": True, "reason": "x"}]}

        original = job_classifier._call_ai_json
        job_classifier._call_ai_json = fake_call
        try:
            result = job_classifier.classify_and_match(
                snapshots, {"enabled": True, "api_key": "k"}, query="方向")
        finally:
            job_classifier._call_ai_json = original
        self.assertEqual(result["failed_chunks"], 0)
        self.assertEqual(result["unknown_ids"], [snapshots[1]["id"]])

    def test_classify_failed_chunk(self):
        jobs = [self._job(1, "甲")]

        def fake_call(messages, config):
            raise RuntimeError("网络错误")

        original = job_classifier._call_ai_json
        job_classifier._call_ai_json = fake_call
        try:
            result = job_classifier.classify_and_match(
                [job_classifier.make_snapshot(j) for j in jobs],
                {"enabled": True, "api_key": "k"})
        finally:
            job_classifier._call_ai_json = original
        self.assertEqual(result["failed_chunks"], 1)
        self.assertTrue(result["failed_ids"])
        self.assertIn("网络错误", result["error"])

    def test_ai_ready(self):
        self.assertFalse(job_classifier.ai_ready({}))
        self.assertFalse(job_classifier.ai_ready(
            {"enabled": False, "api_key": "k"}))
        self.assertFalse(job_classifier.ai_ready(
            {"enabled": True, "api_key": ""}))
        self.assertTrue(job_classifier.ai_ready(
            {"enabled": True, "api_key": "k"}))


if __name__ == "__main__":
    unittest.main(verbosity=2)
