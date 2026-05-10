@echo off
chcp 65001 >nul
title 视频总结工具-后端

echo ========================================
echo   视频内容AI总结 - 后端服务
echo ========================================
echo.

:: 检查 Python
python --version >nul 2>&1
if %errorlevel% neq 0 (
    echo [错误] 未检测到 Python，请先安装 Python 3.10+
    pause
    exit /b 1
)

:: 检查依赖
python -c "import fastapi" >nul 2>&1
if %errorlevel% neq 0 (
    echo [提示] 正在安装依赖...
    cd /d "%~dp0backend"
    pip install -r requirements.txt -i https://mirrors.tencent.com/pypi/simple/
)

:: 检查 ffmpeg
ffmpeg -version >nul 2>&1
if %errorlevel% neq 0 (
    echo [警告] 未检测到 ffmpeg！请安装后将 ffmpeg.exe 加入系统 PATH
    echo   下载地址: https://ffmpeg.org/download.html
    pause
    exit /b 1
)

:: 启动服务
echo [启动] 服务地址: http://localhost:8000
echo [页面] 打开浏览器访问: http://localhost:8000
echo [文档] API 文档: http://localhost:8000/docs
echo.

cd /d "%~dp0backend"
python main.py

pause
