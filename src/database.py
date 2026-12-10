"""SQLite persistence layer and idempotent schema for the Payment Reconciliation Engine."""

from __future__ import annotations

import sqlite3
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
REPORTS_DIR = BASE_DIR / "reports"
LOGS_DIR = BASE_DIR / "logs"
DB_PATH = BASE_DIR / "reconciliation.db"

SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS ledger_transactions (
    transaction_id TEXT PRIMARY KEY,
    payment_reference TEXT NOT NULL,
    payment_reference_norm TEXT NOT NULL,
    customer_id TEXT NOT NULL,
    transaction_date TEXT NOT NULL,
    expected_amount REAL NOT NULL,
    payment_method TEXT NOT NULL,
    payment_status TEXT NOT NULL,
    row_hash TEXT NOT NULL UNIQUE,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_ledger_ref_norm
    ON ledger_transactions (payment_reference_norm);
CREATE INDEX IF NOT EXISTS idx_ledger_date
    ON ledger_transactions (transaction_date);

CREATE TABLE IF NOT EXISTS settlement_transactions (
    settlement_id TEXT PRIMARY KEY,
    payment_reference TEXT NOT NULL,
    payment_reference_norm TEXT NOT NULL,
    settlement_date TEXT NOT NULL,
    settlement_amount REAL NOT NULL,
    transaction_fee REAL NOT NULL,
    gross_amount REAL NOT NULL,
    provider TEXT NOT NULL,
    settlement_status TEXT NOT NULL,
    row_hash TEXT NOT NULL UNIQUE,
    ingested_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_settlement_ref_norm
    ON settlement_transactions (payment_reference_norm);
CREATE INDEX IF NOT EXISTS idx_settlement_date
    ON settlement_transactions (settlement_date);

CREATE TABLE IF NOT EXISTS staging_records (
    staging_id INTEGER PRIMARY KEY AUTOINCREMENT,
    source_type TEXT NOT NULL,
    record_key TEXT,
    row_number INTEGER NOT NULL,
    row_hash TEXT NOT NULL UNIQUE,
    raw_payload TEXT NOT NULL,
    status TEXT NOT NULL,            -- 'PROCESSED' or 'REJECTED'
    error_reason TEXT,
    run_id TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_staging_status
    ON staging_records (source_type, status);

CREATE TABLE IF NOT EXISTS matched_transactions (
    match_id TEXT PRIMARY KEY,
    transaction_id TEXT NOT NULL UNIQUE,
    settlement_id TEXT NOT NULL UNIQUE,
    match_pass TEXT NOT NULL,        -- 'PASS_1_EXACT' or 'PASS_2_FUZZY'
    match_status TEXT NOT NULL,      -- 'EXACT_MATCH', 'FUZZY_MATCH', 'MATCHED_LATE', 'MATCHED_WITH_EXCEPTION', 'LOW_CONFIDENCE_REVIEW'
    reference_similarity REAL NOT NULL,
    amount_difference REAL NOT NULL,
    date_difference_days INTEGER NOT NULL,
    confidence_score REAL NOT NULL,
    needs_review INTEGER NOT NULL DEFAULT 0,
    run_id TEXT NOT NULL,
    matched_at TEXT NOT NULL,
    FOREIGN KEY (transaction_id) REFERENCES ledger_transactions(transaction_id),
    FOREIGN KEY (settlement_id) REFERENCES settlement_transactions(settlement_id)
);

CREATE TABLE IF NOT EXISTS exceptions (
    exception_id TEXT PRIMARY KEY,
    exception_key TEXT NOT NULL UNIQUE,
    transaction_id TEXT,
    settlement_id TEXT,
    exception_type TEXT NOT NULL,
    expected_amount REAL NOT NULL DEFAULT 0.0,
    actual_amount REAL NOT NULL DEFAULT 0.0,
    difference REAL NOT NULL DEFAULT 0.0,
    amount_at_risk REAL NOT NULL DEFAULT 0.0,
    detection_date TEXT NOT NULL,
    exception_status TEXT NOT NULL DEFAULT 'OPEN', -- 'OPEN', 'IN_REVIEW', 'RESOLVED'
    detection_reason TEXT NOT NULL,
    resolution_reason TEXT,
    resolved_by TEXT,
    resolved_at TEXT,
    user_comment TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_exceptions_type_status
    ON exceptions (exception_type, exception_status);
CREATE INDEX IF NOT EXISTS idx_exceptions_date
    ON exceptions (detection_date);

CREATE TABLE IF NOT EXISTS exception_history (
    history_id INTEGER PRIMARY KEY AUTOINCREMENT,
    event_key TEXT NOT NULL UNIQUE,
    exception_id TEXT NOT NULL,
    action TEXT NOT NULL,
    old_status TEXT,
    new_status TEXT NOT NULL,
    actor TEXT NOT NULL,
    reason TEXT NOT NULL,
    comment TEXT,
    changed_at TEXT NOT NULL,
    FOREIGN KEY (exception_id) REFERENCES exceptions(exception_id)
);

CREATE INDEX IF NOT EXISTS idx_history_exc_id
    ON exception_history (exception_id, history_id);

CREATE TABLE IF NOT EXISTS reconciliation_runs (
    run_id TEXT PRIMARY KEY,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    ledger_hash TEXT NOT NULL,
    settlement_hash TEXT NOT NULL,
    status TEXT NOT NULL,
    metrics_json TEXT,
    result_hash TEXT
);

CREATE TABLE IF NOT EXISTS reconciliation_reports (
    report_date TEXT PRIMARY KEY,
    run_id TEXT NOT NULL,
    total_expected_txns INTEGER NOT NULL,
    total_settlement_txns INTEGER NOT NULL,
    exact_matches INTEGER NOT NULL,
    fuzzy_matches INTEGER NOT NULL,
    missing_settlements INTEGER NOT NULL,
    duplicate_settlements INTEGER NOT NULL,
    amount_mismatches INTEGER NOT NULL,
    late_settlements INTEGER NOT NULL,
    reference_mismatches INTEGER NOT NULL,
    unmatched_transactions INTEGER NOT NULL,
    total_expected_value REAL NOT NULL,
    total_settled_value REAL NOT NULL,
    total_matched_value REAL NOT NULL,
    total_unmatched_value REAL NOT NULL,
    money_value_at_risk REAL NOT NULL,
    report_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def get_connection(db_path: Path | str = DB_PATH) -> sqlite3.Connection:
    """Return a SQLite connection configured with foreign keys and dict-like row access."""
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    return conn


def init_db(db_path: Path | str = DB_PATH) -> None:
    """Create all schema tables and indexes idempotently."""
    Path(db_path).parent.mkdir(parents=True, exist_ok=True)
    with get_connection(db_path) as conn:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
