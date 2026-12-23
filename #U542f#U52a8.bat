@echo off
chcp 65001 >nul
title ebook-studio
cd /d "%~dp0"

echo ============================================================
echo   ebook-studio 正在启动，请不要关闭这个窗口
echo ============================================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo [错误] 没找到 Python。
    echo        请先安装 Python 3.10 或更高版本：https://www.python.org/downloads/
    echo        安装时务必勾选 "Add Python to PATH"。
    echo.
    pause
    exit /b 1
)

python -X utf8 start.py %*
if errorlevel 1 (
    echo.
    echo [启动失败] 上面有具体原因。
    pause
)
