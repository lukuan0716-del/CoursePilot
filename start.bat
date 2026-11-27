@echo off
chcp 65001 >nul
cd /d "%~dp0"
title CoursePilot
set "PY="
if exist ".venv\Scripts\python.exe" set "PY=.venv\Scripts\python.exe"
if not defined PY set "PY=python"

rem 依赖缺失时直接报安装命令，不要 traceback
"%PY%" -c "import fastapi, uvicorn, requests, Crypto" >nul 2>&1
if errorlevel 1 goto nodeps

echo.
echo   CoursePilot 启动中 ...
echo   Python: %PY%
echo   访问地址: http://127.0.0.1:8787
echo   关闭此窗口即停止服务
echo.
start "" "http://127.0.0.1:8787"
"%PY%" -m app.main
echo.
echo   服务已退出
pause
exit /b 0

:nodeps
echo.
echo   [启动失败] 当前 Python 缺少依赖: %PY%
echo   需要的包: fastapi  uvicorn  requests  pycryptodome
echo   安装命令: "%PY%" -m pip install -r requirements.txt
echo.
pause
exit /b 1
