@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo [ERROR] 请先双击 setup_team_env.bat。
    pause
    exit /b 1
)

if defined CHATSUMO_PIP_INDEX set "PIP_INDEX_URL=%CHATSUMO_PIP_INDEX%"
if not defined SUMO_HOME (
    for /f "usebackq delims=" %%S in (`".venv\Scripts\python.exe" tools\find_sumo.py`) do set "SUMO_HOME=%%S"
)
if not defined SUMO_HOME (
    echo [ERROR] 未找到 SUMO，请安装 SUMO 1.28。
    pause
    exit /b 1
)
if exist "%SUMO_HOME%\bin" set "PATH=%SUMO_HOME%\bin;%PATH%"

rem 找 npm：系统 PATH → Program Files → 用户级安装 → WorkBuddy 自带 node。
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
    echo [1/3] 安装 T3 前端依赖...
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

echo [2/3] 启动 SUMO 实时数据服务...
start "T3 SUMO Live Data" /D "%CD%" cmd /k ".venv\Scripts\python.exe t3_live_server.py --loop"

echo [3/3] 启动地图页面...
start "T3 Map Web" /D "%CD%\frontend\t3-map" cmd /k "npm run dev"

timeout /t 3 /nobreak >nul
start "" "http://127.0.0.1:5180"
