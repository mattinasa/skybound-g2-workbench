@echo off
setlocal EnableExtensions
chcp 65001 >nul
rem ChatSUMO-Agent launcher for Team SkyBound.
rem The API key is optional. Put local settings in local_env.bat (gitignored).
cd /d "%~dp0"

set "PYTHONUTF8=1"
set "OPENAI_BASE_URL=https://api.deepseek.com"
set "OPENAI_MODEL=deepseek-chat"
set "OPENAI_TIMEOUT=60"

if exist "local_env.bat" call "local_env.bat"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] 尚未创建虚拟环境。
    echo 请先双击 setup_team_env.bat。
    pause
    exit /b 1
)

if not defined SUMO_HOME (
    for /f "usebackq delims=" %%S in (`".venv\Scripts\python.exe" tools\find_sumo.py`) do set "SUMO_HOME=%%S"
)

if not defined SUMO_HOME (
    echo [ERROR] 没有找到 SUMO。
    echo 请安装 SUMO 1.28，并在 local_env.bat 中写明：
    echo     set "SUMO_HOME=D:\你的路径\sumo-win64-1.28.0"
    pause
    exit /b 1
)

if exist "%SUMO_HOME%\bin" set "PATH=%SUMO_HOME%\bin;%PATH%"

".venv\Scripts\python.exe" team_doctor.py --quick
if errorlevel 1 (
    echo.
    echo [ERROR] 环境检查未通过，请按上面的提示处理。
    pause
    exit /b 1
)

rem runs\ is gitignored: put the bundled demo run in place when there is none yet
set "PYTHONIOENCODING=gbk"
".venv\Scripts\python.exe" tools\bootstrap_demo.py
set "PYTHONIOENCODING=utf-8"

if defined OPENAI_API_KEY (
    echo [INFO] 已检测到模型 Key，可使用自然语言规划。
) else (
    echo [INFO] 未设置模型 Key。V1 仿真、显示和规则回退仍可运行。
)

rem Keep in sync with start_all.bat: without an explicit port Streamlit
rem silently drifts to 8502 when 8501 is taken, but every doc and the
rem launcher itself point at 8501. If 8501 is occupied, close the old
rem console window instead of chasing a drifting address.
".venv\Scripts\python.exe" -m streamlit run app_chat.py --server.port 8501 --server.address 127.0.0.1
pause
