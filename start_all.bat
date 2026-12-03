@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
title SkyBound Workbench

rem ============================================================
rem One launcher for all four services:
rem   Workbench 8501  Streamlit workbench (main entry)
rem   Replay   8765  replay server (default runs\session_chat)
rem   Replay   8766  second replay server for the side-by-side comparison
rem                  (starts on runs\compare\static; the left map switches
rem                   its own 8765 source to runs\compare\actuated via URL)
rem   Map      5180  map frontend (vehicles and signals)
rem Only starts what is not already listening, so double-clicking
rem twice will not spawn duplicates.
rem Each service writes to runs\_svc_<port>.log for troubleshooting.
rem For a single service use start_chatsumo.bat / start_t3_replay.bat.
rem
rem NOTE: keep this file ASCII-only. cmd.exe mis-parses non-ASCII
rem lines in long batch files under chcp 65001 (a CJK character
rem that straddles a read buffer gets split and the rest of the
rem line is executed as a command). Chinese UI text belongs in
rem the docs, not here.
rem ============================================================

set "PYTHONUTF8=1"

rem Model endpoint defaults. local_env.bat (called below) overrides them.
rem These lines must stay in sync with start_chatsumo.bat: without them the
rem planner calls api.openai.com, a DeepSeek key is rejected, and the run
rem silently drops to rule-based planning.
set "OPENAI_BASE_URL=https://api.deepseek.com"
set "OPENAI_MODEL=deepseek-chat"
set "OPENAI_TIMEOUT=60"

set "PY=.venv\Scripts\python.exe"

echo.
echo ===== SkyBound Workbench =====
echo.

if exist "local_env.bat" call "local_env.bat"

rem ---------- 0. environment ----------
if not exist "%PY%" (
    echo [ERROR] No virtual environment found.
    echo         Run setup_team_env.bat first ^(once, about 2-3 minutes^).
    echo.
    pause
    exit /b 1
)
echo [check] Python: OK

if not defined SUMO_HOME (
    for /f "usebackq delims=" %%S in (`"%PY%" tools\find_sumo.py`) do set "SUMO_HOME=%%S"
)
if not defined SUMO_HOME (
    echo [ERROR] SUMO not found.
    echo         Install SUMO 1.28, or put this line in local_env.bat:
    echo             set "SUMO_HOME=D:\path\to\sumo-win64-1.28.0"
    echo.
    pause
    exit /b 1
)
if exist "%SUMO_HOME%\bin" set "PATH=%SUMO_HOME%\bin;%PATH%"
echo [check] SUMO: %SUMO_HOME%

rem npm lookup: PATH -> Program Files -> user install -> bundled node
where npm >nul 2>&1
if errorlevel 1 if exist "%ProgramFiles%\nodejs\npm.cmd" set "PATH=%ProgramFiles%\nodejs;%PATH%"
if errorlevel 1 if exist "%LOCALAPPDATA%\Programs\nodejs\npm.cmd" set "PATH=%LOCALAPPDATA%\Programs\nodejs;%PATH%"
if errorlevel 1 for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\node\versions\*") do if exist "%%~D\npm.cmd" set "PATH=%%~D;%PATH%"
where npm >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Node.js/npm not found. Install Node.js LTS, or add
    echo         a PATH line in local_env.bat pointing to your node folder.
    echo.
    pause
    exit /b 1
)
echo [check] Node.js: OK

if not exist "frontend\t3-map\node_modules" (
    echo [setup] Installing map frontend dependencies ^(once^) ...
    pushd "frontend\t3-map"
    call npm install
    if errorlevel 1 (
        popd
        echo [ERROR] npm install failed. Check the network and retry.
        pause
        exit /b 1
    )
    popd
)

rem ---------- 1. demo data ----------
rem runs\ is gitignored, so a fresh clone has nothing to show.
"%PY%" tools\bootstrap_demo.py
echo.

rem ---------- 2. start services ----------
set "STARTED=0"

call :port_busy 8501
if errorlevel 1 (
    echo [start] Workbench 8501 ...
    start "Workbench 8501" /D "%CD%" cmd /c "%PY% -m streamlit run app_chat.py --server.port 8501 --server.address 127.0.0.1 --server.headless true > runs\_svc_8501.log 2>&1"
    set "STARTED=1"
) else (
    echo [skip]  8501 already running
)

call :port_busy 8765
if errorlevel 1 (
    echo [start] Replay server 8765 ...
    start "Replay 8765" /D "%CD%" cmd /c "%PY% t3_replay_server.py --speed 2 > runs\_svc_8765.log 2>&1"
    set "STARTED=1"
) else (
    echo [skip]  8765 already running
)

call :port_busy 8766
if errorlevel 1 (
    echo [start] Replay 8766 for side-by-side comparison ...
    start "Replay 8766" /D "%CD%" cmd /c "%PY% t3_replay_server.py --port 8766 --speed 2 --run-dir runs\compare\static > runs\_svc_8766.log 2>&1"
    set "STARTED=1"
) else (
    echo [skip]  8766 already running
)

call :port_busy 5180
if errorlevel 1 (
    echo [start] Map frontend 5180 ...
    start "Map 5180" /D "%CD%\frontend\t3-map" cmd /c "npm run dev > ..\..\runs\_svc_5180.log 2>&1"
    set "STARTED=1"
) else (
    echo [skip]  5180 already running
)

if "%STARTED%"=="0" (
    echo.
    echo All four services are already up, opening the page.
)

echo.
echo Waiting a few seconds, then opening the browser ...
ping -n 7 127.0.0.1 >nul
start "" "http://127.0.0.1:8501"

echo.
echo ===== Ready =====
echo   Workbench   http://127.0.0.1:8501   ^(main entry: replay and map live inside^)
echo   Map only    http://127.0.0.1:5180
echo.
echo Close the four console windows to stop the services.
echo Logs:
echo   runs\_svc_8501.log
echo   runs\_svc_8765.log
echo   runs\_svc_8766.log
echo   runs\_svc_5180.log
echo.
ping -n 11 127.0.0.1 >nul
exit /b 0

rem ---------- helper: port busy? 0 = busy, 1 = free ----------
:port_busy
netstat -an | findstr /C:":%~1 " | findstr /I /C:"LISTENING" >nul 2>&1
if errorlevel 1 exit /b 1
exit /b 0
