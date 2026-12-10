@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    python -m venv .venv
)

call ".venv\Scripts\activate.bat"
echo Installing dependencies...
python -m pip install -q -r requirements.txt

if not exist "data\expected_ledger.csv" (
    echo Generating synthetic ledger and settlement datasets...
    python run_pipeline.py --generate --verify-rerun
) else (
    echo Running reconciliation pipeline...
    python run_pipeline.py --verify-rerun
)

echo Launching Streamlit dashboard...
streamlit run dashboard\app.py
