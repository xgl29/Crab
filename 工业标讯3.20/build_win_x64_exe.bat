@echo off
chcp 65001 >nul
title 打包 Windows x64 独立 EXE
cd /d "%~dp0"

echo 正在使用 PyInstaller 打包 Windows x64 单文件独立程序...
py -3 -m pip install --upgrade pyinstaller pypdf openpyxl
if errorlevel 1 goto :failed
py -3 -m PyInstaller --noconfirm --onefile --name "工业标讯工作台_V3.1.1_Win_x64" ^
  --add-data "src\web;web" ^
  --add-data "src\data\platforms_catalog.json;data" ^
  --add-data "src\examples;examples" ^
  src\app.py
if errorlevel 1 goto :failed

echo.
echo 打包完成！输出文件位于 dist\工业标讯工作台_V3.1.1_Win_x64.exe
pause

exit /b 0
:failed
echo 打包失败，请检查 Python x64、依赖和控制台输出。
pause
exit /b 1
