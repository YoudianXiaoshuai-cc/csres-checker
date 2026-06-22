"""
samr.gov.cn (全国标准信息公共服务平台) 标准查询模块
官方政府平台，作为 csres.com 和 spc.org.cn 的补充数据源

搜索接口: /search/stdPage?q=<keyword>
详情接口: /gb/search/gbDetailed?id=<pid>
"""

import re
import time
import logging
from urllib.parse import quote
from concurrent.futures import ThreadPoolExecutor, as_completed

import requests
from bs4 import BeautifulSoup

logger = logging.getLogger(__name__)

SESSION = requests.Session()
SESSION.headers.update({
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
})

# 搜索和详情 URL
SEARCH_URL = "https://std.samr.gov.cn/search/stdPage"
DETAIL_URL = "https://std.samr.gov.cn/gb/search/gbDetailed"

# 请求超时
TIMEOUT = 15

# 查询间隔（秒），政府网站较稳定，可适当降低
REQUEST_DELAY = 1.5

# 最大并发数
MAX_WORKERS = 1

# 状态映射
_STATUS_MAP = {
    "现行": "现行有效",
    "即将实施": "即将实施",
    "废止": "已废止",
    "被代替": "已被替代",
    "已废止": "已废止",
    "尚未实施": "尚未实施",
    "已发布": "已发布（未实施）",
}

# 标准编号规范化正则
_STANDARD_NUMBER_RE = re.compile(
    r"(?P<prefix>[A-Z]{1,8})\s*/\s*\s*[TZ]{0,3}\s*"
    r"(?P<num>[\d.]+)\s*[—\-–−]\s*"
    r"(?P<year>\d{2,4})"
)


def _normalize_std_number(s: str) -> str:
    """去除标准编号中的所有空格，用于比较"""
    return re.sub(r"\s+", "", s.upper())


def _clean_standard_number(number: str) -> str:
    """清洗标准编号"""
    if not number:
        return ""
    number = str(number).strip()
    number = re.sub(r"[​‌‍‎‏﻿]", "", number)
    return number


def _strip_year(standard_number: str) -> str:
    """去除标准编号中的年份"""
    number = standard_number.strip()
    without_year = re.sub(r"[-:–—]\s*\d{2,4}\s*$", "", number).strip()
    num_part = re.sub(r"^[A-Z]{1,8}\s*(/\s*[TZ]{0,3})?\s*", "", without_year)
    if len(num_part.replace(".", "").replace(" ", "")) < 4:
        return number
    return without_year


def _extract_date(text: str) -> str | None:
    """从文本中提取 YYYY-MM-DD 格式的日期"""
    if not text:
        return None
    text = text.strip()
    for pat in [
        r"(\d{4})[—\-–−](\d{2})[—\-–−](\d{2})",
        r"(\d{4})[年]\s*(\d{1,2})[月]\s*(\d{1,2})[日]?",
        r"(\d{4})\.(\d{1,2})\.(\d{1,2})",
        r"(\d{4})/(\d{1,2})/(\d{1,2})",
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


def _parse_search_results(html: str, query_number: str) -> dict | None:
    """
    解析 samr.gov.cn 搜索结果页面 HTML

    返回统一格式的 dict，或 None
    """
    soup = BeautifulSoup(html, "lxml")
    result_panels = soup.find_all("div", class_="panel-default")
    if not result_panels:
        result_panels = soup.find_all("div", class_="post")

    if not result_panels:
        return None

    # 遍历所有搜索结果，找最佳匹配
    candidates = []
    query_norm = _normalize_std_number(_strip_year(query_number))
    query_norm_full = _normalize_std_number(query_number)
    # 提取查询编号中的年份用于匹配
    query_year = ""
    year_match = re.search(r"[-:–—](\d{2,4})$", query_number.strip())
    if year_match:
        query_year = year_match.group(1)

    for panel in result_panels:
        result = _parse_single_result(panel, query_number)
        if result:
            # 精确匹配：标准编号完全一致（忽略空格和大小写）
            result_norm = _normalize_std_number(result["number"])
            if result_norm == query_norm_full:
                return result
            # 去除年份后匹配
            result_norm_stripped = _normalize_std_number(_strip_year(result["number"]))
            if result_norm_stripped == query_norm:
                candidates.append(result)

    # 没有精确匹配，在候选中优先选择年份匹配的
    if candidates:
        if query_year:
            for c in candidates:
                c_year_match = re.search(r"[-:–—](\d{2,4})$", c["number"].strip())
                if c_year_match and c_year_match.group(1) == query_year:
                    return c
        return candidates[0]

    # 没有任何匹配，返回第一个结果（可能是相关标准）
    for panel in result_panels:
        result = _parse_single_result(panel, query_number)
        if result:
            return result

    return None


def _extract_name_from_text(clean_text: str, standard_number: str) -> str:
    """从搜索结果的链接文本中提取标准名称（不含编号）"""
    # 方法1: 在规范化空格后的文本中查找编号位置
    text_norm = re.sub(r"\s+", " ", clean_text).strip()
    num_norm = re.sub(r"\s+", " ", standard_number).strip()
    idx = text_norm.find(num_norm)
    if idx >= 0:
        name = text_norm[idx + len(num_norm):].strip()
        # 去掉开头的非中文/非字母字符
        name = re.sub(r"^[^\w一-鿿]+", "", name)
        return name[:80] if name else ""

    # 方法2: 在没有空格的文本中查找
    text_compact = re.sub(r"\s+", "", clean_text)
    num_compact = re.sub(r"\s+", "", standard_number)
    idx = text_compact.find(num_compact)
    if idx >= 0:
        name = clean_text[idx + len(num_compact):].strip()
        name = re.sub(r"^[^\w一-鿿]+", "", name)
        return name[:80] if name else ""

    return ""


def _extract_standard_number(en_code) -> str:
    """
    从 en-code 标签中提取完整的标准编号

    sacinfo 标签有两种格式：
    1. 新版: <sacinfo>GB/T 1.1-2020</sacinfo>  （一个标签包含完整编号）
    2. 旧版: <sacinfo>GB</sacinfo>/<sacinfo>T</sacinfo> <sacinfo>1.1-2009</sacinfo>  （拆分）
    直接获取 en_code 的完整文本即可得到正确的标准编号
    """
    # 获取 en_code 内部完整文本（保留空格和斜杠）
    # 注意：不能用 strip=True，因为旧版 sacinfo 格式中单个空格会被误删
    full_text = en_code.get_text()
    # 规范化：去除多余空格，标准化分隔符
    full_text = re.sub(r"\s+", " ", full_text).strip()
    return full_text


def _parse_single_result(panel, query_number: str) -> dict | None:
    """解析单个搜索结果的 HTML 块"""
    try:
        # 提取标准编号和名称
        en_code = panel.find("span", class_="en-code")
        if not en_code:
            return None

        standard_number = _extract_standard_number(en_code)
        if not standard_number:
            return None

        # 提取链接中的 pid 属性
        link = panel.find("a", attrs={"pid": True})
        pid = link.get("pid", "") if link else ""

        # 提取标准名称（链接文本去掉标准编号部分）
        standard_name = ""
        if link:
            full_text = link.get_text(strip=True)
            # 从链接文本中提取名称（编号之后的部分）
            num_norm = re.sub(r"\s+", "", standard_number)
            text_norm = re.sub(r"\s+", "", full_text)
            idx = text_norm.find(num_norm)
            if idx >= 0:
                # 在原始文本中定位
                name_start = 0
                # 逐字符匹配找到名称起始位置
                clean_text = re.sub(r"\s+", " ", full_text).strip()
                # 尝试多种匹配方式
                name = _extract_name_from_text(clean_text, standard_number)
                if name:
                    standard_name = name
            if not standard_name:
                standard_name = full_text

        # 提取状态
        status_label = panel.find("span", class_="s-status")
        status_text = status_label.get_text(strip=True) if status_label else "未知"
        status = _STATUS_MAP.get(status_text, status_text)

        # 提取日期
        publish_date = ""
        implement_date = ""
        panel_text = panel.get_text()

        # 匹配 "发布于 YYYY-MM-DD"
        pub_match = re.search(r"发布于?\s*(\d{4}-\d{2}-\d{2})", panel_text)
        if pub_match:
            publish_date = pub_match.group(1)

        # 匹配 "实施于 YYYY-MM-DD"
        impl_match = re.search(r"实施于?\s*(\d{4}-\d{2}-\d{2})", panel_text)
        if impl_match:
            implement_date = impl_match.group(1)

        result = _make_empty_result(
            number=standard_number,
            name=standard_name,
            status=status,
            publish_date=publish_date,
            implement_date=implement_date,
            note=f"pid={pid}" if pid else "",
        )

        # 如果是废止/被代替状态，需要从详情页获取替代标准信息
        if status in ("已废止", "已被替代") and pid:
            _fetch_detail_for_replacement(pid, result)

        return result

    except Exception as e:
        logger.warning(f"解析搜索结果失败: {query_number} - {e}")
        return None


def _fetch_detail_for_replacement(pid: str, result: dict):
    """
    从详情页获取替代标准信息
    """
    for attempt in range(2):
        try:
            if attempt > 0:
                time.sleep(1.0)

            headers = {
                "Referer": f"https://std.samr.gov.cn/search/stdPage?q={quote(result['number'])}",
            }
            url = f"{DETAIL_URL}?id={pid}"
            resp = SESSION.get(url, timeout=TIMEOUT, headers=headers)

            if resp.status_code != 200:
                logger.warning(f"详情页获取失败({resp.status_code}): {pid}")
                return

            resp.encoding = "utf-8"
            soup = BeautifulSoup(resp.text, "lxml")
            page_text = soup.get_text()

            # ---- 策略1: 查找 "被以下标准替代" ----
            replaced_match = re.search(
                r"被以下标准[替代代替]+(.+?)(?:基础信息|标准号|$)",
                page_text, re.DOTALL
            )
            if replaced_match:
                context = replaced_match.group(1)
                _extract_replacement_from_context(context, result)
                if result["replace_std_number"]:
                    result["note"] = (result.get("note", "") + " [samr:已找到替代标准]").strip()
                    return

            # ---- 策略2: 查找 "代替了以下标准" (当前标准代替了旧标准，说明当前标准是最新的) ----
            # 这种情况下不需要设置替代标准
            if "代替了以下标准" in page_text:
                return

            # ---- 策略3: 查找 "全部代替标准" / "部分代替标准" 字段 ----
            all_replace = soup.find("dt", string=re.compile("全部代替标准|部分代替标准"))
            if all_replace:
                dd = all_replace.find_next("dd")
                if dd:
                    context = dd.get_text(strip=True)
                    _extract_replacement_from_context(context, result)
                    if result["replace_std_number"]:
                        result["note"] = (result.get("note", "") + " [samr:已找到替代标准]").strip()
                        return

            # ---- 策略4: 全文搜索替代标准编号格式 ----
            for keyword in ["替代", "代替", "被代替"]:
                idx = page_text.find(keyword)
                if idx >= 0:
                    context = page_text[idx:idx + 300]
                    _extract_replacement_from_context(context, result)
                    if result["replace_std_number"]:
                        result["note"] = (result.get("note", "") + " [samr:已找到替代标准]").strip()
                        return

            return

        except Exception as e:
            if attempt < 1:
                logger.warning(f"详情页获取重试 {attempt+1}/2: {pid} - {e}")
                continue
            logger.warning(f"详情页获取失败: {pid} - {e}")


def _extract_replacement_from_context(context: str, result: dict):
    """从上下文文本中提取替代标准信息"""
    if not context:
        return

    # 清理文本
    context = re.sub(r"\s+", " ", context).strip()

    # 1. 提取替代标准编号
    # 匹配格式: GB/T 1.1-2020, GB 50011-2010 等
    std_patterns = [
        # GB/T 1.1-2020 或 GB/T 1.1—2020
        r"([A-Z]{1,8}\s*/\s*[TZ]{0,3}\s*[\d.]+[—\-–−]\d{2,4})",
        # 编号在前缀后：GB/T 后面跟数字-年份
        r"([A-Z]{1,8}\s*/\s*[TZ]{0,3}\s*[\d.]+)",
    ]

    for pattern in std_patterns:
        m = re.search(pattern, context)
        if m:
            raw = m.group(1).strip()
            # 规范化空格
            raw = re.sub(r"\s*/\s*", "/", raw)
            # 确保有年份部分
            if not re.search(r"[—\-–−]\d{2,4}$", raw):
                # 尝试在上下文中找到年份
                year_match = re.search(
                    re.escape(raw) + r"\s*[—\-–−]\s*(\d{2,4})", context
                )
                if year_match:
                    raw += "-" + year_match.group(1)
            result["replace_std_number"] = raw
            break

    # 2. 提取替代标准名称（编号后面的中文文本）
    if result["replace_std_number"]:
        idx = context.find(result["replace_std_number"])
        if idx >= 0:
            after = context[idx + len(result["replace_std_number"]):].strip()
            # 去掉 "(全部代替)" 之类的前缀
            after = re.sub(r"^[（(][^)）]*[)）]\s*", "", after)
            name_match = re.match(r"([一-鿿\w《》\s]{4,80})", after)
            if name_match:
                name = name_match.group(1).strip()
                # 过滤掉明显不是名称的内容
                if not any(kw in name for kw in ["替代", "代替", "废止", "("]):
                    result["replace_std_name"] = name

    # 3. 提取日期
    dates = re.findall(r"(\d{4}-\d{2}-\d{2})", context)
    if len(dates) >= 2:
        result["replace_std_publish_date"] = dates[0]
        result["replace_std_date"] = dates[1]
    elif len(dates) == 1:
        result["replace_std_date"] = dates[0]


def query_standard(standard_number: str) -> dict:
    """
    在 samr.gov.cn 查询单个标准的状态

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

    if not standard_number:
        return _make_empty_result(standard_number or "", status="无效编号", note="标准编号为空")

    # 搜索时优先用去除年份的关键词，获取更广泛的匹配
    search_keyword = _strip_year(standard_number)
    if len(search_keyword) < 4:
        search_keyword = standard_number

    url = f"{SEARCH_URL}?q={quote(search_keyword)}"

    for attempt in range(3):
        try:
            if attempt > 0:
                wait = REQUEST_DELAY * (attempt + 1)
                logger.info(f"[samr] 重试 {attempt+1}/3: {standard_number} (等待{wait:.0f}s)")
                time.sleep(wait)

            logger.info(f"[samr] 查询: {standard_number} -> {url}")
            resp = SESSION.get(url, timeout=TIMEOUT)

            if resp.status_code in (429, 503, 502):
                logger.warning(f"[samr] 可能被限流({resp.status_code}): {standard_number}")
                continue

            resp.raise_for_status()
            resp.encoding = "utf-8"

            result = _parse_search_results(resp.text, standard_number)

            if result:
                result["note"] = result.get("note", "") + " [samr源]"
                return result

            # 检查是否是"未找到"
            if "未找到" in resp.text or "无结果" in resp.text:
                return _make_empty_result(
                    standard_number, status="未收录",
                    note="samr.gov.cn 未收录此标准 [samr源]"
                )

            return _make_empty_result(
                standard_number, status="未找到",
                note="samr.gov.cn 未找到该标准信息 [samr源]"
            )

        except requests.Timeout:
            if attempt < 2:
                logger.warning(f"[samr] 查询超时, 将重试: {standard_number}")
                continue
            return _make_empty_result(
                standard_number, status="查询超时",
                note="请求超时，请稍后重试 [samr源]"
            )

        except requests.ConnectionError:
            if attempt < 2:
                logger.warning(f"[samr] 连接失败, 将重试: {standard_number}")
                continue
            return _make_empty_result(
                standard_number, status="网络错误",
                note="无法连接到 samr.gov.cn [samr源]"
            )

        except Exception as e:
            if attempt < 2:
                logger.warning(f"[samr] 查询异常, 将重试: {standard_number} - {e}")
                continue
            logger.error(f"[samr] 查询异常(已重试): {standard_number} - {e}")
            return _make_empty_result(
                standard_number, status="查询出错",
                note=str(e)[:200] + " [samr源]"
            )

    return _make_empty_result(
        standard_number, status="查询出错", note="未知错误 [samr源]"
    )


def batch_query(standard_numbers: list[str], progress_callback=None) -> list[dict]:
    """
    批量查询标准状态

    Args:
        standard_numbers: 标准编号列表
        progress_callback: 进度回调函数 callback(current, total, result)

    Returns:
        查询结果列表（保持输入顺序）
    """
    seen = set()
    unique_numbers = []
    for n in standard_numbers:
        cleaned = _clean_standard_number(n)
        if cleaned and cleaned not in seen:
            unique_numbers.append(cleaned)
            seen.add(cleaned)
        elif not cleaned:
            unique_numbers.append(n)

    total = len(unique_numbers)
    results = [None] * total
    completed = 0

    logger.info(f"[samr] 开始批量查询 {total} 条标准...")

    with ThreadPoolExecutor(max_workers=MAX_WORKERS) as executor:
        future_to_index = {}
        for i, num in enumerate(unique_numbers):
            if not _clean_standard_number(num):
                results[i] = _make_empty_result(num, status="无效编号", note="标准编号为空")
                completed += 1
                if progress_callback:
                    progress_callback(completed, total, results[i])
                continue

            future = executor.submit(_query_with_delay, num, i)
            future_to_index[future] = i

        for future in as_completed(future_to_index):
            idx, result = future.result()
            results[idx] = result
            completed += 1

            if progress_callback:
                progress_callback(completed, total, result)

            logger.info(f"[samr] 进度: {completed}/{total} - {result['number']}: {result['status']}")

    logger.info(f"[samr] 批量查询完成: {completed}/{total}")
    return results


def _query_with_delay(standard_number: str, index: int) -> tuple[int, dict]:
    """带延迟的单次查询，用于线程池"""
    time.sleep(REQUEST_DELAY * (index % max(1, MAX_WORKERS)))
    result = query_standard(standard_number)
    return index, result
