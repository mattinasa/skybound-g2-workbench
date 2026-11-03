@echo off
rem ChatSUMO-Agent launcher for Team SkyBound
rem Double-click this file to start the app.
rem API key is NOT stored in this file. Put it in local_env.bat (gitignored).
cd /d %~dp0

set SUMO_HOME=C:\Program Files (x86)\SUMO
set PATH=C:\Program Files (x86)\SUMO\bin;%PATH%
set OPENAI_BASE_URL=https://api.deepseek.com
set OPENAI_MODEL=deepseek-chat
set OPENAI_TIMEOUT=60

if exist local_env.bat call local_env.bat

if "%OPENAI_API_KEY%"=="" (
    echo [ERROR] OPENAI_API_KEY is empty.
    echo Create local_env.bat next to this file, with one line:
    echo     set OPENAI_API_KEY=sk-your-key
    pause
    exit /b 1
)

".venv\Scripts\python.exe" -m streamlit run app_chat.py
pause
