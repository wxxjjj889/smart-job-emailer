"""AI 提取模块 —— 使用 DeepSeek / OpenAI 兼容 API 从招聘 JD 中提取结构化信息。"""
import json
import os
import re
import urllib.request
import urllib.error

DEFAULT_API_BASE = "https://api.deepseek.com"
DEFAULT_MODEL = "deepseek-chat"
TIMEOUT_SECONDS = 15

# 修正记录持久化
CORRECTIONS_FILE = "corrections.json"
MAX_CORRECTIONS = 30

# ---------------------------------------------------------------------------
# 内部工具函数
# ---------------------------------------------------------------------------

def _build_extract_prompt(text):
    return f"""你是一个招聘信息提取助手。请从以下招聘公告文本中提取关键信息，严格按 JSON 格式返回。

文本：
---
{text}
---

请提取以下字段（如果某个字段在文本中找不到，请返回空字符串 ""）：
1. email: 简历投递邮箱地址（收件人，不含抄送邮箱）
2. cc: 抄送邮箱地址。只有文本明确写了"抄送/CC/副本"的邮箱才算，多个用英文逗号分隔；没有则返回空字符串 ""，不要猜测
3. naming_format: 简历文件命名格式要求（保留原文中的占位符如"姓名""学校""岗位"等，不要替换）
4. company: 公司名称（去除"招聘""急招""校招"等前缀）
5. position: 招聘岗位名称

返回格式要求：
- 必须只返回一个合法的 JSON 对象，不要包含任何其他文字
- JSON 的键名必须是 email, cc, naming_format, company, position
- 示例返回：{{"email": "hr@example.com", "cc": "boss@example.com", "naming_format": "姓名-学校-岗位", "company": "字节跳动", "position": "算法实习生"}}"""


def _build_fill_prompt(fmt, user_info, corrections=None, jd_text=""):
    """构建填充 prompt，含用户个人信息和历史修正记录。"""
    info_lines = []
    for k, v in user_info.items():
        if v and isinstance(v, str) and v.strip():
            info_lines.append(f"- {k}：{v.strip()}")

    base_parts = [
        "你是一个简历命名格式填充助手。请根据命名模板和用户真实信息，将模板中的占位符替换为真实值。",
        "",
        f"命名模板：{fmt}",
        "",
        "用户真实信息：",
    ]
    if info_lines:
        base_parts.append("\n".join(info_lines))
    else:
        base_parts.append("（暂无个人信息）")
    base_parts.append("")
    base_parts.extend([
        "## 占位符填充规则（请严格遵循）：",
        "- \"姓名\" → 使用姓名字段",
        "- \"最高学历毕业院校\"/\"研究生院校\"/\"硕士学校\"/\"学校\"/\"毕业院校\" → 使用\"研究生院校\"字段，如无则用\"学校\"字段",
        "- \"本科院校\"/\"本科学校\" → 使用\"本科院校\"字段",
        "- \"专业\"/\"研究生专业\"/\"硕士专业\" → 使用\"研究生专业\"字段，如无则用\"专业\"字段",
        "- \"本科专业\" → 使用\"本科专业\"字段",
        "- \"毕业时间\"/\"毕业年份\"/\"毕业\" → 使用\"毕业时间\"字段",
        "- \"每周出勤\"/\"一周实习X天\"/\"每周X天\"/\"每周实习天数\" → 使用\"每周出勤\"字段",
        "- \"实习时长\"/\"实习X个月\"/\"X个月\"/\"可实习时长\" → 使用\"实习时长\"字段",
        "- \"到岗时间\"/\"最早到岗时间\"/\"可入职时间\" → 使用\"到岗时间\"字段",
        "- \"年级\"/\"研X\" → 使用\"年级\"字段",
        "- \"意向实习地\"/\"城市\"/\"地点\" → 使用\"意向实习地\"字段",
        "- \"手机号\"/\"电话\"/\"联系方式\" → 使用\"手机号\"字段",
        "- \"岗位\"/\"应聘岗位\"/\"实习岗位\" → 使用\"岗位\"字段",
        "- 英文占位符按语义对应：Name→姓名，University/School/College→院校，Major→专业，GraduationTime/Graduation Time/Graduation Year→毕业时间，Earliest Available Time/Available Time/Start Date→到岗时间，Weekly Availability/Days per Week→每周出勤，Internship Duration/Duration→实习时长，Phone/Contact→手机号，Email→邮箱，Company→公司，Position→岗位",
        "- 模板中的固定文字（如【智慧零售】、Cold Call实习生、来自xxx公众号等）不是占位符，必须原样保留，不要翻译或改动",
        "- 模板中的 / 表示需要在多个选项中选择一个，请根据用户信息选最合适的",
        "",
        "返回格式要求：",
        "- 必须只返回填充后的字符串，不要包含任何其他文字",
        "- 如果某个信息为空，对应的占位符保持原样不动",
    ])

    if not corrections:
        return "\n".join(base_parts)

    recent = corrections[:5]
    if not recent:
        return "\n".join(base_parts)

    examples = []
    for i, rec in enumerate(recent):
        user_filled = rec.get("user_result", {}).get("naming_format", "")
        raw_tpl = rec.get("raw_template", "")
        rec_jd = rec.get("jd_text", "")[:300]
        insight = rec.get("insight", "")
        if not user_filled:
            continue
        # 优先用 raw_template 作为模板示例，没有则用 JD 原文
        tpl_ref = raw_tpl if raw_tpl else rec_jd
        if not tpl_ref:
            continue
        examples.append(
            f"示例{i + 1}：\n"
            f"JD原文(含模板): {tpl_ref}\n"
            f"用户填写结果: {user_filled}\n"
            f"修正原因: {insight}"
        )

    if not examples:
        return "\n".join(base_parts)

    base_parts.append("")
    base_parts.append("## 历史修正记录（学习用户的修正习惯，下次自动应用）")
    for ex in examples:
        base_parts.append(ex)
    return "\n".join(base_parts)


def _call_api(messages, config, response_format=None,
              max_tokens=1024, timeout=TIMEOUT_SECONDS):
    """调用 OpenAI 兼容 Chat Completions API，返回响应文本。

    max_tokens / timeout 可覆盖：批量解析整表时输出较长，需要更大的上限。
    """
    api_base = (config.get("api_base") or DEFAULT_API_BASE).rstrip("/")
    api_key = config.get("api_key", "")
    model = config.get("model") or DEFAULT_MODEL

    url = f"{api_base}/chat/completions"
    body = {
        "model": model,
        "messages": messages,
        "temperature": 0.1,
        "max_tokens": max_tokens,
    }
    if response_format:
        body["response_format"] = response_format

    data = json.dumps(body).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=data,
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            result = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as e:
        raise RuntimeError(f"API 请求失败 (HTTP {e.code}): {e.reason}")
    except urllib.error.URLError as e:
        raise RuntimeError(f"网络连接失败: {e.reason}")
    except json.JSONDecodeError:
        raise RuntimeError("API 返回内容无法解析")

    if not result.get("choices"):
        raise RuntimeError("API 返回无有效结果")

    return result["choices"][0]["message"]["content"].strip()


# ---------------------------------------------------------------------------
# 修正记录管理
# ---------------------------------------------------------------------------

def load_corrections():
    """读取历史修正记录。"""
    if not os.path.exists(CORRECTIONS_FILE):
        return []
    try:
        with open(CORRECTIONS_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (json.JSONDecodeError, OSError):
        return []


def save_correction(jd_text, ai_result, user_result, insight, changed_fields, fill_patches=None, analysis=None, raw_template=""):
    """保存一条修正记录，按公司+岗位去重合并，超过上限删最旧的。"""
    corrections = load_corrections()
    company = user_result.get("company", "")
    position = user_result.get("position", "")

    new_record = {
        "jd_text": jd_text,
        "ai_result": ai_result,
        "user_result": user_result,
        "insight": insight,
        "changed_fields": changed_fields,
        "fill_patches": fill_patches or [],
        "analysis": analysis or {},
        "raw_template": raw_template or "",
        "timestamp": __import__("datetime").datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }

    # 去重：相同公司+岗位 → 覆盖旧记录
    replaced = False
    for i, rec in enumerate(corrections):
        if (rec.get("user_result", {}).get("company") == company
                and rec.get("user_result", {}).get("position") == position
                and company and position):
            corrections[i] = new_record
            replaced = True
            break

    if not replaced:
        corrections.insert(0, new_record)

    # 超过上限删最旧
    if len(corrections) > MAX_CORRECTIONS:
        corrections = corrections[:MAX_CORRECTIONS]

    with open(CORRECTIONS_FILE, "w", encoding="utf-8") as f:
        json.dump(corrections, f, ensure_ascii=False, indent=2)


def _jd_similar(jd1, jd2):
    """判断两个JD文本是否相似（同一岗位）。"""
    if not jd1 or not jd2:
        return False
    # 取前200字比较
    s1 = jd1[:200]
    s2 = jd2[:200]
    # 简单重叠率
    common = sum(1 for c in s1 if c in s2)
    return common / max(len(s1), len(s2)) > 0.5


def apply_fill_patches(filled_naming, jd_text):
    """对填充后的命名格式应用历史修正补丁（字符串替换）。

    两道防线防止误替换：
    1. JD相似度 > 50%（同一公司/岗位）
    2. 替换值必须在当前JD原文中出现过（确保值匹配当前JD）
    例如：意向实习地→北京 只在JD里确实有"北京"时才执行。
    """
    corrections = load_corrections()
    result = filled_naming
    for rec in corrections:
        patches = rec.get("fill_patches", [])
        if not patches:
            continue
        rec_jd = rec.get("jd_text", "")
        if not _jd_similar(jd_text, rec_jd):
            continue
        for old_str, new_str in patches:
            if not old_str or old_str == new_str or old_str not in result:
                continue
            # 替换值必须在当前JD中出现过，防止把"北京"错配到上海的JD
            if new_str not in jd_text:
                continue
            result = result.replace(old_str, new_str)
    return result


def _build_analyze_prompt(jd_text, ai_result, user_result):
    """构建修正分析 prompt，要求 AI 返回结构化 JSON。"""
    return f"""你是一个分析助手。请分析以下招聘JD提取的修正记录，找出用户为什么修改了AI的提取结果。

JD原文：
---
{jd_text}
---

AI原始提取结果：
- 邮箱: {ai_result.get('email', '')}
- 命名格式: {ai_result.get('naming_format', '')}
- 公司: {ai_result.get('company', '')}
- 岗位: {ai_result.get('position', '')}

用户修正后的结果：
- 邮箱: {user_result.get('email', '')}
- 命名格式: {user_result.get('naming_format', '')}
- 公司: {user_result.get('company', '')}
- 岗位: {user_result.get('position', '')}

请逐字段分析用户的修改，判断每个修改的根因类型，严格按以下JSON格式返回：

{{
  "insight": "一句话总结用户为什么会做这些修改",
  "errors": [
    {{
      "field": "naming_format",
      "type": "missing_personal_info",
      "detail": "意向实习地→北京：用户的实习城市信息缺失",
      "discovered_info": {{"意向实习地": "北京"}}
    }}
  ]
}}

type 必须为以下三种之一：
- "missing_personal_info"：错误原因是用户某项个人信息（如性别、所在地、实习城市、当前年级等）缺失。此时 discovered_info 填写可保存的个人信息键值对，键为占位符原文，值为用户填入的真实信息。
- "format_misunderstanding"：AI误解了命名格式的规则（如多加了分隔符、误删了占位符、错误理解了JD的格式要求等）。
- "extraction_error"：AI从JD中提取的信息本身有误（如邮箱提取错、公司名多余缀词、岗位识别不准等）。

注意：
- 如果用户没有修改某个字段，不要为它生成error条目
- discovered_info 只用于 missing_personal_info 类型，键必须是占位符原文（如"意向实习地""性别""当前所在地""所在城市"等），值是用户填入的真实个人信息
- 如果用户填入的是JD中明确写出的具体信息（如公司地点），不要把这种当作个人信息
- 只返回JSON对象，不要包含任何其他文字"""


def analyze_correction(jd_text, ai_result, user_result, config):
    """调用AI分析修正原因，返回结构化分析结果。
    返回 {"insight": "...", "errors": [...]}，失败时返回 {}。
    """
    if not config.get("api_key"):
        return {}
    try:
        prompt = _build_analyze_prompt(jd_text, ai_result, user_result)
        raw = _call_api(
            [{"role": "user", "content": prompt}],
            config,
            response_format={"type": "json_object"},
        )
        # 清理可能的 markdown 代码块包裹
        raw = raw.strip()
        if raw.startswith("```"):
            raw = raw.split("\n", 1)[-1]
            if raw.endswith("```"):
                raw = raw[:-3]
            raw = raw.strip()
        analysis = json.loads(raw)
        if not isinstance(analysis, dict):
            return {}
        if "insight" not in analysis:
            analysis["insight"] = ""
        if "errors" not in analysis or not isinstance(analysis["errors"], list):
            analysis["errors"] = []
        return analysis
    except Exception:
        return {}


def discover_personal_info(analysis):
    """从分析结果中提取新发现的个人信息。"""
    info = {}
    for err in analysis.get("errors", []):
        if err.get("type") == "missing_personal_info":
            for k, v in err.get("discovered_info", {}).items():
                if k and v:
                    info[k] = v
    return info


# ---------------------------------------------------------------------------
# 公开接口
# ---------------------------------------------------------------------------

def extract_info_ai(text, config):
    """使用 AI 从招聘文本中提取信息。返回 dict 同 extract_info() 格式。"""
    if not text.strip():
        return {"email": "", "cc": "", "naming_format": "", "company": "", "position": ""}

    if not config.get("api_key"):
        raise RuntimeError("API Key 未配置，请在 AI 设置中填写")

    prompt = _build_extract_prompt(text)
    raw = _call_api(
        [{"role": "user", "content": prompt}],
        config,
        response_format={"type": "json_object"},
    )

    # 清理可能的 markdown 代码块包裹
    raw = raw.strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()

    try:
        result = json.loads(raw)
    except json.JSONDecodeError:
        raise RuntimeError(f"AI 返回格式异常，无法解析为 JSON: {raw[:200]}")

    email_addr = str(result.get("email", "")).strip()
    cc_raw = result.get("cc", "")
    if isinstance(cc_raw, list):
        cc_raw = ", ".join(str(x) for x in cc_raw)
    # 只保留合法邮箱并去重、排除与收件人重复的地址
    cc_emails = []
    for addr in re.findall(r"[a-zA-Z0-9._%+\-]+@[a-zA-Z0-9.\-]+\.[a-zA-Z]{2,}", str(cc_raw)):
        if addr.lower() != email_addr.lower() and addr.lower() not in (a.lower() for a in cc_emails):
            cc_emails.append(addr)

    return {
        "email": email_addr,
        "cc": ", ".join(cc_emails),
        "naming_format": str(result.get("naming_format", "")).strip(),
        "company": str(result.get("company", "")).strip(),
        "position": str(result.get("position", "")).strip(),
    }


def fill_template_ai(fmt, user_info, config, corrections=None, jd_text=""):
    """使用 AI 将命名模板中的占位符替换为真实用户信息，参考历史修正记录。"""
    if not fmt.strip():
        return fmt

    if not config.get("api_key"):
        raise RuntimeError("API Key 未配置，请在 AI 设置中填写")

    prompt = _build_fill_prompt(fmt, user_info, corrections, jd_text)
    raw = _call_api(
        [{"role": "user", "content": prompt}],
        config,
    )
    return raw.strip().strip('"').strip("'")
