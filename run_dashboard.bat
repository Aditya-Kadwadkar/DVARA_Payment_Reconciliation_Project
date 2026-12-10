@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
    echo Creating virtual environment...
    python -m venv .venv
)

call ".venv\Scripts\activate.bat"
python -m pip install -q -r requirements.txt

if not exist "reconciliation.db" (
    echo Database not found. Running pipeline first...
    python run_pipeline.py --generate
)

echo Launching Streamlit Payment Reconciliation Dashboard...
streamlit run dashboard\app.py
