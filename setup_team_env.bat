@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
set "PYTHONUTF8=1"

if exist "local_env.bat" call "local_env.bat"
if defined CHATSUMO_PIP_INDEX set "PIP_INDEX_URL=%CHATSUMO_PIP_INDEX%"

if not exist ".venv\Scripts\python.exe" (
    echo [1/3] 创建 Python 3.12 虚拟环境...
    py -3.12 -c "import sys" >nul 2>&1
    if not errorlevel 1 (
        py -3.12 -m venv .venv
    ) else if exist "D:\Anaconda\python.exe" (
        "D:\Anaconda\python.exe" -m venv .venv
    ) else (
        echo [ERROR] 没找到 Python 3.12。
        echo 请先安装 Python 3.12，并勾选 "Add python.exe to PATH"。
        pause
        exit /b 1
    )
)

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] 虚拟环境创建失败。
    pause
    exit /b 1
)

echo [2/3] 安装固定版本依赖...
".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -r requirements.txt
if errorlevel 1 goto :failed

echo [3/3] 运行环境检查...
".venv\Scripts\python.exe" team_doctor.py --quick
if errorlevel 1 goto :failed

echo.
echo 完成。现在可以双击 start_chatsumo.bat。
pause
exit /b 0

:failed
echo.
echo [ERROR] 安装或检查失败，请保留上面的错误信息并发给组内维护人。
pause
exit /b 1
