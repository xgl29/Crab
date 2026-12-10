@echo off
chcp 65001 >nul
title 工业标讯工作台 V3.2.0 (Windows x64)
cd /d "%~dp0"

where py >nul 2>nul
if %errorlevel%==0 (
    echo 正在启动工业标讯工作台 V3.2.0 ...
    py -3 tender_workbench.pyz serve --open
    if errorlevel 1 pause
    goto :end
)

where python >nul 2>nul
if %errorlevel%==0 (
    echo 正在启动工业标讯工作台 V3.2.0 ...
    python tender_workbench.pyz serve --open
    if errorlevel 1 pause
    goto :end
)

echo [提示] 未检测到 Python 3.10+ 环境。
echo 请先安装 Windows x64 版 Python 3.10+（勾选 Add Python to PATH），再双击本脚本启动。
pause
:end
