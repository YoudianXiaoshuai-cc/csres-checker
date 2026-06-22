@echo off
chcp 65001 >nul
cd /d "%~dp0"

echo ==========================================
echo   标准过期查询工具 - 工标网(csres.com)
echo ==========================================
echo.

:: 检查 Python
where python >nul 2>nul
if %errorlevel% neq 0 (
    echo ❌ 未找到 Python，请先安装 Python 3.9+
    echo    下载地址: https://www.python.org/downloads/
    echo    安装时请勾选 "Add Python to PATH"
    pause
    exit /b 1
)

python --version
echo.

:: 安装依赖
echo 📦 安装依赖...
pip install -r requirements.txt -q

:: 创建上传目录
if not exist uploads mkdir uploads

:: 获取本机 IP
for /f "tokens=2 delims=:" %%a in ('ipconfig ^| findstr "IPv4"') do set IP=%%a
set IP=%IP:~1%

echo.
echo 🚀 启动服务...
echo.
echo   本机访问: http://localhost:8090
if defined IP echo   局域网访问: http://%IP%:8090
echo.
echo   按 Ctrl+C 停止服务
echo ==========================================
echo.

python app.py
pause
