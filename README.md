# Payment Reconciliation Engine

Two-pass payment reconciliation pipeline, SQLite audit store, and Streamlit exception workbench built for Dvara Internship Task 9.

## Overview

The system reconciles expected collection ledgers (UPI, IMPS, NEFT, NACH) against daily bank/PSP settlement files containing realistic operational issues: missing credits, duplicate settlements, short/over-payments, T+1/T+2 late settlements, reference typos/truncations, mixed date formats, stray whitespace, MDR fee deductions, and malformed CSV rows.

Every stage is persisted in SQLite with deterministic keys so re-running the pipeline on identical input files creates zero duplicate records and preserves operator resolutions.

## Architecture

```
CSV Inputs (expected_ledger.csv, bank_settlements.csv)
   │
   ▼
[Ingestion Pipeline] (src/ingestion.py)
   ├─ Row validation (columns, dates, numeric INR amounts, whitespace trimming)
   ├─ Malformed rows ──► staging_records (status='REJECTED') + logs/ingestion.log
   └─ Valid rows ──► queue.Queue ──► ledger_transactions / settlement_transactions
   │
   ▼
[Two-Pass Matcher] (src/matcher.py)
   ├─ Pass 1 (Exact): normalized reference + exact gross amount (settled + fee)
   └─ Pass 2 (Fuzzy): date window [-1, +2]d + amount tolerance + RapidFuzz (>=85%)
                      with ambiguity rejection to avoid false matches
   │
   ▼
[Exception Classifier] (src/classifier.py)
   └─ MISSING_SETTLEMENT | DUPLICATE_SETTLEMENT | AMOUNT_MISMATCH |
      LATE_SETTLEMENT | REFERENCE_MISMATCH | UNMATCHED_UNKNOWN
   │
   ▼
[Reporting & Workbench] (src/reconciliation.py, src/reporting.py, dashboard/app.py)
   ├─ Daily CSV & JSON reports + Value-at-Risk calculations
   ├─ Post-pipeline answer-key evaluator (error_metrics.csv)
   └─ Streamlit Operations Console & Exception Workbench
```

## Project Structure

```
dvara internship project/
├── data/
│   ├── expected_ledger.csv
│   ├── bank_settlements.csv
│   └── answer_key.csv
├── src/
│   ├── __init__.py
│   ├── database.py          # SQLite schema & connection utilities
│   ├── generator.py         # Synthetic dataset & answer-key generator (Faker + fixed seed)
│   ├── ingestion.py         # Staging validation, queue processing, bad-row isolation
│   ├── matcher.py           # Pass 1 exact & Pass 2 RapidFuzz matching engine
│   ├── classifier.py        # Six-category exception classifier & audit event creator
│   ├── reconciliation.py    # Pipeline orchestrator & daily Value-at-Risk aggregation
│   ├── reporting.py         # CSV/JSON report writer & post-run answer-key evaluation
│   └── workbench.py         # Exception filtering, resolution updates, and history queries
├── dashboard/
│   └── app.py               # Streamlit dashboard & Exception Workbench
├── reports/
│   ├── daily_reconciliation_report.csv
│   ├── error_metrics.csv
│   ├── reconciliation_summary.json
│   └── project_writeup.md
├── tests/
│   ├── test_generator.py
│   ├── test_matcher.py
│   ├── test_idempotency.py
│   └── test_reconciliation.py
├── logs/
│   ├── ingestion.log
│   └── reconciliation.log
├── requirements.txt
├── run_pipeline.py
├── run_dashboard.bat
├── run_project.bat
└── README.md
```

## Setup & Installation (Windows)

```powershell
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

Or double-click `run_project.bat` to create `.venv`, install packages, generate datasets if missing, run the reconciliation pipeline, and open the Streamlit dashboard.

## Usage

### 1. Generate Data & Run Pipeline (with Idempotency Rerun Check)

```powershell
python run_pipeline.py --generate --verify-rerun
```

Options:
- `--generate`: Regenerate `data/expected_ledger.csv`, `data/bank_settlements.csv`, and `data/answer_key.csv` (10,500 expected rows, seed=42).
- `--verify-rerun`: Execute the pipeline twice on the same files and confirm `identical_results=True`, `new_matches=0`, `new_exceptions=0`.
- `--skip-eval`: Skip post-pipeline comparison against `answer_key.csv`.

### 2. Launch Streamlit Dashboard & Exception Workbench

```powershell
streamlit run dashboard\app.py
```

Or run `run_dashboard.bat`.

### 3. Run Automated Tests

```powershell
pytest -v
```

## Interpreting the Reports

- `reports/daily_reconciliation_report.csv`: Day-wise counts for expected/settlement transactions, Pass 1 exact matches, Pass 2 fuzzy matches, each exception type, expected vs. settled INR value, and Money Value at Risk.
- `reports/reconciliation_summary.json`: Consolidated metrics, deterministic `result_hash`, and the explicit Money Value at Risk calculation rules (duplicate credits are counted only for their excess settled value, never double-counting the primary matched transaction).
- `reports/error_metrics.csv`: Precision, Recall, and F1-score per seeded error type computed strictly after reconciliation finishes.
- `reports/project_writeup.md`: Engineering summary of matching design, observed false negatives/positives, idempotency guarantees, and future improvements.
