"""
csres.com (工标网) 标准查询模块
支持通过标准编号查询标准状态（现行/废止/已替代等）
"""

import re
import time
import logging
from datetime import datetime
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

# 会话配置
SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    "Accept-Encoding": "gzip, deflate",
    "Connection": "keep-alive",
})

# 尝试加载 csres.com 登录 Cookie（免费注册后可浏览200页/天）
# 优先级：环境变量 CSRES_COOKIE > csres_cookies.txt 文件
import os as _os
_COOKIE_FILE = _os.path.join(_os.path.dirname(__file__), "csres_cookies.txt")
_cookie_loaded = False

# 方式1：从环境变量读取（推荐，更安全）
_cookie_str = _os.environ.get("CSRES_COOKIE", "").strip()
if _cookie_str:
    SESSION.headers["Cookie"] = _cookie_str
    logger.info("已从环境变量 CSRES_COOKIE 加载 Cookie")
    _cookie_loaded = True

# 方式2：从文件读取（兼容旧方式）
if not _cookie_loaded and _os.path.exists(_COOKIE_FILE):
    try:
        with open(_COOKIE_FILE, "r") as _f:
            cookie_str = _f.read().strip()
        if cookie_str:
            SESSION.headers["Cookie"] = cookie_str
            logger.info("已从文件加载 csres.com Cookie")
            _cookie_loaded = True
    except Exception:
        pass

if not _cookie_loaded:
    logger.warning(
        "未配置 csres.com Cookie，查询可能受限。"
        "请设置环境变量 CSRES_COOKIE 或创建 csres_cookies.txt 文件。"
        "免费注册 csres.com 后可浏览200页/天。"
    )

# 搜索 URL 模板
SEARCH_URL = "http://www.csres.com/s.jsp"
DETAIL_URL = "http://www.csres.com/detail/{}.html"

# 请求超时
TIMEOUT = 15

# 查询间隔（秒），避免请求过快被封
REQUEST_DELAY = 2.5

# 最大并发数（降低并发减少被封风险）
MAX_WORKERS = 1

# 状态关键词映射
STATUS_KEYWORDS = {
    "现行": "现行有效",
    "即将实施": "即将实施",
    "已经实施": "现行有效",
    "已替代": "已被替代",
    "被替代": "已被替代",
    "已作废": "已废止",
    "废止": "已废止",
    "作废": "已废止",
    "过期": "已过期",
    "已发布": "已发布（未实施）",
    "被代替": "已被替代",
    "有更新版": "有更新版本",
    "部分废止": "部分废止",
    "尚未实施": "尚未实施",
}

# 替代标准信息提取正则
# 匹配模式: "被 GB/T 1.1-2020 替代", "替代标准：GB 50011-2010", "代替GB/T XXXX"
_REPLACE_PATTERNS = [
    # "被" 开头模式: 被 GB/T 1.1-2020 代替/替代
    re.compile(r"被\s*(?P<number>[A-Z]{1,6}[/\s]*[TZ]?\s*[\d.]+[—\-–−]\d{2,4})\s*[代替替代]+"),
    # "替代标准：" / "代替标准：" 模式
    re.compile(r"[替代代替]标准[：:]\s*(?P<number>[A-Z]{1,6}[/\s]*[TZ]?\s*[\d.]+[—\-–−]\d{2,4})"),
    # "由...替代" 模式: 由 GB/T XXXX-YYYY 替代
    re.compile(r"由\s*(?P<number>[A-Z]{1,6}[/\s]*[TZ]?\s*[\d.]+[—\-–−]\d{2,4})\s*[替代代替]"),
    # 括号内替代: "(被GB/T XXXX替代)"
    re.compile(r"[(（]被\s*(?P<number>[A-Z]{1,6}[/\s]*[TZ]?\s*[\d.]+[—\-–−]\d{2,4})\s*[替代代替][)）]"),
    # 直接格式: GB/T XXXX-YYYY代替
    re.compile(r"(?P<number>[A-Z]{1,6}[/\s]*[TZ]?\s*[\d.]+[—\-–−]\d{2,4})\s*[代替]"),
]

# 标准编号规范正则
_STANDARD_NUMBER_RE = re.compile(
    r"(?P<prefix>[A-Z]{1,6})\s*[/\s]*\s*[TZ]?\s*"
    r"(?P<num>[\d.]+)\s*[—\-–−]\s*"
    r"(?P<year>\d{2,4})"
)


def _parse_standard_number(text: str) -> dict | None:
    """从文本中解析标准编号的各个部分"""
    text = text.strip()
    m = _STANDARD_NUMBER_RE.search(text)
    if not m:
        return None
    prefix = m.group("prefix")
    num = m.group("num")
    year = m.group("year")
    # 判断是否有 /T (推荐标准)
    has_t = bool(re.search(rf"{re.escape(prefix)}\s*/\s*T", text, re.IGNORECASE))
    if has_t:
        full_prefix = f"{prefix}/T"
    else:
        full_prefix = prefix
    return {
        "full_number": f"{full_prefix} {num}-{year}",
        "prefix": full_prefix,
        "number": num,
        "year": year,
    }


def _extract_replacement_from_text(text: str) -> dict:
    """
    从文本中提取替代标准信息

    返回: {"replace_std_number": str, "replace_std_name": str, "replace_std_publish_date": str, "replace_std_date": str}
    """
    result = {
        "replace_std_number": "",
        "replace_std_name": "",
        "replace_std_publish_date": "",
        "replace_std_date": "",
    }

    if not text:
        return result

    # 尝试各种正则模式提取替代标准编号
    for pattern in _REPLACE_PATTERNS:
        m = pattern.search(text)
        if m:
            raw_number = m.group("number").strip()
            parsed = _parse_standard_number(raw_number)
            if parsed:
                result["replace_std_number"] = parsed["full_number"]
            else:
                result["replace_std_number"] = raw_number
            break

    # 尝试提取多个日期（发布日期和实施日期）
    date_matches = re.findall(r"(\d{4})[—\-–−](\d{2})[—\-–−](\d{2})", text)
    if not date_matches:
        date_matches = re.findall(r"(\d{4})年(\d{1,2})月(\d{1,2})日", text)

    if len(date_matches) >= 2:
        # 两个日期：第一个可能是发布日期，第二个是实施日期
        result["replace_std_publish_date"] = f"{date_matches[0][0]}-{date_matches[0][1]}-{date_matches[0][2]}"
        result["replace_std_date"] = f"{date_matches[1][0]}-{date_matches[1][1]}-{date_matches[1][2]}"
    elif len(date_matches) == 1:
        # 只有一个日期，当作实施日期
        result["replace_std_date"] = f"{date_matches[0][0]}-{date_matches[0][1]}-{date_matches[0][2]}"

    # 尝试从上下文中提取替代标准名称（紧跟在编号后的中文文本）
    if result["replace_std_number"]:
        idx = text.find(result["replace_std_number"])
        if idx >= 0:
            after = text[idx + len(result["replace_std_number"]):].strip()
            # 提取中文名称（到下一个标点或关键词为止）
            name_match = re.match(r"[一-鿿\w\s《》]+", after)
            if name_match:
                potential_name = name_match.group().strip()
                # 过滤掉明显不是名称的内容
                if len(potential_name) > 4 and not any(kw in potential_name for kw in ["替代", "代替", "废止"]):
                    result["replace_std_name"] = potential_name[:80]

    return result


def _gb2312_encode(text: str) -> str:
    """尝试用 GB2312 编码 URL 参数（中文场景）"""
    try:
        return quote(text.encode("gb2312"))
    except Exception:
        return quote(text.encode("utf-8"))


def _clean_standard_number(number: str) -> str:
    """清洗标准编号，去除多余空白和特殊字符"""
    if not number:
        return ""
    number = str(number).strip()
    # 去除 Excel 可能引入的不可见字符
    number = re.sub(r"[​‌‍‎‏﻿]", "", number)
    return number


def _strip_year(standard_number: str) -> str:
    """
    去除标准编号中的年份，用于更广泛的搜索
    例如: GB/T 13761.1-2009 → GB/T 13761.1
          GB 50011-2010 → GB 50011
          ISO 9001:2015 → ISO 9001

    注意：编号部分太短时保留完整编号避免误匹配
    """
    number = standard_number.strip()
    without_year = re.sub(r"[-:–—]\s*\d{2,4}\s*$", "", number).strip()

    # 提取编号中的数字部分（去除前缀如 GB、GB/T、ISO 等）
    num_part = re.sub(r"^[A-Z]{1,8}\s*(/\s*[TZ]{0,3})?\s*", "", without_year)
    # 数字部分太短（如 "1.1"），保留完整编号
    if len(num_part.replace(".", "").replace(" ", "")) < 4:
        return number

    return without_year


def _identify_status(text: str) -> str:
    """从文本中识别标准状态"""
    if not text:
        return "未知"

    text_stripped = text.strip()
    for keyword, label in STATUS_KEYWORDS.items():
        if keyword in text_stripped:
            return label

    return "未知"


def _normalize_number(s: str) -> str:
    """标准化标准编号用于比较：去空格、转大写"""
    return re.sub(r"\s+", "", s.upper())


def _parse_search_results(html: str, query_number: str) -> dict | None:
    """
    解析 csres.com 搜索结果页面 HTML

    返回:
        {
            "number": str,       # 标准编号
            "name": str,         # 标准名称
            "status": str,       # 状态
            "publish_date": str, # 发布日期
            "implement_date": str, # 实施日期
            "replace_info": str, # 替代信息
            "note": str,         # 备注
        }
        或 None（解析失败）
    """
    soup = BeautifulSoup(html, "lxml")

    result = {
        "number": query_number,
        "name": "",
        "status": "未知",
        "publish_date": "",
        "implement_date": "",
        "replace_info": "",
        "replace_std_number": "",
        "replace_std_name": "",
        "replace_std_publish_date": "",
        "replace_std_date": "",
        "note": "",
    }

    # ---- 先查找详情链接（优先匹配当前标准编号） ----
    detail_links = soup.find_all("a", href=re.compile(r"/detail/\d+\.html"))
    detail_url = None
    # 优先选择链接文本匹配当前查询标准编号的详情页
    query_norm = _normalize_number(query_number)
    for link in detail_links:
        link_text = _normalize_number(link.get_text(strip=True))
        if query_norm in link_text or link_text in query_norm:
            href = link.get("href", "")
            detail_url = f"http://www.csres.com{href}" if href.startswith("/") else href
            break
    # 没找到匹配的，用第一个详情链接
    if not detail_url and detail_links:
        href = detail_links[0].get("href", "")
        if href:
            detail_url = f"http://www.csres.com{href}" if href.startswith("/") else href

    # ---- 策略1: 查找标准详情页链接或表格 ----
    # csres.com 搜索结果通常在表格中
    matched_in_table = False
    tables = soup.find_all("table")
    for table in tables:
        rows = table.find_all("tr")
        if not rows:
            continue

        # 尝试识别表头行
        header_texts = []
        data_rows = []

        for row in rows:
            cells = row.find_all(["td", "th"])
            cell_texts = [c.get_text(strip=True) for c in cells]
            # 跳过把所有数据合并在一起的大单元格（长度>200的不是正常表格）
            if len(cells) <= 2 and any(len(t) > 200 for t in cell_texts):
                continue

            # 判断是表头还是数据行
            combined = "".join(cell_texts)
            if any(kw in combined for kw in ["标准编号", "标准名称", "标准号", "状态", "发布日期"]):
                header_texts = cell_texts
            elif any(kw in combined for kw in ["现行", "废止", "已替代", "即将实施", "GB", "ISO", "ASTM"]):
                data_rows.append(cell_texts)

        # 如果找到了表头和数据行，按列提取
        if header_texts and data_rows:
            # 确定列索引（优先匹配精确的短文本，跳过合并的大文本）
            col_map = {}
            for i, h in enumerate(header_texts):
                # 跳过超长文本（合并单元格），优先使用精确的短表头
                if len(h) > 50:
                    continue
                if any(kw in h for kw in ["标准编号", "标准号", "编号"]) and "number" not in col_map:
                    col_map["number"] = i
                elif any(kw in h for kw in ["标准名称", "名称"]) and "name" not in col_map:
                    col_map["name"] = i
                elif any(kw in h for kw in ["状态"]) and "status" not in col_map:
                    col_map["status"] = i
                elif any(kw in h for kw in ["发布日期", "批准日期"]) and "publish_date" not in col_map:
                    col_map["publish_date"] = i
                elif any(kw in h for kw in ["实施日期"]) and "implement_date" not in col_map:
                    col_map["implement_date"] = i
                elif any(kw in h for kw in ["替代标准", "代替标准"]) and "replace_std_full" not in col_map:
                    col_map["replace_std_full"] = i
                elif any(kw in h for kw in ["替代", "代替"]) and "replace_info" not in col_map:
                    col_map["replace_info"] = i

            # 提取第一个匹配的数据行
            for row_data in data_rows:
                row_number = row_data[col_map["number"]] if "number" in col_map and col_map["number"] < len(row_data) else ""
                # 精确匹配标准编号
                if row_number and _numbers_similar(row_number, query_number):
                    if "name" in col_map and col_map["name"] < len(row_data):
                        result["name"] = row_data[col_map["name"]]
                    if "status" in col_map and col_map["status"] < len(row_data):
                        result["status"] = _identify_status(row_data[col_map["status"]])
                    if "publish_date" in col_map and col_map["publish_date"] < len(row_data):
                        result["publish_date"] = row_data[col_map["publish_date"]]
                    if "implement_date" in col_map and col_map["implement_date"] < len(row_data):
                        result["implement_date"] = row_data[col_map["implement_date"]]
                    if "replace_info" in col_map and col_map["replace_info"] < len(row_data):
                        result["replace_info"] = row_data[col_map["replace_info"]]
                    if "replace_std_full" in col_map and col_map["replace_std_full"] < len(row_data):
                        full_text = row_data[col_map["replace_std_full"]]
                        parsed = _extract_replacement_from_text(full_text)
                        result["replace_std_number"] = parsed["replace_std_number"] or full_text[:80]
                        result["replace_std_name"] = parsed["replace_std_name"]

                    if result["replace_info"]:
                        repl_info = _extract_replacement_from_text(result["replace_info"])
                        if repl_info["replace_std_number"] and not result["replace_std_number"]:
                            result["replace_std_number"] = repl_info["replace_std_number"]
                        if repl_info["replace_std_name"] and not result["replace_std_name"]:
                            result["replace_std_name"] = repl_info["replace_std_name"]
                        if repl_info["replace_std_date"] and not result["replace_std_date"]:
                            result["replace_std_date"] = repl_info["replace_std_date"]

                    matched_in_table = True
                    break  # 跳出数据行循环
            if matched_in_table:
                break  # 跳出表格循环

    page_text = soup.get_text()

    # ---- 策略0: 检测是否被 csres.com 限流 ----
    if any(kw in page_text for kw in ["无权访问", "超出我们允许的范围", "访问已经超出"]):
        result["status"] = "被限流"
        result["note"] = "csres.com 访问受限（免费用户浏览页数达上限），建议注册会员或稍后重试"
        return result

    # ---- 策略2: （仅在未匹配表格时）检查是否是"没有找到" ----
    if not matched_in_table:
        if any(kw in page_text for kw in ["没有找到", "未找到", "无结果", "抱歉"]):
            result["status"] = "未收录"
            result["note"] = "工标网未收录此标准"
            return result

    # ---- 策略3: （仅在未匹配表格时）全文搜索状态关键词 ----
    if not matched_in_table:
        has_standard_content = bool(
            re.search(r"(GB[/\s]|GB/T|ISO|ASTM|IEC|EN|DIN|JIS|BS|NF)", page_text) or
            detail_links or
            any(kw in page_text for kw in ["标准编号", "标准名称", "状态", "实施日期"])
        )
        if has_standard_content and result["status"] == "未知":
            for keyword, label in STATUS_KEYWORDS.items():
                if keyword in page_text:
                    idx = page_text.find(keyword)
                    context = page_text[max(0, idx - 50): idx + 100]
                    result["status"] = label
                    result["note"] = context.strip().replace("\n", " ")[:200]
                    break

    # ---- 策略4: 从全文提取替代标准信息 ----
    replaced_statuses = {"已被替代", "已废止", "已过期", "有更新版本", "部分废止"}
    if result["status"] in replaced_statuses and not result["replace_std_number"]:
        repl_info = _extract_replacement_from_text(page_text)
        if repl_info["replace_std_number"]:
            result["replace_std_number"] = repl_info["replace_std_number"]
            result["replace_std_name"] = repl_info["replace_std_name"]
            result["replace_std_date"] = repl_info["replace_std_date"]

    # ---- 策略5: 设置详情链接提示 ----
    if detail_links and not matched_in_table:
        result["note"] = f"找到 {len(detail_links)} 条相关结果，请手动核实"
        first_link_text = detail_links[0].get_text(strip=True)
        if first_link_text and not result["name"]:
            result["name"] = first_link_text

    # ---- 策略6: 从详情页获取完整信息 ----
    # 发布时间在搜索结果页中通常不显示，需要从详情页获取
    # 替代标准信息也只在详情页中完整展示
    need_detail = (
        (matched_in_table and not result["publish_date"])  # 匹配到了但缺发布日期
        or (result["status"] in replaced_statuses)         # 需要替代标准信息
        or (not matched_in_table and detail_url)            # 未匹配到表格但有详情链接
    )
    if need_detail and detail_url:
        _fetch_detail_replacement(detail_url, result)

    # 最终兜底
    if result["status"] == "未知" and not result["name"]:
        result["status"] = "查询失败"
        result["note"] = "无法解析查询结果"

    return result if result["name"] or result["status"] != "未知" else None


def _fetch_detail_replacement(detail_url: str, result: dict):
    """
    从详情页获取替代标准的完整信息
    """
    for attempt in range(3):
        try:
            if attempt > 0:
                time.sleep(1.5)
            logger.info(f"获取详情页: {detail_url}")
            resp = SESSION.get(detail_url, timeout=TIMEOUT)
            resp.raise_for_status()
            break
        except Exception as e:
            if attempt < 2:
                logger.warning(f"详情页获取重试 {attempt+1}/3: {detail_url}")
                continue
            logger.warning(f"详情页获取失败: {detail_url} - {e}")
            return

    try:
        if resp.encoding and resp.encoding.lower() in ("iso-8859-1", "latin-1"):
            resp.encoding = "gbk"
        elif not resp.apparent_encoding or resp.apparent_encoding.lower() in ("ascii",):
            resp.encoding = "gbk"

        soup = BeautifulSoup(resp.text, "lxml")
        page_text = soup.get_text()

        # 策略A: 查找详情页的字段列表（常见格式：字段名 + 字段值）
        # csres.com 详情页通常有固定的字段布局
        field_patterns = [
            # 表格式: <td>替代标准</td><td>GB/T XXXX-YYYY</td>
            # 或 <tr><th>替代标准</th><td>...</td></tr>
        ]

        # 查找所有 th/td 标签对，寻找"替代标准"相关字段
        all_rows = soup.find_all("tr")
        for row in all_rows:
            cells = row.find_all(["th", "td"])
            if len(cells) >= 2:
                label = cells[0].get_text(strip=True)
                value = cells[1].get_text(strip=True)

                if any(kw in label for kw in ["替代情况", "替代标准", "代替标准"]):
                    # csres.com 详情页用 "替代情况：" 作为标签
                    # value 格式: "被GB/T 1.1-2020代替;替代GB/T 1.1-2000"
                    repl_info = _extract_replacement_from_text(value)
                    if repl_info["replace_std_number"]:
                        parsed = _parse_standard_number(repl_info["replace_std_number"])
                        if parsed:
                            result["replace_std_number"] = parsed["full_number"]
                    elif value and _parse_standard_number(value):
                        parsed = _parse_standard_number(value)
                        result["replace_std_number"] = parsed["full_number"]
                    if repl_info["replace_std_name"] and not _parse_standard_number(repl_info["replace_std_name"]):
                        result["replace_std_name"] = repl_info["replace_std_name"]

                if any(kw in label for kw in ["被替代标准", "被代替标准"]):
                    if not result["replace_std_number"]:
                        repl_info = _extract_replacement_from_text(value)
                        if repl_info["replace_std_number"]:
                            result["replace_std_number"] = repl_info["replace_std_number"]
                        if repl_info["replace_std_name"]:
                            result["replace_std_name"] = repl_info["replace_std_name"]

        # 策略B: 全文扫描替代信息（只提取编号和名称，日期由后续查询获取）
        if not result["replace_std_number"]:
            for keyword in ["替代标准", "代替标准", "被替代", "被代替", "替代"]:
                idx = page_text.find(keyword)
                if idx >= 0:
                    context = page_text[idx:idx + 200]
                    repl_info = _extract_replacement_from_text(context)
                    if repl_info["replace_std_number"]:
                        result["replace_std_number"] = repl_info["replace_std_number"]
                        if repl_info["replace_std_name"]:
                            result["replace_std_name"] = repl_info["replace_std_name"]
                        break

        # 策略C: 查找原标准自身的日期信息（发布日期、实施日期）
        # 注意：这里只设置原标准的日期。替代标准的日期由 _query_replacement_standard 单独获取
        if not result["publish_date"] or not result["implement_date"]:
            for row in all_rows:
                cells = row.find_all(["th", "td"])
                if len(cells) >= 2:
                    label = cells[0].get_text(strip=True)
                    value = cells[1].get_text(strip=True)

                    if len(label) > 100:
                        continue

                    if "实施日期" in label and not result["implement_date"]:
                        dm = _extract_date(value)
                        if dm:
                            result["implement_date"] = dm
                        elif value.strip():
                            result["implement_date"] = value.strip()[:20]

                    if "发布日期" in label and not result["publish_date"]:
                        dm = _extract_date(value)
                        if dm:
                            result["publish_date"] = dm
                        elif value.strip():
                            result["publish_date"] = value.strip()[:20]

        if result["replace_std_number"]:
            logger.info(f"详情页提取到替代标准: {result['replace_std_number']}")

    except Exception as e:
        logger.warning(f"详情页获取失败: {detail_url} - {e}")


def _numbers_similar(a: str, b: str) -> bool:
    """判断两个标准编号是否相似（忽略空格、大小写差异）"""
    return _normalize_number(a) == _normalize_number(b)


def query_standard(standard_number: str) -> dict:
    """
    查询单个标准的状态

    Args:
        standard_number: 标准编号，如 "GB/T 1.1-2020"

    Returns:
        {
            "number": str,
            "name": str,
            "status": str,
            "publish_date": str,
            "implement_date": str,
            "replace_info": str,
            "note": str,
        }
    """
    standard_number = _clean_standard_number(standard_number)
    _empty = _make_empty_result

    if not standard_number:
        return _empty(standard_number or "", status="无效编号", note="标准编号为空")

    # 搜索时去除年份，获得更广泛的匹配结果（各版本信息）
    search_keyword = _strip_year(standard_number)
    # 如果去除年份后太短（如只剩"GB"），则保留原样
    if len(search_keyword) < 4:
        search_keyword = standard_number

    # 编码关键词（对中文内容用 GB2312，纯 ASCII 用默认）
    try:
        encoded_keyword = _gb2312_encode(search_keyword)
    except Exception:
        encoded_keyword = quote(search_keyword)

    url = f"{SEARCH_URL}?keyword={encoded_keyword}&pageNum=1"

    for attempt in range(3):  # 最多重试3次
        try:
            if attempt > 0:
                wait = REQUEST_DELAY * (attempt + 1)
                logger.info(f"重试 {attempt+1}/3: {standard_number} (等待{wait:.0f}s)")
                time.sleep(wait)

            logger.info(f"查询: {standard_number} -> {url}")
            resp = SESSION.get(url, timeout=TIMEOUT)

            # 如果被限流（503/429等），重试
            if resp.status_code in (429, 503, 502):
                logger.warning(f"可能被限流({resp.status_code}): {standard_number}")
                continue

            resp.raise_for_status()

            # csres.com 使用 GB2312/GBK 编码
            if resp.encoding and resp.encoding.lower() in ("iso-8859-1", "latin-1"):
                resp.encoding = "gbk"
            elif not resp.apparent_encoding or resp.apparent_encoding.lower() in ("ascii",):
                resp.encoding = "gbk"

            html = resp.text
            result = _parse_search_results(html, standard_number)

            if result:
                if result["replace_std_number"]:
                    _query_replacement_standard(result)
                    # 验证替代标准确实比原标准新，否则清除替代信息
                    _validate_replacement(result)
                return result

            return _fallback_query(standard_number)

        except requests.Timeout:
            if attempt < 2:
                logger.warning(f"查询超时, 将重试: {standard_number}")
                continue
            logger.warning(f"查询超时(已重试): {standard_number}")
            return _make_empty_result(standard_number, status="查询超时", note="请求超时，请稍后重试")

        except requests.ConnectionError:
            if attempt < 2:
                logger.warning(f"连接失败, 将重试: {standard_number}")
                continue
            logger.warning(f"连接失败(已重试): {standard_number}")
            return _make_empty_result(standard_number, status="网络错误", note="无法连接到工标网(csres.com)")

        except Exception as e:
            if attempt < 2:
                logger.warning(f"查询异常, 将重试: {standard_number} - {e}")
                continue
            logger.error(f"查询异常(已重试): {standard_number} - {e}")
            return _make_empty_result(standard_number, status="查询出错", note=str(e)[:200])
    # 所有重试均已失败，返回错误
    return _make_empty_result(standard_number, status="查询出错", note="未知错误")


def _validate_replacement(result: dict):
    """
    验证替代标准确实比原标准新，并根据替代标准日期与查询日期的比较判断状态。
    - 替代标准实施日期 > 查询日期（今天）：状态改为"已过期"
    - 替代标准发布日期 > 查询日期（今天）：状态改为"即将过期"
    - 替代标准实施日期 <= 查询日期（今天）：替代已生效，状态改为"已过期"
    - 替代标准更旧或同年：清除替代信息（非真正的替代）
    """
    repl_number = result.get("replace_std_number", "")
    repl_date = result.get("replace_std_date", "") or result.get("replace_std_publish_date", "")
    orig_date = result.get("implement_date", "") or result.get("publish_date", "")

    if not repl_number:
        return

    # 如果没有替代标准的日期（查询失败），保守处理：清除替代信息
    if not repl_date:
        logger.info(f"替代标准缺少日期信息({repl_number}), 清除")
        result["replace_std_number"] = ""
        result["replace_std_name"] = ""
        result["replace_std_publish_date"] = ""
        result["replace_std_date"] = ""
        return

    # 比较年份判断替代是否有效
    valid_replacement = True
    if repl_date and orig_date:
        try:
            repl_year = int(str(repl_date)[:4])
            orig_year = int(str(orig_date)[:4])
            if repl_year <= orig_year:
                logger.info(f"替代标准未更新({repl_number}: {repl_year} <= {orig_year}), 清除")
                valid_replacement = False
        except (ValueError, TypeError):
            pass

    if valid_replacement:
        today_str = datetime.now().strftime("%Y-%m-%d")
        repl_impl_date = result.get("replace_std_date", "")       # 替代标准实施日期
        repl_pub_date = result.get("replace_std_publish_date", "")  # 替代标准发布日期

        if repl_impl_date and repl_impl_date > today_str:
            # 替代标准实施日期 > 查询日期 → 已过期
            result["status"] = "已过期"
            result["note"] = (result.get("note", "") + f" 已被 {repl_number} 替代").strip()
        elif repl_pub_date and repl_pub_date > today_str:
            # 替代标准发布日期 > 查询日期 → 即将过期
            result["status"] = "即将过期"
            result["note"] = (result.get("note", "") + f" 将被 {repl_number} 替代").strip()
        elif repl_impl_date and repl_impl_date <= today_str:
            # 替代标准已实施 → 已过期
            result["status"] = "已过期"
            result["note"] = (result.get("note", "") + f" 已被 {repl_number} 替代").strip()
        else:
            # 存在替代标准但日期不明确 → 即将过期（保守）
            result["status"] = "即将过期"
            result["note"] = (result.get("note", "") + f" 将被 {repl_number} 替代").strip()
    else:
        result["replace_std_number"] = ""
        result["replace_std_name"] = ""
        result["replace_std_publish_date"] = ""
        result["replace_std_date"] = ""


def _query_replacement_standard(result: dict):
    """
    查询替代标准自身的详细信息（名称、发布日期、实施日期）
    先搜索替代标准编号，找到后通过详情页获取准确日期
    """
    repl_number = result["replace_std_number"]
    if not repl_number or _parse_standard_number(repl_number) is None:
        return

    try:
        logger.info(f"查询替代标准详情: {repl_number}")
        time.sleep(0.5)

        encoded = _gb2312_encode(repl_number)
        url = f"{SEARCH_URL}?keyword={encoded}&pageNum=1"
        resp = SESSION.get(url, timeout=TIMEOUT)
        resp.raise_for_status()

        if resp.encoding and resp.encoding.lower() in ("iso-8859-1", "latin-1"):
            resp.encoding = "gbk"

        soup = BeautifulSoup(resp.text, "lxml")
        page_text = soup.get_text()

        # 查找该标准的详情页链接
        repl_detail_url = None
        detail_links = soup.find_all("a", href=re.compile(r"/detail/\d+\.html"))
        for link in detail_links:
            link_text = link.get_text(strip=True)
            # 检查链接文本是否匹配替代标准编号
            if repl_number.replace(" ", "").upper() in link_text.replace(" ", "").upper():
                href = link.get("href", "")
                repl_detail_url = f"http://www.csres.com{href}" if href.startswith("/") else href
                break
        if not repl_detail_url and detail_links:
            # 取第一个详情链接
            href = detail_links[0].get("href", "")
            repl_detail_url = f"http://www.csres.com{href}" if href.startswith("/") else href

        # 从搜索页表格提取名称
        tables = soup.find_all("table")
        for table in tables:
            rows = table.find_all("tr")
            header_texts = []
            data_rows = []

            for row in rows:
                cells = row.find_all(["td", "th"])
                cell_texts = [c.get_text(strip=True) for c in cells]
                combined = "".join(cell_texts)

                if any(kw in combined for kw in ["标准编号", "标准名称", "标准号", "状态"]):
                    header_texts = cell_texts
                elif any(kw in combined for kw in ["现行", "废止", "GB", "ISO"]):
                    data_rows.append(cell_texts)

            if header_texts and data_rows:
                col_map = {}
                for i, h in enumerate(header_texts):
                    if any(kw in h for kw in ["标准编号", "标准号"]):
                        col_map["number"] = i
                    elif any(kw in h for kw in ["标准名称", "名称"]):
                        col_map["name"] = i

                for row_data in data_rows:
                    row_number = row_data[col_map["number"]] if "number" in col_map and col_map["number"] < len(row_data) else ""
                    if row_number and _numbers_similar(row_number, repl_number):
                        if "name" in col_map and col_map["name"] < len(row_data) and not result["replace_std_name"]:
                            result["replace_std_name"] = row_data[col_map["name"]]
                        break

        # 从详情页提取准确的日期
        if repl_detail_url:
            try:
                logger.info(f"获取替代标准详情页: {repl_detail_url}")
                time.sleep(0.3)
                detail_resp = SESSION.get(repl_detail_url, timeout=TIMEOUT)
                detail_resp.raise_for_status()
                if detail_resp.encoding and detail_resp.encoding.lower() in ("iso-8859-1", "latin-1"):
                    detail_resp.encoding = "gbk"

                detail_soup = BeautifulSoup(detail_resp.text, "lxml")
                detail_rows = detail_soup.find_all("tr")

                for row in detail_rows:
                    cells = row.find_all(["th", "td"])
                    if len(cells) >= 2:
                        label = cells[0].get_text(strip=True)
                        value = cells[1].get_text(strip=True)

                        # 跳过把所有字段合并在一起的大文本单元格（长度>100说明是合并单元格）
                        if len(label) > 100:
                            continue

                        # 使用独立 if 而非 elif，确保每个字段都能被检查
                        if any(kw in label for kw in ["标准名称"]) and not result["replace_std_name"]:
                            if value and len(value) < 200:
                                result["replace_std_name"] = value[:80]

                        if any(kw in label for kw in ["发布日期"]) and not result["replace_std_publish_date"]:
                            dm = _extract_date(value)
                            if dm:
                                result["replace_std_publish_date"] = dm
                            elif value.strip():
                                result["replace_std_publish_date"] = value.strip()[:20]

                        if any(kw in label for kw in ["实施日期"]) and not result["replace_std_date"]:
                            dm = _extract_date(value)
                            if dm:
                                result["replace_std_date"] = dm
                            elif value.strip():
                                result["replace_std_date"] = value.strip()[:20]
            except Exception as e:
                logger.warning(f"获取替代标准详情页失败: {repl_detail_url} - {e}")

        logger.info(f"替代标准详情: {repl_number} -> {result['replace_std_name'][:40]} / {result['replace_std_publish_date']} / {result['replace_std_date']}")

    except Exception as e:
        logger.warning(f"查询替代标准详情失败: {repl_number} - {e}")


def _extract_date(text: str) -> str | None:
    """从文本中提取 YYYY-MM-DD 格式的日期"""
    if not text:
        return None
    text = text.strip()
    # 尝试多种日期格式
    for pat in [
        r"(\d{4})[—\-–−](\d{2})[—\-–−](\d{2})",    # 2020-03-31
        r"(\d{4})[年]\s*(\d{1,2})[月]\s*(\d{1,2})[日]?",  # 2020年3月31日
        r"(\d{4})\.(\d{1,2})\.(\d{1,2})",              # 2020.03.31
        r"(\d{4})/(\d{1,2})/(\d{1,2})",                 # 2020/03/31
    ]:
        m = re.search(pat, text)
        if m:
            return f"{m.group(1)}-{int(m.group(2)):02d}-{int(m.group(3)):02d}"
    return None


def _make_empty_result(number="", status="未知", note="", **kwargs) -> dict:
    """创建统一格式的空结果"""
    return {
        "number": number,
        "name": kwargs.get("name", ""),
        "status": status,
        "publish_date": kwargs.get("publish_date", ""),
        "implement_date": kwargs.get("implement_date", ""),
        "replace_info": kwargs.get("replace_info", ""),
        "replace_std_number": kwargs.get("replace_std_number", ""),
        "replace_std_name": kwargs.get("replace_std_name", ""),
        "replace_std_publish_date": kwargs.get("replace_std_publish_date", ""),
        "replace_std_date": kwargs.get("replace_std_date", ""),
        "note": note,
    }


def _fallback_query(standard_number: str) -> dict:
    """
    备用查询：尝试 f.csres.com
    """
    try:
        encoded = _gb2312_encode(standard_number)
        url = f"http://f.csres.com/s.jsp?keyword={encoded}&pageNum=1"
        resp = SESSION.get(url, timeout=TIMEOUT)
        resp.raise_for_status()

        if resp.encoding and resp.encoding.lower() in ("iso-8859-1", "latin-1"):
            resp.encoding = "gbk"

        result = _parse_search_results(resp.text, standard_number)
        if result:
            return result
    except Exception as e:
        logger.warning(f"备用查询失败: {standard_number} - {e}")

    return _make_empty_result(standard_number, status="未找到", note="在工标网中未找到该标准信息")


def batch_query(standard_numbers: list[str], progress_callback=None) -> list[dict]:
    """
    批量查询标准状态

    Args:
        standard_numbers: 标准编号列表
        progress_callback: 进度回调函数 callback(current, total, result)

    Returns:
        查询结果列表（保持输入顺序）
    """
    # 去重但保持顺序
    seen = set()
    unique_numbers = []
    for n in standard_numbers:
        cleaned = _clean_standard_number(n)
        if cleaned and cleaned not in seen:
            unique_numbers.append(cleaned)
            seen.add(cleaned)
        elif not cleaned:
            unique_numbers.append(n)  # 保留空值位置

    total = len(unique_numbers)
    results = [None] * total
    completed = 0

    logger.info(f"开始批量查询 {total} 条标准...")

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        # 提交所有任务
        future_to_index = {}
        for i, num in enumerate(unique_numbers):
            if not _clean_standard_number(num):
                # 空值直接跳过
                results[i] = _make_empty_result(num, status="无效编号", note="标准编号为空")
                completed += 1
                if progress_callback:
                    progress_callback(completed, total, results[i])
                continue

            future = executor.submit(_query_with_delay, num, i)
            future_to_index[future] = i

        # 收集结果
        for future in as_completed(future_to_index):
            idx, result = future.result()
            results[idx] = result
            completed += 1

            if progress_callback:
                progress_callback(completed, total, result)

            logger.info(f"进度: {completed}/{total} - {result['number']}: {result['status']}")

    logger.info(f"批量查询完成: {completed}/{total}")
    return results


def _query_with_delay(standard_number: str, index: int) -> tuple[int, dict]:
    """带延迟的单次查询，用于线程池"""
    # 在线程池中，各线程错开请求时间
    time.sleep(REQUEST_DELAY * (index % MAX_WORKERS))
    result = query_standard(standard_number)
    return index, result


def get_expired_standards(results: list[dict]) -> list[dict]:
    """从查询结果中筛选出已过期/废止的标准"""
    expired_statuses = {"已废止", "已被替代", "已过期", "有更新版本", "部分废止"}
    return [r for r in results if r.get("status") in expired_statuses]


def get_active_standards(results: list[dict]) -> list[dict]:
    """从查询结果中筛选出当前有效的标准"""
    active_statuses = {"现行有效", "即将实施"}
    return [r for r in results if r.get("status") in active_statuses]
