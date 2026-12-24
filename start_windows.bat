@echo off
REM Double-click to start. First run installs the required packages.
cd /d "%~dp0"
if not exist .venv (
    echo Setting up for the first time...
    python -m venv .venv || (echo Python is not installed. Install it from python.org and tick "Add to PATH". & pause & exit /b)
    .venv\Scripts\python -m pip install --upgrade pip
    .venv\Scripts\python -m pip install -r requirements.txt
)
.venv\Scripts\python -m streamlit run app.py
pause
