"""
spc.org.cn (中国标准在线服务网) 标准查询模块
官方标准平台，作为 csres.com 被限流时的备用数据源

搜索结果为文本列表格式，每个标准一行：
  GB / T 1.1 -2020 标准化工作导则... 现行 发布日期 : 2020-03-31 实施日期 : 2020-10-01
"""

import re
import time
import logging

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

SEARCH_URL = "https://www.spc.org.cn/basicsearch"
TIMEOUT = 15

STATUS_MAP = {
    "现行": "现行有效",
    "即将实施": "即将实施",
    "被代替": "已被替代",
    "废止": "已废止",
    "废止转行标": "已废止",
    "已作废": "已废止",
}


def _strip_year(num: str) -> str:
    without = re.sub(r"[-:–—]\s*\d{2,4}\s*$", "", num.strip()).strip()
    num_part = re.sub(r"^[A-Z]{1,8}\s*(/\s*[TZ]{0,3})?\s*", "", without)
    if len(num_part.replace(".", "").replace(" ", "")) < 4:
        return num.strip()
    return without


def _make_result(number="", status="未知", **kwargs):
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
        "note": kwargs.get("note", ""),
    }


def _normalize_std_number(s: str) -> str:
    """去除标准编号中的所有空格，用于比较"""
    return re.sub(r"\s+", "", s.upper())


def _parse_result_block(block_text: str) -> dict | None:
    """
    解析 spc.org.cn 的搜索结果块

    格式: "GB / T 1.1 -2020 标准化工作导则... 现行 发布日期 : 2020-03-31 实施日期 : 2020-10-01"
    """
    text = re.sub(r"\s+", " ", block_text).strip()
    if not text or len(text) < 10:
        return None

    # 提取标准编号（去除空格后的格式）
    std_match = re.match(
        r"([A-Z]{1,8})\s*/\s*([TZ]{0,3})\s*([\d][\d\s.]*?)\s*[-–—]\s*(\d{2,4})",
        text,
    )
    if not std_match:
        return None

    prefix = std_match.group(1)
    suffix = std_match.group(2)
    num = re.sub(r"\s+", "", std_match.group(3))
    year = std_match.group(4)

    if suffix:
        full_number = f"{prefix}/{suffix} {num}-{year}"
    else:
        full_number = f"{prefix} {num}-{year}"

    # 提取名称（编号之后，状态关键词之前）
    after_num = text[std_match.end():]
    status_kw = None
    status_pos = len(after_num)
    for kw in STATUS_MAP:
        p = after_num.find(kw)
        if p >= 0 and p < status_pos:
            status_pos = p
            status_kw = kw

    name = after_num[:status_pos].strip() if status_kw else after_num[:80].strip()
    if name and len(name) > 2:
        result_name = name[:80]
    else:
        result_name = ""

    result_status = STATUS_MAP.get(status_kw, "未知") if status_kw else "未知"

    # 提取日期
    dates = re.findall(r"(\d{4}-\d{2}-\d{2})", text)
    publish_date = dates[0] if len(dates) >= 1 else ""
    implement_date = dates[1] if len(dates) >= 2 else (dates[0] if len(dates) == 1 else "")

    return _make_result(
        number=full_number,
        name=result_name,
        status=result_status,
        publish_date=publish_date,
        implement_date=implement_date,
    )


def query_standard(standard_number: str) -> dict:
    """在 spc.org.cn 查询标准状态"""
    if not standard_number or not standard_number.strip():
        return _make_result(standard_number or "", status="无效编号")

    search_keyword = _strip_year(standard_number)
    if len(search_keyword) < 3:
        search_keyword = standard_number

    result = _make_result(
        number=standard_number,
        name="",
        status="未找到",
        publish_date="",
        implement_date="",
    )

    try:
        resp = SESSION.post(
            SEARCH_URL,
            data={"text": search_keyword, "search": "a100"},
            timeout=TIMEOUT,
        )
        resp.raise_for_status()
        resp.encoding = "utf-8"
        html = resp.text
        soup = BeautifulSoup(html, "lxml")

        # 提取所有 search-list 块
        all_blocks = soup.find_all("div", class_="search-list")
        all_versions = []

        for block in all_blocks:
            block_text = block.get_text(" ", strip=True)
            parsed = _parse_result_block(block_text)
            if parsed:
                all_versions.append(parsed)

        if not all_versions:
            result["status"] = "未收录"
            result["note"] = "spc.org.cn 未收录此标准"
            return result

        # 查找与用户输入精确匹配的版本
        target_norm = _normalize_std_number(standard_number)
        exact_match = None
        for v in all_versions:
            if _normalize_std_number(v["number"]) == target_norm:
                exact_match = v
                break

        if exact_match:
            result = exact_match
        else:
            # 取第一个结果作为最佳匹配
            result = all_versions[0]

        # 如果当前版本是"被代替"，查找替代它的最新版本
        if result["status"] in ("已被替代", "已废止"):
            # 在同系列标准中找到最新的"现行"版本作为替代标准
            base_number = _normalize_std_number(_strip_year(standard_number))
            current_versions = [
                v for v in all_versions
                if v["status"] == "现行有效" and base_number in _normalize_std_number(v["number"])
            ]
            if current_versions:
                repl = current_versions[0]  # 取最新的现行版本
                result["replace_std_number"] = repl["number"]
                result["replace_std_name"] = repl["name"]
                result["replace_std_publish_date"] = repl["publish_date"]
                result["replace_std_date"] = repl["implement_date"]
                result["note"] = f"spc.org.cn: 已找到 {len(all_versions)} 个版本，替代标准为 {repl['number']}"

        result["note"] = result.get("note", "") + f" [spc源]"
        logger.info(f"[spc] {standard_number}: {result['status']} (共{len(all_versions)}个版本)")

    except Exception as e:
        logger.warning(f"[spc] 查询失败: {standard_number} - {e}")
        result["status"] = "查询出错"
        result["note"] = f"spc.org.cn: {str(e)[:100]}"

    return result


def batch_query(standard_numbers: list[str], progress_callback=None) -> list[dict]:
    results = []
    total = len(standard_numbers)
    for i, num in enumerate(standard_numbers):
        result = query_standard(num)
        results.append(result)
        if progress_callback:
            progress_callback(i + 1, total, result)
        time.sleep(1.0)
    return results
