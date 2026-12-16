"""Excel 招聘信息解析 —— 结构层（规则）+ 语义层（AI）+ 校验层（规则）。

设计原则：
1. 不假设固定的列位置/列名，AI 按内容语义理解每一行
2. 结构层只负责把表格还原成「行号 + 文本」，合并单元格展开
3. 校验层用正则回查邮箱，防止 AI 幻觉；城市做归一化
4. 解析失败的分块不产出垃圾数据，返回警告供界面提示/重试

本模块不依赖 tkinter。
"""
import csv
import datetime as _dt
import hashlib
import json
import os
import re

from job_pool import (
    EMAIL_RE,
    STATUS_NEEDS_REVIEW,
    STATUS_PENDING,
    make_job_id,
    split_emails,
)

SUPPORTED_EXTS = {".xlsx", ".xlsm", ".xls", ".csv"}

MAX_ROWS = 5000          # 单个 sheet 最多读取行数
MAX_COLS = 50            # 最多读取列数
CHUNK_SIZE = 25          # 每块交给 AI 的最大行数
CHUNK_CHAR_BUDGET = 12000  # 每块正文总字数上限，防止输入过长
HEADER_CONTEXT_ROWS = 10  # 每块附带的表头上下文行数
ROW_TEXT_LIMIT = 2500    # 单行文本截断长度（喂给 AI）
HEADER_TEXT_LIMIT = 300


class SheetRows:
    def __init__(self, name, rows, truncated=False):
        self.name = name
        self.rows = rows          # [(row_number, cells: list[str], text)]
        self.truncated = truncated


# ---------------------------------------------------------------------------
# 结构层：读文件
# ---------------------------------------------------------------------------

def file_fingerprint(path):
    """文件内容 SHA-256，用于跳过重复导入。"""
    digest = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _cell_str(value):
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    if isinstance(value, (_dt.datetime, _dt.date)):
        try:
            return value.strftime("%Y-%m-%d")
        except Exception:
            return str(value)
    return str(value).strip()


def _col_letter(index):
    letters = ""
    while index > 0:
        index, rem = divmod(index - 1, 26)
        letters = chr(65 + rem) + letters
    return letters


def _row_text(cells):
    parts = []
    for index, value in enumerate(cells, start=1):
        if value:
            parts.append(f"[{_col_letter(index)}] {value}")
    return " | ".join(parts)


def _make_rows(raw_rows):
    """raw_rows: [(row_number, cells)] -> 过滤全空行 + 生成文本。"""
    rows = []
    for row_number, cells in raw_rows:
        cells = [_cell_str(v) for v in cells]
        if not any(cells):
            continue
        rows.append((row_number, cells, _row_text(cells)))
    return rows


def _read_xlsx(path):
    import openpyxl
    wb = openpyxl.load_workbook(path, data_only=True, read_only=False)
    sheets = []
    try:
        for ws in wb.worksheets:
            max_row = ws.max_row or 0
            max_col = ws.max_column or 0
            truncated = max_row > MAX_ROWS or max_col > MAX_COLS
            max_row = min(max_row, MAX_ROWS)
            max_col = min(max_col, MAX_COLS)
            if max_row <= 0 or max_col <= 0:
                continue

            merged = {}
            try:
                ranges = list(ws.merged_cells.ranges)
            except Exception:
                ranges = []
            for rng in ranges:
                top = ws.cell(rng.min_row, rng.min_col).value
                for r in range(rng.min_row, min(rng.max_row, max_row) + 1):
                    for c in range(rng.min_col, min(rng.max_col, max_col) + 1):
                        merged[(r, c)] = top

            raw_rows = []
            for r, row in enumerate(
                    ws.iter_rows(min_row=1, max_row=max_row, max_col=max_col),
                    start=1):
                cells = []
                for c, cell in enumerate(row, start=1):
                    cells.append(merged.get((r, c), cell.value))
                raw_rows.append((r, cells))

            sheets.append(SheetRows(ws.title, _make_rows(raw_rows), truncated))
    finally:
        try:
            wb.close()
        except Exception:
            pass
    return sheets


def _read_xls(path):
    import xlrd
    book = xlrd.open_workbook(path)
    sheets = []
    for sh in book.sheets():
        nrows = min(sh.nrows, MAX_ROWS)
        ncols = min(sh.ncols, MAX_COLS)
        truncated = sh.nrows > MAX_ROWS or sh.ncols > MAX_COLS

        merged = {}
        try:
            for rlo, rhi, clo, chi in sh.merged_cells:
                top = sh.cell_value(rlo, clo) if rlo < sh.nrows and clo < sh.ncols else ""
                for r in range(rlo, min(rhi, nrows)):
                    for c in range(clo, min(chi, ncols)):
                        merged[(r, c)] = top
        except Exception:
            pass

        raw_rows = []
        for r in range(nrows):
            cells = []
            for c in range(ncols):
                value = merged.get((r, c), sh.cell_value(r, c))
                cells.append(value)
            raw_rows.append((r + 1, cells))
        sheets.append(SheetRows(sh.name, _make_rows(raw_rows), truncated))
    return sheets


def _read_csv(path):
    text = None
    used_encoding = "utf-8-sig"
    for encoding in ("utf-8-sig", "gbk", "utf-8"):
        try:
            with open(path, "r", encoding=encoding, newline="") as f:
                text = f.read()
            used_encoding = encoding
            break
        except UnicodeDecodeError:
            continue
        except OSError as e:
            raise RuntimeError(f"无法读取文件：{e}")
    if text is None:
        raise RuntimeError("CSV 编码无法识别，请另存为 UTF-8 或 Excel 文件")

    reader = csv.reader(text.splitlines())
    raw_rows = []
    truncated = False
    for index, row in enumerate(reader, start=1):
        if index > MAX_ROWS:
            truncated = True
            break
        if len(row) > MAX_COLS:
            truncated = True
            row = row[:MAX_COLS]
        raw_rows.append((index, row))

    name = os.path.splitext(os.path.basename(path))[0]
    return [SheetRows(name, _make_rows(raw_rows), truncated)]


def read_sheets(path):
    """读取文件所有 sheet，返回 (sheets, warnings)。"""
    ext = os.path.splitext(path)[1].lower()
    if ext not in SUPPORTED_EXTS:
        if ext == ".et":
            raise RuntimeError(f"{os.path.basename(path)} 是 WPS 表格格式，请另存为 .xlsx 后再导入")
        raise RuntimeError(f"不支持的文件格式：{ext}（支持 xlsx / xls / csv）")

    warnings = []
    try:
        if ext in (".xlsx", ".xlsm"):
            sheets = _read_xlsx(path)
        elif ext == ".xls":
            sheets = _read_xls(path)
        else:
            sheets = _read_csv(path)
    except RuntimeError:
        raise
    except Exception as e:
        raise RuntimeError(f"读取失败：{e}")

    for sheet in sheets:
        if sheet.truncated:
            warnings.append(
                f"{sheet.name}：内容超过 {MAX_ROWS} 行或 {MAX_COLS} 列，已截断"
            )
    return sheets, warnings


# ---------------------------------------------------------------------------
# 校验层：字段清洗
# ---------------------------------------------------------------------------

CITY_ALIASES = {
    "京": "北京", "沪": "上海", "深": "深圳", "穗": "广州",
    "蓉": "成都", "渝": "重庆", "津": "天津", "汉": "武汉",
    "杭": "杭州",
}

KNOWN_CITIES = [
    "北京", "上海", "广州", "深圳", "杭州", "南京", "苏州", "成都",
    "重庆", "武汉", "西安", "天津", "长沙", "郑州", "青岛", "济南",
    "合肥", "宁波", "东莞", "佛山", "珠海", "厦门", "福州", "无锡",
    "常州", "大连", "沈阳", "哈尔滨", "长春", "昆明", "贵阳", "南宁",
    "南昌", "太原", "石家庄", "兰州", "乌鲁木齐", "呼和浩特", "银川",
    "西宁", "拉萨", "海口", "三亚", "香港", "澳门", "台北",
    "新加坡", "伦敦", "纽约", "东京", "首尔",
]

CITY_PHRASES = {
    "北上深": ["北京", "上海", "深圳"],
    "北上广深": ["北京", "上海", "广州", "深圳"],
    "北上广": ["北京", "上海", "广州"],
    "广深": ["广州", "深圳"],
    "京沪": ["北京", "上海"],
}


def normalize_cities(values):
    """城市归一化：拆分隔符、拆北上深、去“市”、别名映射。"""
    if isinstance(values, str):
        values = [values]
    result = []

    def add(city):
        city = (city or "").strip()
        if city and city not in result:
            result.append(city)

    for value in values or []:
        value = str(value).strip()
        if not value:
            continue

        for phrase, cities in CITY_PHRASES.items():
            if phrase in value:
                for city in cities:
                    add(city)
                value = value.replace(phrase, " ")

        for part in re.split(r"[,，;；、/|和及\s]+", value):
            part = part.strip()
            if not part:
                continue
            part = re.sub(r"(市|省)$", "", part)
            if part in CITY_ALIASES:
                add(CITY_ALIASES[part])
                continue
            if part in KNOWN_CITIES:
                add(part)
                continue
            found = [city for city in KNOWN_CITIES if city in part]
            if found:
                for city in found:
                    add(city)
            elif len(part) <= 8:
                add(part)
    return result


def _as_list(value):
    if isinstance(value, (list, tuple)):
        return [str(v).strip() for v in value if str(v).strip()]
    if value is None:
        return []
    text = str(value).strip()
    if not text:
        return []
    # AI 偶尔会用换行或 / 分隔多个岗位，但不拆 "-" 等可能属于岗位名的符号
    return [p.strip() for p in re.split(r"[\n;；]+", text) if p.strip()]


def _confidence(value):
    try:
        value = float(value)
    except (TypeError, ValueError):
        return 0.7
    return max(0.0, min(1.0, value))


def _other_channel_text(value):
    if isinstance(value, (list, tuple)):
        return "；".join(str(v).strip() for v in value if str(v).strip())
    return str(value or "").strip()


def validate_job(raw, row_text, source, source_path=""):
    """把 AI 返回的单条原始结果清洗成岗位池记录。"""
    company = str(raw.get("company", "") or "").strip()
    positions = []
    for position in _as_list(raw.get("positions")):
        if position not in positions:
            positions.append(position)
    city = normalize_cities(raw.get("city"))
    remote = raw.get("remote")
    if not isinstance(remote, bool):
        remote = None

    # 邮箱：AI 结果 + 原文正则，二者都必须在（行原文 ∪ AI 合并原文）中命中
    combined_text = str(raw.get("jd_text", "") or "")
    jd_text = combined_text if len(combined_text) >= len(row_text) else row_text
    search_text = (row_text + "\n" + jd_text).lower()

    emails = []
    for email in split_emails(raw.get("emails")):
        if email in search_text:
            emails.append(email)
    for email in split_emails(jd_text) + split_emails(row_text):
        if email not in emails:
            emails.append(email)

    naming_format = str(raw.get("naming_format", "") or "").strip()
    naming_format = naming_format.strip("\"'“”‘’")

    email_position_map = raw.get("email_position_map") or {}
    if not isinstance(email_position_map, dict):
        email_position_map = {}
    # 只保留真实存在的邮箱
    email_position_map = {
        str(k).strip().lower(): str(v).strip()
        for k, v in email_position_map.items()
        if str(k).strip().lower() in emails and str(v).strip()
    }

    other_channels = _other_channel_text(raw.get("other_channels"))
    channel_type = str(raw.get("channel_type", "") or "").strip().lower()
    if channel_type not in ("email", "email_plus_other", "other_only"):
        channel_type = "email_plus_other" if other_channels else "email"

    confidence = _confidence(raw.get("confidence"))

    flags = []
    if len(positions) > 1:
        flags.append("multi_position")
    if len(emails) > 1:
        flags.append("multi_email")
    if other_channels or channel_type in ("email_plus_other", "other_only"):
        flags.append("other_channel")
    if not emails:
        flags.append("missing_email")
    if confidence < 0.6 or not positions or not company:
        flags.append("low_confidence")
    if email_position_map:
        flags.append("email_position_map")

    blocking = {"multi_position", "multi_email", "missing_email",
                "low_confidence", "parse_error"}
    status = STATUS_NEEDS_REVIEW if blocking & set(flags) else STATUS_PENDING

    job = {
        "id": make_job_id(company, positions, emails, jd_text),
        "company": company,
        "positions": positions,
        "selected_positions": [],
        "city": city,
        "remote": remote,
        "emails": emails,
        "email_mode": "first" if len(emails) == 1 else "unresolved",
        "email_position_map": email_position_map,
        "naming_format": naming_format,
        "other_channels": other_channels,
        "channel_type": channel_type,
        "deadline": str(raw.get("deadline", "") or "").strip(),
        "jd_text": jd_text,
        "source_file": os.path.basename(source_path),
        "source_path": source_path,
        "source_sheet": source.get("sheet", ""),
        "source_row": source.get("row", 0),
        "imported_at": _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
        "flags": flags,
        "confidence": confidence,
        "status": status,
        "sent_at": "",
        "error": "",
        "skip_reason": "",
    }
    return job


# ---------------------------------------------------------------------------
# 语义层：AI 解析
# ---------------------------------------------------------------------------

AI_PROMPT_TEMPLATE = """你是一个招聘信息表格解析助手。下面是一个微信群实习信息 Excel 工作表的内容，按行号列出。
请判断每一行是否是一条独立的招聘/实习信息，并把信息提取成结构化数据。

## 工作表：{sheet_name}

## 表头区域（该 sheet 前几行，供你理解列含义，不一定是岗位）
{header_text}

## 待解析内容（行号从 {start_row} 到 {end_row}）
{data_text}

## 判断与提取规则
1. 群公告、广告、使用须知、表头、空行、装饰性文字 → is_job=false
2. 一条招聘信息可能有多个岗位，全部放进 positions 数组；不要遗漏
3. 一条招聘信息可能有多个邮箱，全部放进 emails 数组；如果原文明确说明不同邮箱对应不同岗位，填入 email_position_map（键是邮箱，值是对应岗位）；如果原文没说清对应关系，email_position_map 留空对象
4. city 填工作地点城市数组；"北上深"要拆成 ["北京","上海","深圳"]；"远程/线上"放进 remote=true，不要当作城市
5. remote 只能是 true / false，原文没说明就填 false
6. naming_format 只抄原文中明确要求的简历命名或邮件主题格式，保留占位符原文（如"姓名-学校-岗位"），不要自己编造；没有就填空字符串
7. other_channels 只填作为投递方式的链接、网申表单、微信、二维码、邮箱之外的方式；公司官网介绍不算投递方式
8. channel_type 三选一：email（只有邮箱）/ email_plus_other（邮箱+其他方式）/ other_only（只有其他方式）
9. 如果某一行是上一条招聘信息的续行（只补充职责、要求等，没有新的公司/岗位），把该行行号放进上一条的 source_rows 数组，不要单独输出
10. source_rows 填该岗位对应的所有原始行号（至少包含它自己所在的行）；不要返回原文，原文由程序根据行号拼接
11. confidence 填 0 到 1 的小数，表示你对这条提取结果的把握
12. emails 里的每个邮箱必须能在原文中找到，绝对不要编造邮箱
13. 只提取原文真实存在的信息，找不到就填空字符串或空数组

## 返回格式
严格返回一个 JSON 对象，不要包含任何其他文字：
{{"jobs": [
  {{
    "source_row": 8,
    "source_rows": [8],
    "is_job": true,
    "company": "公司名",
    "positions": ["岗位1", "岗位2"],
    "city": ["北京"],
    "remote": false,
    "emails": ["hr@example.com"],
    "email_position_map": {{}},
    "naming_format": "姓名-学校-岗位",
    "other_channels": "",
    "channel_type": "email",
    "deadline": "",
    "confidence": 0.9
  }}
]}}
"""


def _truncate(text, limit):
    text = str(text or "")
    return text if len(text) <= limit else text[:limit] + "…"


def _build_prompt(sheet, header_rows, chunk_rows):
    header_text = "\n".join(
        f"第{row[0]}行: {_truncate(row[2], HEADER_TEXT_LIMIT)}"
        for row in header_rows
    ) or "（无）"
    data_text = "\n".join(
        f"第{row[0]}行: {_truncate(row[2], ROW_TEXT_LIMIT)}"
        for row in chunk_rows
    )
    return AI_PROMPT_TEMPLATE.format(
        sheet_name=sheet.name,
        header_text=header_text,
        start_row=chunk_rows[0][0] if chunk_rows else 0,
        end_row=chunk_rows[-1][0] if chunk_rows else 0,
        data_text=data_text,
    )


def _parse_json_text(raw):
    raw = (raw or "").strip()
    if raw.startswith("```"):
        raw = raw.split("\n", 1)[-1]
        if raw.endswith("```"):
            raw = raw[:-3]
        raw = raw.strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            return json.loads(raw[start:end + 1])
        except json.JSONDecodeError:
            pass
    raise ValueError(f"AI 返回内容不是合法 JSON：{raw[:200]}")


def _call_ai_json(prompt, ai_config):
    from ai_extractor import _call_api
    raw = _call_api(
        [{"role": "user", "content": prompt}],
        ai_config,
        response_format={"type": "json_object"},
        max_tokens=8192,
        timeout=180,
    )
    return _parse_json_text(raw)


def _parse_chunk(sheet, header_rows, chunk_rows, ai_config, source_path):
    prompt = _build_prompt(sheet, header_rows, chunk_rows)
    data = _call_ai_json(prompt, ai_config)
    jobs_raw = data.get("jobs", []) if isinstance(data, dict) else []
    if not isinstance(jobs_raw, list):
        raise ValueError("AI 返回的 jobs 不是数组")

    row_map = {row[0]: row[2] for row in chunk_rows}
    chunk_min = chunk_rows[0][0]
    chunk_max = chunk_rows[-1][0]

    jobs = []
    for raw in jobs_raw:
        if not isinstance(raw, dict) or not raw.get("is_job", True):
            continue
        try:
            source_row = int(raw.get("source_row", 0))
        except (TypeError, ValueError):
            source_row = 0
        if source_row not in row_map:
            continue
        if not (chunk_min <= source_row <= chunk_max):
            continue

        # 合并该岗位对应的所有原始行（AI 只返回行号，原文由程序拼接，避免改写出错）
        source_rows = raw.get("source_rows")
        if not isinstance(source_rows, list):
            source_rows = [source_row]
        clean_rows = []
        for row_number in source_rows:
            try:
                row_number = int(row_number)
            except (TypeError, ValueError):
                continue
            if row_number in row_map and row_number not in clean_rows:
                clean_rows.append(row_number)
        if source_row not in clean_rows:
            clean_rows.insert(0, source_row)

        raw = dict(raw)
        raw["jd_text"] = "\n".join(row_map[r] for r in clean_rows)

        job = validate_job(
            raw,
            row_map[source_row],
            {"sheet": sheet.name, "row": source_row},
            source_path=source_path,
        )
        if not job["positions"] and not job["company"] and not job["emails"]:
            continue
        jobs.append(job)
    return jobs


def _make_chunks(rows):
    """按行数和总字数双重限制切块，避免单块输入过长。"""
    chunks = []
    current = []
    current_chars = 0
    for row in rows:
        row_chars = min(len(row[2]), ROW_TEXT_LIMIT)
        if current and (len(current) >= CHUNK_SIZE
                        or current_chars + row_chars > CHUNK_CHAR_BUDGET):
            chunks.append(current)
            current = []
            current_chars = 0
        current.append(row)
        current_chars += row_chars
    if current:
        chunks.append(current)
    return chunks


def parse_sheet(sheet, ai_config, source_path="", progress=None):
    """解析一个 sheet。返回 (jobs, warnings, failed_chunks)。"""
    rows = sheet.rows
    if not rows:
        return [], [], 0

    header_rows = rows[:HEADER_CONTEXT_ROWS]
    jobs = []
    warnings = []
    failed_chunks = 0
    chunks = _make_chunks(rows)
    total_chunks = len(chunks)

    for chunk_index, chunk_rows in enumerate(chunks):
        if progress:
            progress(sheet.name, chunk_index + 1, total_chunks)

        for attempt in range(2):
            try:
                chunk_jobs = _parse_chunk(
                    sheet, header_rows, chunk_rows, ai_config, source_path
                )
                jobs.extend(chunk_jobs)
                break
            except Exception as e:
                if attempt == 0:
                    continue
                failed_chunks += 1
                warnings.append(
                    f"{sheet.name} 第{chunk_rows[0][0]}~{chunk_rows[-1][0]}行解析失败：{e}"
                )

    # sheet 内去重（同一岗位被分块重复返回）
    seen = set()
    unique_jobs = []
    for job in jobs:
        key = (
            tuple(sorted(job["emails"])),
            re.sub(r"\s+", "", str(job.get("company", ""))).lower(),
            job["positions"][0] if job["positions"] else "",
        )
        if key in seen:
            continue
        seen.add(key)
        unique_jobs.append(job)
    return unique_jobs, warnings, failed_chunks


# ---------------------------------------------------------------------------
# 对外入口
# ---------------------------------------------------------------------------

def parse_file(path, ai_config, progress=None):
    """解析一个 Excel/CSV 文件。

    progress(stage, message) 或 progress(sheet_name, current, total) 由调用方决定，
    这里统一用 (message) 形式回调更方便界面显示。
    """
    if not os.path.exists(path):
        raise RuntimeError(f"文件不存在：{path}")
    if not ai_config or not ai_config.get("api_key"):
        raise RuntimeError("未配置 AI API Key，无法解析 Excel")

    fingerprint = file_fingerprint(path)

    def emit(message):
        if progress:
            try:
                progress(message)
            except Exception:
                pass

    emit(f"正在读取 {os.path.basename(path)} …")
    sheets, warnings = read_sheets(path)
    if not sheets:
        raise RuntimeError("文件里没有可读取的工作表")
    if not any(sheet.rows for sheet in sheets):
        raise RuntimeError("文件里没有文字内容")

    all_jobs = []
    failed_total = 0
    for sheet in sheets:
        if not sheet.rows:
            continue

        def sheet_progress(sheet_name, current, total, _fname=os.path.basename(path)):
            emit(f"{_fname} / {sheet_name}：第 {current}/{total} 块")

        jobs, sheet_warnings, failed = parse_sheet(
            sheet, ai_config, source_path=path, progress=sheet_progress
        )
        all_jobs.extend(jobs)
        warnings.extend(sheet_warnings)
        failed_total += failed

        if not jobs and not sheet_warnings:
            warnings.append(f"{sheet.name}：没有识别到岗位（可能全是公告或空表）")

    return {
        "file": path,
        "fingerprint": fingerprint,
        "jobs": all_jobs,
        "warnings": warnings,
        "ok": failed_total == 0,
        "failed_chunks": failed_total,
    }
