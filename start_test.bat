@echo off
REM Relay local test: double-click to run. Opens http://127.0.0.1:8000/test
cd /d "%~dp0"
where py >nul 2>nul && (set PY=py -3) || (set PY=python)
%PY% --version >nul 2>nul || (echo Python 3.10+ not found. Install it from https://www.python.org/downloads/ and tick "Add to PATH". & pause & exit /b 1)
if not exist .venv (
  echo Creating virtual environment...
  %PY% -m venv .venv || (pause & exit /b 1)
)
call .venv\Scripts\activate.bat
python -m pip install -q -r requirements.txt || python -m pip install -q -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple || (pause & exit /b 1)
set RELAY_LOCAL_TEST=1
set DB_PATH=relay-test.db
start "" http://127.0.0.1:8000/test
echo Relay running at http://127.0.0.1:8000/test  (close this window to stop; keys are forgotten)
python -m uvicorn app:app --host 127.0.0.1 --port 8000
pause
