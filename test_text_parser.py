"""粘贴文本批量解析测试（不依赖网络 / Tk 界面）。"""
import json
import os
import sys
import types
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import ai_extractor
import text_parser

SAMPLE = """【腾讯】
简历请发送至：smartretailbeauty@163.com
邮件主题和简历命名格式：【智慧零售】姓名+学校+专业+年级+来自case interview公众号- 邮件正文请说明可开始实习时间和可持续时间
【重要!!】邮件附件请添加之前做过的项目报告

【经纬创投】
1.投递邮箱:hrintern2@mpc.vc
2.邮件&简历PDF均命名:Cold Call实习生+姓名+学校+最早可入职时间+一周实习几天+实习几个月

【Kantar凯度】
有意者请发送简历到Helen.Tai@kantar.com
邮件及简历标题：学校-专业-姓名-联系方式, 邮件中注明可实习的时间（几个月），每周可工作的天数，何时可入职。

【ThatGameCompany】
How To Apply：Email: corpdev@thatgamecompany.comSubject: Name + University + GraduationTime + Major + Earliest Available Time

【Worldpanel消费者指数】
请将中英文简历发送至：lucinda.kuang@ctrchina.cn
邮件主题：姓名+实习时长+可到岗时间
"""

USER_INFO = {
    "name": "张三", "phone": "13800138000", "school": "复旦大学",
    "internship_duration": "实习3个月", "arrival_time": "随时到岗",
    "weekly_attendance": "每周5天", "undergrad_school": "",
    "grad_school": "复旦大学", "undergrad_major": "",
    "grad_major": "经济学", "graduation_time": "2028毕业", "grade": "研一",
    "current_location": "",
}


def fake_api(messages, config, response_format=None, **kwargs):
    prompt = messages[0]["content"]
    if "招聘信息提取助手" in prompt:
        if "smartretailbeauty" in prompt:
            return json.dumps({
                "email": "smartretailbeauty@163.com", "cc": "",
                "naming_format": "【智慧零售】姓名+学校+专业+年级+来自case interview公众号",
                "company": "腾讯", "position": "智慧零售"}, ensure_ascii=False)
        if "hrintern2@mpc.vc" in prompt:
            return json.dumps({
                "email": "hrintern2@mpc.vc", "cc": "",
                "naming_format": "Cold Call实习生+姓名+学校+最早可入职时间+一周实习几天+实习几个月",
                "company": "经纬创投", "position": "Cold Call实习生"}, ensure_ascii=False)
        if "Helen.Tai@kantar.com" in prompt:
            return json.dumps({
                "email": "Helen.Tai@kantar.com", "cc": "", "naming_format": "",
                "company": "Kantar凯度", "position": ""}, ensure_ascii=False)
        if "thatgamecompany" in prompt:
            return json.dumps({
                "email": "corpdev@thatgamecompany.comSubject", "cc": "",
                "naming_format": "Subject: Name + University + GraduationTime + Major + Earliest Available Time",
                "company": "ThatGameCompany", "position": ""}, ensure_ascii=False)
        if "lucinda.kuang" in prompt:
            return json.dumps({
                "email": "lucinda.kuang@ctrchina.cn", "cc": "",
                "naming_format": "姓名+实习时长+可到岗时间",
                "company": "Worldpanel消费者指数", "position": ""}, ensure_ascii=False)
    if "命名格式填充助手" in prompt:
        return "张三+复旦大学+经济学+研一"
    raise AssertionError("unexpected prompt: " + prompt[:60])


class TestEmailRegex(unittest.TestCase):
    def test_glued_subject(self):
        found = text_parser.EMAIL_RE.findall(
            "Email: corpdev@thatgamecompany.comSubject: Name + University")
        self.assertEqual(found, ["corpdev@thatgamecompany.com"])

    def test_common_domains(self):
        found = text_parser.EMAIL_RE.findall(
            "a@b.com.cn，c@d.io；e@f.vc")
        self.assertEqual(found, ["a@b.com.cn", "c@d.io", "e@f.vc"])


class TestSplitBlocks(unittest.TestCase):
    def test_sample_five_companies(self):
        blocks = text_parser.split_jd_blocks(SAMPLE)
        self.assertEqual([b["company"] for b in blocks],
                         ["腾讯", "经纬创投", "Kantar凯度",
                          "ThatGameCompany", "Worldpanel消费者指数"])
        # 【重要!!】行不拆块，留在腾讯块内
        self.assertIn("【重要!!】", blocks[0]["text"])

    def test_blank_line_fallback(self):
        blocks = text_parser.split_jd_blocks(
            "投递邮箱 a@x.com\n命名格式：姓名-学校\n\n投递邮箱 b@y.com")
        self.assertEqual(len(blocks), 2)
        self.assertEqual([b["company"] for b in blocks], ["", ""])

    def test_standalone_important_header_ignored(self):
        text = "【腾讯】\n投递 a@x.com\n【重要!!】\n附件请加项目报告"
        blocks = text_parser.split_jd_blocks(text)
        self.assertEqual([b["company"] for b in blocks], ["腾讯"])


class TestParseText(unittest.TestCase):
    def setUp(self):
        self._orig = ai_extractor._call_api
        ai_extractor._call_api = fake_api

    def tearDown(self):
        ai_extractor._call_api = self._orig

    def test_sample(self):
        res = text_parser.parse_text(SAMPLE, {"api_key": "k"}, USER_INFO)
        self.assertEqual(res["blocks"], 5)
        self.assertEqual(len(res["jobs"]), 5)
        self.assertEqual(res["errors"], [])
        jobs = {job["company"]: job for job in res["jobs"]}

        self.assertEqual(jobs["腾讯"]["emails"], ["smartretailbeauty@163.com"])
        self.assertEqual(jobs["腾讯"]["naming_format"],
                         "【智慧零售】姓名+学校+专业+年级+来自case interview公众号")
        self.assertEqual(jobs["腾讯"]["positions"], ["智慧零售"])
        self.assertEqual(jobs["腾讯"]["filled_naming_format"],
                         "张三+复旦大学+经济学+研一")

        # AI 没返回命名格式时用原文标签行兜底
        self.assertEqual(jobs["Kantar凯度"]["naming_format"],
                         "学校-专业-姓名-联系方式")
        # 岗位缺失时默认“实习生”
        self.assertEqual(jobs["Kantar凯度"]["positions"], ["实习生"])
        # “comSubject” 粘连邮箱被清洗
        self.assertEqual(jobs["ThatGameCompany"]["emails"],
                         ["corpdev@thatgamecompany.com"])
        self.assertEqual(jobs["ThatGameCompany"]["naming_format"],
                         "Name + University + GraduationTime + Major + Earliest Available Time")

        for job in res["jobs"]:
            self.assertEqual(job["status"], "pending")
            self.assertEqual(job["email_mode"], "all")
            ui = text_parser.with_job_context(
                USER_INFO, job["company"], job["positions"][0])
            self.assertEqual(job["fill_sig"], text_parser.fill_sig(ui))

    def test_cc_merged_into_recipients(self):
        def api(messages, config, response_format=None, **kwargs):
            prompt = messages[0]["content"]
            if "招聘信息提取助手" in prompt:
                return json.dumps({
                    "email": "hr@x.com", "cc": "c1@y.com, c2@z.com",
                    "naming_format": "姓名-学校-岗位",
                    "company": "测试公司", "position": "实习生"}, ensure_ascii=False)
            return "张三-复旦大学-实习生"

        ai_extractor._call_api = api
        text = ("【测试公司】\n投递 hr@x.com CC: c1@y.com, c2@z.com\n"
                "命名格式：姓名-学校-岗位")
        res = text_parser.parse_text(text, {"api_key": "k"}, USER_INFO)
        job = res["jobs"][0]
        self.assertEqual(job["emails"], ["hr@x.com", "c1@y.com", "c2@z.com"])
        self.assertEqual(job["email_mode"], "all")
        self.assertEqual(job["status"], "pending")
        self.assertNotIn("multi_email", job["flags"])

    def test_ai_failure_falls_back_to_regex(self):
        def api(messages, config, response_format=None, **kwargs):
            raise RuntimeError("API 超时")

        ai_extractor._call_api = api
        res = text_parser.parse_text(
            "【某公司】\n投递邮箱：hr@x.com\n命名格式：姓名-学校",
            {"api_key": "k"}, USER_INFO)
        self.assertEqual(len(res["jobs"]), 1)
        job = res["jobs"][0]
        self.assertEqual(job["emails"], ["hr@x.com"])
        self.assertEqual(job["naming_format"], "姓名-学校")
        self.assertEqual(job["status"], "pending")
        self.assertTrue(any("AI 解析失败" in w for w in res["warnings"]))


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value


class TestBuildTasks(unittest.TestCase):
    def _make_dummy(self):
        from batch_window import BatchWindow

        app = types.SimpleNamespace(
            user_name=_Var(USER_INFO["name"]),
            user_phone=_Var(USER_INFO["phone"]),
            user_school=_Var(USER_INFO["school"]),
            internship_duration=_Var(USER_INFO["internship_duration"]),
            arrival_time=_Var(USER_INFO["arrival_time"]),
            weekly_attendance=_Var(USER_INFO["weekly_attendance"]),
            undergrad_school=_Var(""),
            grad_school=_Var(USER_INFO["grad_school"]),
            undergrad_major=_Var(""),
            grad_major=_Var(USER_INFO["grad_major"]),
            graduation_time=_Var(USER_INFO["graduation_time"]),
            user_grade=_Var(USER_INFO["grade"]),
            user_current_location=_Var(""),
            personal={},
            resume_path=_Var("C:/tmp/resume.pdf"),
            _fill_template=lambda fmt, info: "LOCAL-" + fmt,
        )
        dummy = types.SimpleNamespace(app=app, subject_var=_Var(""))
        for name in ("_iter_job_targets", "_collect_user_info", "_build_tasks"):
            setattr(dummy, name, types.MethodType(getattr(BatchWindow, name), dummy))
        return dummy

    def test_uses_prefilled_naming_when_sig_matches(self):
        self._orig = ai_extractor._call_api
        ai_extractor._call_api = fake_api
        try:
            res = text_parser.parse_text(SAMPLE, {"api_key": "k"}, USER_INFO)
            dummy = self._make_dummy()
            job = [j for j in res["jobs"] if j["company"] == "腾讯"][0]
            tasks = dummy._build_tasks([job])
            self.assertEqual(len(tasks), 1)
            task = tasks[0]
            self.assertEqual(task["to"], "smartretailbeauty@163.com")
            self.assertEqual(task["subject"], "张三+复旦大学+经济学+研一")
            self.assertEqual(task["target_filename"],
                             "张三+复旦大学+经济学+研一.pdf")
        finally:
            ai_extractor._call_api = self._orig

    def test_falls_back_to_local_when_sig_stale(self):
        self._orig = ai_extractor._call_api
        ai_extractor._call_api = fake_api
        try:
            res = text_parser.parse_text(SAMPLE, {"api_key": "k"}, USER_INFO)
            job = [j for j in res["jobs"] if j["company"] == "腾讯"][0]
            dummy = self._make_dummy()
            dummy.app.user_name = _Var("李四")  # 个人信息变了，预填结果失效
            tasks = dummy._build_tasks([job])
            self.assertTrue(tasks[0]["subject"].startswith("LOCAL-"))
        finally:
            ai_extractor._call_api = self._orig


if __name__ == "__main__":
    unittest.main()
