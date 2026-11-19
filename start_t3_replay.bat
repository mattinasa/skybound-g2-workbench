@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

rem 同源回放：地图画面来自 T5 那次仿真的轨迹，指标读同一目录的 result.json。
rem 与 start_t3_map.bat 的区别：后者会另起一个 SUMO（不同源），演示/验收请用这个。

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] 请先双击 setup_team_env.bat。
    pause
    exit /b 1
)

if not exist "runs\session_chat\fcd.xml" (
    echo [提示] 还没有轨迹文件，先跑一次仿真：
    echo        .venv\Scripts\python.exe -m t5.service --scene single_tls --vph 600 --duration 600
    echo.
    choice /C YN /M "现在自动跑一次 600 veh/h 的 single_tls"
    if errorlevel 2 exit /b 1
    ".venv\Scripts\python.exe" -m t5.service --scene single_tls --vph 600 --duration 600
    if errorlevel 1 (
        echo [ERROR] 仿真失败，请查看上面的输出。
        pause
        exit /b 1
    )
)

rem 找 npm：系统 PATH → Program Files → 用户级安装 → WorkBuddy 自带 node。
rem 只查 Program Files 会在没装全局 Node 的机器上直接失败（本机就是这种情况）。
where npm >nul 2>&1
if errorlevel 1 if exist "%ProgramFiles%\nodejs\npm.cmd" set "PATH=%ProgramFiles%\nodejs;%PATH%"
if errorlevel 1 if exist "%LOCALAPPDATA%\Programs\nodejs\npm.cmd" set "PATH=%LOCALAPPDATA%\Programs\nodejs;%PATH%"
if errorlevel 1 for /d %%D in ("%USERPROFILE%\.workbuddy\binaries\node\versions\*") do if exist "%%~D\npm.cmd" set "PATH=%%~D;%PATH%"
where npm >nul 2>&1
if errorlevel 1 (
    echo [ERROR] 未找到 Node.js/npm。请安装 Node.js LTS，
    echo         或在 local_env.bat 里加一行：set "PATH=你的node目录;%%PATH%%"
    pause
    exit /b 1
)

if not exist "frontend\t3-map\node_modules" (
    echo [1/3] 安装地图前端依赖...
    pushd "frontend\t3-map"
    call npm install
    if errorlevel 1 (
        popd
        echo [ERROR] 前端依赖安装失败。
        pause
        exit /b 1
    )
    popd
)

echo [2/3] 启动同源回放服务（8765，不开 SUMO）...
start "T3 Replay (same run)" /D "%CD%" cmd /k ".venv\Scripts\python.exe t3_replay_server.py"

echo [3/3] 启动地图页面...
start "T3 Map Web" /D "%CD%\frontend\t3-map" cmd /k "npm run dev"

timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:5180"
