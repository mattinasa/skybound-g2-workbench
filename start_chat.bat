@echo off
setlocal EnableExtensions
chcp 65001 >nul
cd /d "%~dp0"
title SkyBound AI Chat Studio

rem ============================================================
rem Final workbench: single resident process.
rem   AI scenario chat (left 35%) + dual-map comparison (right 65%)
rem   POST /api/chat_simulate runs two real SUMO simulations.
rem Keep this file ASCII-only. cmd.exe mis-parses non-ASCII lines
rem in long batch files under chcp 65001. Chinese text goes to docs.
rem ============================================================

set "PYTHONUTF8=1"
set "PY=.venv\Scripts\python.exe"

if not exist "%PY%" (
    echo [ERROR] No virtual environment. Run setup_team_env.bat first.
    pause
    exit /b 1
)

if not exist "frontend\t3-map\dist\index.html" (
    echo [build] Map frontend not built yet, running npm build ...
    pushd "frontend\t3-map"
    call npm install
    call npm run build
    popd
)

echo.
echo ===== SkyBound AI Chat Studio =====
echo   Starting resident server on http://127.0.0.1:8080
echo   Press Ctrl+C to stop.
echo.
"%PY%" serve_chat.py --port 8080
pause
