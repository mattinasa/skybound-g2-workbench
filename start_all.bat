@echo off
setlocal EnableExtensions
chcp 936 >nul
cd /d "%~dp0"
title SkyBound 仿真工作台

rem ============================================================
rem One launcher for all three services:
rem   Workbench 8501  Streamlit workbench (main entry)
rem   Replay   8765  replay server (reads runs\session_chat)
rem   Map      5180  map frontend (vehicles and signals)
rem Only starts what is not already listening, so double-clicking
rem twice will not spawn duplicates.
rem Each service writes to runs\_svc_<port>.log for troubleshooting.
rem For a single service use start_chatsumo.bat / start_t3_replay.bat.
rem ============================================================

set "PYTHONUTF8=1"
set "PY=.venv\Scripts\python.exe"

echo.
echo ===== SkyBound 仿真工作台 =====
echo.

if exist "local_env.bat" call "local_env.bat"

rem ---------- 0. environment ----------
if not exist "%PY%" (
    echo [错误] 还没有虚拟环境。
    echo        请先双击 setup_team_env.bat（只需一次，约 2-3 分钟）。
    echo.
    pause
    exit /b 1
)
echo [检查] Python 环境：OK

if not defined SUMO_HOME (
    for /f "usebackq delims=" %%S in (`"%PY%" tools\find_sumo.py`) do set "SUMO_HOME=%%S"
)
if not defined SUMO_HOME (
    echo [错误] 没找到 SUMO。
    echo        请安装 SUMO 1.28，或在 local_env.bat 里写：
    echo            set "SUMO_HOME=D:\你的路径\sumo-win64-1.28.0"
    echo.
    pause
    exit /b 1
)
if exist "%SUMO_HOME%\bin" set "PATH=%SUMO_HOME%\bin;%PATH%"
echo [检查] SUMO：%SUMO_HOME%

rem npm lookup: PATH -> Program Files -> user install -> bundled node
where npm >nul 2>&1
if errorlevel 1 if exist "%ProgramFiles%\nodejs\npm.cmd" set "PATH=%ProgramFiles%\nodejs;%PATH%"
if errorlevel 1 if exist "%LOCALAPPDATA%\Programs\nodejs\npm.cmd" set "PATH=%LOCALAPPDATA%\Programs\nodejs;%PATH%"
if errorlevel 1 for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\node\versions\*") do if exist "%%~D\npm.cmd" set "PATH=%%~D;%PATH%"
where npm >nul 2>&1
if errorlevel 1 (
    echo [错误] 没找到 Node.js/npm。请安装 Node.js LTS，
    echo        或在 local_env.bat 里加一行：set "PATH=你的node目录;%%PATH%%"
    echo.
    pause
    exit /b 1
)
echo [检查] Node.js：OK

if not exist "frontend\t3-map\node_modules" (
    echo [准备] 安装地图前端依赖（只需一次）...
    pushd "frontend\t3-map"
    call npm install
    if errorlevel 1 (
        popd
        echo [错误] 前端依赖安装失败，请检查网络后重试。
        pause
        exit /b 1
    )
    popd
)

rem ---------- 1. demo data ----------
rem runs\ is gitignored, so a fresh clone has nothing to show.
set "PYTHONIOENCODING=gbk"
"%PY%" tools\bootstrap_demo.py
set "PYTHONIOENCODING=utf-8"
echo.

rem ---------- 2. start services ----------
set "STARTED=0"

call :port_busy 8501
if errorlevel 1 (
    echo [启动] 工作台 8501 ...
    start "Workbench 8501" /D "%CD%" cmd /c "%PY% -m streamlit run app_chat.py --server.port 8501 --server.address 127.0.0.1 --server.headless true > runs\_svc_8501.log 2>&1"
    set "STARTED=1"
) else (
    echo [跳过] 8501 已在运行（上次的窗口还开着）
)

call :port_busy 8765
if errorlevel 1 (
    echo [启动] 同源回放服务 8765 ...
    start "Replay 8765" /D "%CD%" cmd /c "%PY% t3_replay_server.py > runs\_svc_8765.log 2>&1"
    set "STARTED=1"
) else (
    echo [跳过] 8765 已在运行
)

call :port_busy 5180
if errorlevel 1 (
    echo [启动] 地图前端 5180 ...
    start "Map 5180" /D "%CD%\frontend\t3-map" cmd /c "npm run dev > ..\..\runs\_svc_5180.log 2>&1"
    set "STARTED=1"
) else (
    echo [跳过] 5180 已在运行
)

if "%STARTED%"=="0" (
    echo.
    echo 三个服务都已经在跑，直接打开页面。
)

echo.
echo 等几秒让服务起来，然后自动打开浏览器...
ping -n 7 127.0.0.1 >nul
start "" "http://127.0.0.1:8501"

echo.
echo ===== 已就绪 =====
echo   工作台      http://127.0.0.1:8501   （主入口，回放和地图都在页面里）
echo   地图前端    http://127.0.0.1:5180   （单独看动画时用）
echo.
echo 关闭：三个黑色命令行窗口各自关掉即可。
echo 日志：runs\_svc_8501.log / _svc_8765.log / _svc_5180.log
echo.
ping -n 11 127.0.0.1 >nul
exit /b 0

rem ---------- helper: port busy? 0 = busy, 1 = free ----------
:port_busy
netstat -an | findstr /C:":%~1 " | findstr /I /C:"LISTENING" >nul 2>&1
if errorlevel 1 exit /b 1
exit /b 0
