@echo off
cd /d "%~dp0"
if not exist .venv python -m venv .venv
.venv\Scripts\python -m pip install -q -r requirements.txt || goto end
.venv\Scripts\python get_docs.py
start "" /min cmd /c "timeout /t 4 >nul & start http://localhost:8000"
.venv\Scripts\python -m uvicorn app:app --port 8000
:end
pause
