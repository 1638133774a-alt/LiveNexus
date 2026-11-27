@echo off
setlocal EnableExtensions

title 智播中枢 Agent

rem 从脚本所在目录进入服务目录，快捷方式和相对路径启动都能找到 server.py
cd /d "%~dp0python"

set "PYEXE="

call :probe python
call :probe py
call :probe "C:\Python315\python.exe"
call :probe "C:\Program Files\Python312\python.exe"
call :probe "C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python313\python.exe"
call :probe "C:\Users\%USERNAME%\AppData\Local\Programs\Python\Python312\python.exe"

if defined PYEXE goto :launch

for /d %%d in ("%LOCALAPPDATA%\Programs\Python\Python3*") do (
  if not defined PYEXE if exist "%%d\python.exe" set "PYEXE=%%d\python.exe"
)

if not defined PYEXE (
  echo.
  echo   [X] 没有找到 Python 3.11 或更高版本
  echo       下载地址  https://www.python.org/downloads/
  echo       安装时勾选 "Add python.exe to PATH"，装完重新双击本文件
  echo.
  pause
  exit /b 1
)

:launch
rem 端口就绪后由服务自己打开浏览器；本次不想自动打开时，先执行 set "ZHIBO_OPEN=0" 再运行本文件
if not defined ZHIBO_OPEN set "ZHIBO_OPEN=1"
"%PYEXE%" server.py
set "CODE=%errorlevel%"
if not "%CODE%"=="0" (
  echo.
  echo   [X] 服务异常退出，错误码 %CODE%
  echo       端口被占用时会给出处置提示，按提示换端口或结束旧进程即可。
  echo.
)
pause
exit /b %CODE%

:probe
if defined PYEXE goto :eof
"%~1" -c "import sys;sys.exit(0 if sys.version_info>=(3,11) else 1)" >nul 2>nul
if not errorlevel 1 set "PYEXE=%~1"
goto :eof
