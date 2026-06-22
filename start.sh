#!/bin/bash
# 标准过期查询工具 - 启动脚本 (macOS/Linux)

cd "$(dirname "$0")"

echo "=========================================="
echo "  标准过期查询工具 - 工标网(csres.com)"
echo "=========================================="
echo ""

# 检查 Python
if ! command -v python3 &> /dev/null; then
    echo "❌ 未找到 python3，请先安装 Python 3.9+"
    echo "   下载地址: https://www.python.org/downloads/"
    exit 1
fi

echo "✅ Python: $(python3 --version)"

# 安装依赖
echo "📦 安装依赖..."
pip3 install -r requirements.txt -q 2>&1 | tail -1

# 创建上传目录
mkdir -p uploads

# 获取本机 IP
if command -v ifconfig &> /dev/null; then
    IP=$(ifconfig | grep "inet " | grep -v 127.0.0.1 | awk '{print $2}' | head -1)
elif command -v hostname &> /dev/null; then
    IP=$(hostname -I 2>/dev/null | awk '{print $1}')
fi

echo ""
echo "🚀 启动服务..."
echo ""
echo "  本机访问: http://localhost:8090"
if [ -n "$IP" ]; then
    echo "  局域网访问: http://$IP:8090"
fi
echo ""
echo "  按 Ctrl+C 停止服务"
echo "=========================================="
echo ""

python3 app.py
