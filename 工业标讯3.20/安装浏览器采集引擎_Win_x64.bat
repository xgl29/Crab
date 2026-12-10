@echo off
chcp 65001 >nul
title 安装浏览器动态采集引擎 (Playwright + 本机 Edge/Chrome)
cd /d "%~dp0"

echo 正在安装 Playwright 浏览器驱动接口（程序将直接复用 Windows 自带 Edge / Chrome，可使用本机 Edge / Chrome 或已安装的 Chromium）...
where py >nul 2>nul
if %errorlevel%==0 (
    py -3 -m pip install --upgrade playwright pypdf openpyxl
    if errorlevel 1 goto :failed
    goto :done
)
where python >nul 2>nul
if %errorlevel%==0 (
    python -m pip install --upgrade playwright pypdf openpyxl
    if errorlevel 1 goto :failed
    goto :done
)
echo [错误] 未检测到 Python 3.10+，请先安装 Python。
pause
exit /b 1

:done
echo.
echo 安装完成！请重启「启动工作台_Win_x64.bat」，请在「轮动采集与站点」点击「验证浏览器启动」，确认引擎可用。
pause

exit /b 0
:failed
echo 安装失败，请检查终端输出或 Python 环境。
pause
exit /b 1
