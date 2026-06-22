"""
Flask 后端 - 标准过期查询 Web 应用
提供 Excel 上传、批量查询、结果下载功能
"""

import os
import json
import uuid
import logging
import threading
import tempfile
from datetime import datetime
from pathlib import Path

from flask import (
    Flask, render_template, request, jsonify,
    send_file, make_response, Response
)
import openpyxl
from openpyxl.styles import PatternFill, Font, Alignment, Border, Side
from openpyxl.utils import get_column_letter

from csres_query import batch_query, get_expired_standards, SESSION as CSRES_SESSION
import spc_query
import samr_query

# 配置日志
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s"
)
logger = logging.getLogger("app")

# Flask 应用
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024 * 1024  # 最大 16MB

# 上传和结果目录
BASE_DIR = Path(__file__).parent
UPLOAD_DIR = BASE_DIR / "uploads"
UPLOAD_DIR.mkdir(exist_ok=True)
COOKIE_FILE = BASE_DIR / "csres_cookies.txt"

# 会话结果缓存
session_results = {}

# 样式定义
HEADER_FILL = PatternFill(start_color="4472C4", end_color="4472C4", fill_type="solid")
HEADER_FONT = Font(name="微软雅黑", size=11, bold=True, color="FFFFFF")
EXPIRED_FILL = PatternFill(start_color="FFC7CE", end_color="FFC7CE", fill_type="solid")  # 浅红色
EXPIRED_FONT = Font(name="微软雅黑", size=10, color="9C0006", bold=True)
ACTIVE_FILL = PatternFill(start_color="C6EFCE", end_color="C6EFCE", fill_type="solid")  # 浅绿色
ACTIVE_FONT = Font(name="微软雅黑", size=10, color="006100")
WARNING_FILL = PatternFill(start_color="FFEB9C", end_color="FFEB9C", fill_type="solid")  # 浅黄色
NORMAL_FONT = Font(name="微软雅黑", size=10)
THIN_BORDER = Border(
    left=Side(style="thin"),
    right=Side(style="thin"),
    top=Side(style="thin"),
    bottom=Side(style="thin"),
)

# 用于存储查询进度的内存字典
query_progress = {}


def find_standard_number_column(ws) -> int | None:
    """
    自动识别标准编号所在列
    搜索表头行中匹配关键词的列，返回列号（1-based）
    """
    keywords = ["标准编号", "标准号", "标准代号", "编号", "standard", "标准"]
    # 先搜索前5行作为可能的表头
    for row_idx in range(1, min(6, ws.max_row + 1)):
        for col_idx in range(1, ws.max_column + 1):
            cell_value = str(ws.cell(row=row_idx, column=col_idx).value or "")
            for kw in keywords:
                if kw.lower() in cell_value.lower():
                    logger.info(f"识别到标准编号列: 行{row_idx}, 列{col_idx} ({cell_value})")
                    return col_idx

    # 没找到表头关键词，尝试在第一列查找标准编号格式
    # 找第一个包含类似 "GB", "ISO", "ASTM" 等前缀的列
    for col_idx in range(1, ws.max_column + 1):
        for row_idx in range(1, min(20, ws.max_row + 1)):
            cell_value = str(ws.cell(row=row_idx, column=col_idx).value or "").strip().upper()
            if any(cell_value.startswith(p) for p in ["GB", "ISO", "ASTM", "IEC", "EN", "DIN", "JIS", "BS", "NF"]):
                logger.info(f"通过格式匹配识别标准编号列: 列{col_idx}")
                return col_idx

    logger.warning("未能自动识别标准编号列")
    return None


def find_header_row(ws) -> int:
    """查找表头行（返回行号，1-based）"""
    for row_idx in range(1, min(6, ws.max_row + 1)):
        row_text = " ".join(str(ws.cell(row=row_idx, column=c).value or "") for c in range(1, ws.max_column + 1))
        if any(kw in row_text for kw in ["标准编号", "标准号", "标准名称", "编号", "序号", "备注"]):
            return row_idx
    return 1  # 默认第1行是表头


def process_excel(filepath: str, task_id: str) -> str:
    """
    处理上传的 Excel 文件
    1. 读取标准编号
    2. 批量查询
    3. 写回结果
    返回结果文件路径
    """
    wb = openpyxl.load_workbook(filepath)
    ws = wb.active

    # 识别标准编号列
    num_col = find_standard_number_column(ws)
    if num_col is None:
        raise ValueError("无法识别标准编号列，请确保 Excel 中包含'标准编号'或'标准号'列")

    # 识别表头行
    header_row = find_header_row(ws)

    # 提取标准编号（从表头下一行开始）
    standard_numbers = []
    row_map = {}  # 行号 -> 编号在列表中的索引
    for row_idx in range(header_row + 1, ws.max_row + 1):
        cell_value = str(ws.cell(row=row_idx, column=num_col).value or "").strip()
        if cell_value and cell_value.lower() not in ("none", "null", "nan"):
            standard_numbers.append(cell_value)
            row_map[len(standard_numbers) - 1] = row_idx

    if not standard_numbers:
        raise ValueError("未找到任何标准编号，请检查文件内容")

    logger.info(f"提取到 {len(standard_numbers)} 条标准编号，开始查询...")

    # 更新进度
    query_progress[task_id] = {
        "total": len(standard_numbers),
        "completed": 0,
        "status": "processing",
        "current": "",
        "results": [],
    }

    def progress_callback(completed, total, last_result):
        current_data = query_progress.get(task_id, {"results": []})
        current_data["total"] = total
        current_data["completed"] = completed
        current_data["status"] = "processing"
        current_data["current"] = last_result["number"]
        # 追加最新结果到列表中
        if "results" not in current_data:
            current_data["results"] = []
        current_data["results"].append(last_result)
        query_progress[task_id] = current_data

    # 批量查询（主数据源：csres.com）
    results = batch_query(standard_numbers, progress_callback=progress_callback)

    # 对 csres.com 失败的条目，先用 spc.org.cn 重试
    for i, r in enumerate(results):
        if r.get("status") in ("被限流", "网络错误", "查询超时", "查询出错"):
            logger.info(f"csres.com 失败({r['status']}), 改用 spc.org.cn: {r['number']}")
            spc_result = spc_query.query_standard(r["number"])
            if spc_result.get("status") not in ("未收录", "未找到", "查询出错", "未知", "无效编号"):
                spc_result["note"] = f"[备用源spc] {spc_result.get('note', '')}"
                results[i] = spc_result
                if progress_callback:
                    progress_callback(i + 1, len(results), spc_result)

    # 对 spc.org.cn 仍然失败的条目，用 samr.gov.cn (官方平台) 重试
    for i, r in enumerate(results):
        if r.get("status") in ("被限流", "网络错误", "查询超时", "查询出错", "未收录", "未找到", "查询失败"):
            logger.info(f"spc.org.cn 仍失败({r['status']}), 改用 samr.gov.cn: {r['number']}")
            samr_result = samr_query.query_standard(r["number"])
            if samr_result.get("status") not in ("未收录", "未找到", "查询出错", "未知", "无效编号"):
                samr_result["note"] = f"[备用源samr] {samr_result.get('note', '')}"
                results[i] = samr_result
                if progress_callback:
                    progress_callback(i + 1, len(results), samr_result)

    # 定义查询结果字段及其在 Excel 中的候选列名
    result_fields = [
        ("发布日期",          ["发布日期", "发布"]),
        ("实施日期",          ["实施日期", "实施"]),
        ("标准状态",          ["标准状态", "状态"]),
        ("替代标准编号",      ["替代标准编号", "替代标准号", "替代标准"]),
        ("替代标准名称",      ["替代标准名称"]),
        ("替代标准发布日期",  ["替代标准发布日期"]),
        ("替代标准实施日期",  ["替代标准实施日期"]),
        ("查询备注",          ["查询备注", "备注"]),
    ]

    # 在表头行中查找已有列，匹配则复用，否则追加到最右边
    existing_cols = {}
    for col_idx in range(1, ws.max_column + 1):
        cell_val = str(ws.cell(row=header_row, column=col_idx).value or "").strip()
        for field_name, keywords in result_fields:
            if field_name not in existing_cols:
                for kw in keywords:
                    if kw in cell_val:
                        existing_cols[field_name] = col_idx
                        break

    # 确定各字段写入列
    next_col = ws.max_column + 1
    col_map = {}  # field_name -> column_index
    headers_to_write = []
    for field_name, keywords in result_fields:
        if field_name in existing_cols:
            col_map[field_name] = existing_cols[field_name]
        else:
            col_map[field_name] = next_col
            headers_to_write.append((next_col, field_name))
            next_col += 1

    # 写新增列的表头
    for col, header in headers_to_write:
        cell = ws.cell(row=header_row, column=col, value=header)
        cell.fill = HEADER_FILL
        cell.font = HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center")
        cell.border = THIN_BORDER

    # 计算实际使用的列范围
    max_col = max(col_map.values())

    # 写入查询结果
    expired_count = 0
    active_count = 0
    unknown_count = 0

    expired_statuses = {"已废止", "已被替代", "已过期", "有更新版本", "部分废止", "即将过期"}
    active_statuses = {"现行有效", "即将实施"}
    unknown_statuses = {"查询失败", "未收录", "查询超时", "网络错误", "查询出错", "未找到", "未知"}

    for i, result in enumerate(results):
        if i not in row_map:
            continue
        row = row_map[i]

        status = result.get("status", "未知")

        # 统计
        if status in expired_statuses:
            expired_count += 1
        elif status in active_statuses:
            active_count += 1
        else:
            unknown_count += 1

        # 写入数据到对应列
        field_values = {
            "发布日期":         result.get("publish_date", ""),
            "实施日期":         result.get("implement_date", ""),
            "标准状态":         status,
            "替代标准编号":     result.get("replace_std_number", ""),
            "替代标准名称":     result.get("replace_std_name", ""),
            "替代标准发布日期": result.get("replace_std_publish_date", ""),
            "替代标准实施日期": result.get("replace_std_date", ""),
            "查询备注":         result.get("note", ""),
        }

        for field_name, col in col_map.items():
            val = field_values.get(field_name, "")
            cell = ws.cell(row=row, column=col, value=val)
            cell.font = NORMAL_FONT
            cell.alignment = Alignment(vertical="center", wrap_text=True)
            cell.border = THIN_BORDER

        status_col = col_map.get("标准状态", 0)

        # 根据状态设置行颜色
        if status in expired_statuses:
            for col_idx in range(1, max_col + 1):
                cell = ws.cell(row=row, column=col_idx)
                cell.fill = EXPIRED_FILL
                if col_idx == status_col:
                    cell.font = EXPIRED_FONT
        elif status in active_statuses:
            state_cell = ws.cell(row=row, column=status_col)
            state_cell.fill = ACTIVE_FILL
            state_cell.font = ACTIVE_FONT
        elif status in unknown_statuses:
            state_cell = ws.cell(row=row, column=status_col)
            state_cell.fill = WARNING_FILL

    # 调整新增列的列宽
    for _, header in headers_to_write:
        ws.column_dimensions[get_column_letter(col_map[header])].width = 18

    # 在第一行前插入汇总信息
    ws.insert_rows(1, 2)
    ws.merge_cells(start_row=1, start_column=1, end_row=1, end_column=max_col)
    summary_cell = ws.cell(
        row=1, column=1,
        value=f"查询汇总 | 总计: {len(results)} 条 | 现行有效: {active_count} | 已过期/废止: {expired_count} | 其他: {unknown_count} | 查询时间: {datetime.now().strftime('%Y-%m-%d %H:%M')}"
    )
    summary_cell.font = Font(name="微软雅黑", size=12, bold=True)
    summary_cell.alignment = Alignment(horizontal="left", vertical="center")

    # 保存结果
    result_filename = f"result_{task_id}.xlsx"
    result_path = UPLOAD_DIR / result_filename
    wb.save(result_path)

    # 更新进度为完成
    query_progress[task_id] = {
        "total": len(standard_numbers),
        "completed": len(standard_numbers),
        "status": "completed",
        "current": "",
        "results": results,
        "result_file": result_filename,
        "summary": {
            "total": len(results),
            "active": active_count,
            "expired": expired_count,
            "unknown": unknown_count,
        },
    }

    logger.info(f"处理完成: {result_filename} (有效:{active_count}, 过期:{expired_count}, 其他:{unknown_count})")
    return result_filename


@app.route("/")
def index():
    """首页 - 上传页面"""
    return render_template("index.html")


def _process_in_background(filepath: str, task_id: str):
    """在后台线程中处理 Excel 文件"""
    try:
        result_filename = process_excel(filepath, task_id)
        logger.info(f"后台处理完成: {task_id} -> {result_filename}")
    except Exception as e:
        logger.error(f"后台处理失败: {task_id} - {e}")
        query_progress[task_id] = {
            "total": 0, "completed": 0, "status": "error",
            "current": "", "results": [], "error": str(e),
            "result_file": "",
            "summary": {},
        }


@app.route("/upload", methods=["POST"])
def upload():
    """上传 Excel 文件并启动后台处理"""
    if "file" not in request.files:
        return jsonify({"error": "请选择文件"}), 400

    file = request.files["file"]
    if file.filename == "":
        return jsonify({"error": "请选择文件"}), 400

    if not file.filename.lower().endswith((".xlsx", ".xls")):
        return jsonify({"error": "仅支持 .xlsx 或 .xls 格式的 Excel 文件"}), 400

    # 生成任务 ID
    task_id = uuid.uuid4().hex[:12]

    # 保存上传文件
    upload_filename = f"upload_{task_id}.xlsx"
    upload_path = UPLOAD_DIR / upload_filename
    file.save(upload_path)

    logger.info(f"收到上传文件: {file.filename} -> {upload_filename}")

    # 初始化进度（先快速检查 Excel 是否能打开）
    try:
        wb = openpyxl.load_workbook(str(upload_path))
        ws = wb.active
        num_col = find_standard_number_column(ws)
        if num_col is None:
            raise ValueError("无法识别标准编号列，请确保 Excel 中包含'标准编号'或'标准号'列")
        header_row = find_header_row(ws)
        standard_numbers = []
        for row_idx in range(header_row + 1, ws.max_row + 1):
            cell_value = str(ws.cell(row=row_idx, column=num_col).value or "").strip()
            if cell_value and cell_value.lower() not in ("none", "null", "nan"):
                standard_numbers.append(cell_value)
        if not standard_numbers:
            raise ValueError("未找到任何标准编号，请检查文件内容")
        wb.close()
    except Exception as e:
        return jsonify({"error": str(e)}), 400

    # 初始化进度状态
    query_progress[task_id] = {
        "total": len(standard_numbers),
        "completed": 0,
        "status": "processing",
        "current": "",
        "results": [],
    }

    # 启动后台线程处理
    thread = threading.Thread(
        target=_process_in_background,
        args=(str(upload_path), task_id),
        daemon=True,
    )
    thread.start()

    logger.info(f"后台任务已启动: {task_id} ({len(standard_numbers)} 条标准)")

    # 立即返回，前端通过 SSE 获取进度
    return jsonify({
        "task_id": task_id,
        "status": "processing",
        "total": len(standard_numbers),
    })


@app.route("/progress/<task_id>")
def progress(task_id):
    """查询处理进度（SSE 方式）"""
    def generate():
        import time as time_mod
        last_completed = -1
        while True:
            info = query_progress.get(task_id, {"status": "unknown"})
            completed = info.get("completed", 0)
            total = info.get("total", 0)
            status = info.get("status", "unknown")

            if completed != last_completed or status in ("completed", "error"):
                yield f"data: {json.dumps(info, ensure_ascii=False, default=str)}\n\n"
                last_completed = completed

            if status in ("completed", "error"):
                break

            time_mod.sleep(0.5)  # 降低轮询频率，减少CPU占用

        # 发送最终事件后稍等让客户端处理
        time_mod.sleep(0.1)

    return Response(generate(), mimetype="text/event-stream")


@app.route("/download/<filename>")
def download(filename):
    """下载处理后的 Excel 文件"""
    filepath = UPLOAD_DIR / filename
    if not filepath.exists():
        return jsonify({"error": "文件不存在或已过期"}), 404

    return send_file(
        filepath,
        as_attachment=True,
        download_name=f"标准查询结果_{datetime.now().strftime('%Y%m%d_%H%M')}.xlsx",
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    )


@app.route("/preview/<task_id>")
def preview(task_id):
    """预览查询结果"""
    info = query_progress.get(task_id, {})
    if info.get("status") != "completed":
        return jsonify({"error": "查询尚未完成"}), 400

    results = info.get("results", [])
    # 只返回过期/需要注意的条目
    expired = [
        {
            "number": r.get("number", ""),
            "name": r.get("name", ""),
            "status": r.get("status", ""),
            "replace_std_number": r.get("replace_std_number", ""),
            "replace_std_name": r.get("replace_std_name", ""),
            "replace_std_publish_date": r.get("replace_std_publish_date", ""),
            "replace_std_date": r.get("replace_std_date", ""),
            "note": r.get("note", ""),
        }
        for r in results
        if r.get("status") in {"已废止", "已被替代", "已过期", "有更新版本", "部分废止"}
    ]

    return jsonify({
        "summary": info.get("summary", {}),
        "expired": expired,
        "total_results": len(results),
    })


# ==================== Cookie 管理 API ====================

@app.route("/api/cookie/status")
def cookie_status():
    """检查 csres.com Cookie 是否已配置"""
    has_cookie = "Cookie" in CSRES_SESSION.headers and bool(CSRES_SESSION.headers["Cookie"].strip())
    return jsonify({
        "configured": has_cookie,
        "hint": "已配置" if has_cookie else "未配置 Cookie，查询可能受限。请免费注册 csres.com 后设置。",
    })


@app.route("/api/cookie", methods=["POST"])
def set_cookie():
    """设置 csres.com Cookie（运行时更新 + 持久化到文件）"""
    data = request.get_json(silent=True)
    if not data:
        return jsonify({"error": "请求体不能为空"}), 400

    cookie_str = (data.get("cookie") or "").strip()
    if not cookie_str:
        return jsonify({"error": "Cookie 不能为空"}), 400

    # 基本格式校验
    if "=" not in cookie_str:
        return jsonify({"error": "Cookie 格式无效，应包含至少一个键值对（如 JSESSIONID=xxx）"}), 400

    # 更新内存中的 Session
    CSRES_SESSION.headers["Cookie"] = cookie_str

    # 持久化到文件
    try:
        with open(COOKIE_FILE, "w") as f:
            f.write(cookie_str)
        logger.info("Cookie 已更新并保存到文件")
    except Exception as e:
        logger.warning(f"Cookie 已更新到内存，但保存文件失败: {e}")

    return jsonify({
        "success": True,
        "message": "Cookie 已更新，后续查询将使用新 Cookie",
    })


@app.route("/api/cookie", methods=["DELETE"])
def clear_cookie():
    """清除 csres.com Cookie"""
    CSRES_SESSION.headers.pop("Cookie", None)

    try:
        if COOKIE_FILE.exists():
            COOKIE_FILE.unlink()
            logger.info("Cookie 文件已删除")
    except Exception as e:
        logger.warning(f"删除 Cookie 文件失败: {e}")

    return jsonify({"success": True, "message": "Cookie 已清除"})


if __name__ == "__main__":
    logger.info("启动 csres-checker 服务...")
    app.run(host="0.0.0.0", port=8090, debug=True, threaded=True)
