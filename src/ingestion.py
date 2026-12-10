"""Staging-based CSV ingestion pipeline with row-level validation and queue processing.

Flow: CSV files -> Row validation -> staging_records (SQLite) -> processing queue -> DB tables.
Invalid rows are isolated, logged to logs/ingestion.log, and stored as REJECTED without
stopping the pipeline. All writes are idempotent via deterministic SHA-256 row hashes.
"""

from __future__ import annotations

import csv
import hashlib
import json
import logging
import queue
import re
from datetime import datetime
from pathlib import Path

from src.database import LOGS_DIR, get_connection, init_db

LEDGER_REQUIRED_COLS = {
    "transaction_id",
    "payment_reference",
    "customer_id",
    "transaction_date",
    "expected_amount",
    "payment_method",
    "payment_status",
}

SETTLEMENT_REQUIRED_COLS = {
    "settlement_id",
    "payment_reference",
    "settlement_date",
    "settlement_amount",
    "transaction_fee",
    "provider",
    "settlement_status",
}

SUPPORTED_DATE_FORMATS = (
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%b-%Y",
    "%m-%d-%Y",
    "%Y/%m/%d",
    "%d-%m-%Y",
    "%Y-%m-%d %H:%M:%S",
)


class ValidationError(ValueError):
    """Raised when an individual CSV row fails schema or value checks."""


def _get_ingestion_logger(log_dir: Path = LOGS_DIR) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("recon.ingestion")
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        fh = logging.FileHandler(log_dir / "ingestion.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
        logger.addHandler(fh)
    return logger


def normalize_reference(raw_ref: str | None) -> str:
    """Trim leading/trailing and internal stray whitespace and uppercase."""
    if raw_ref is None or not str(raw_ref).strip():
        raise ValidationError("Blank or missing payment_reference")
    cleaned = re.sub(r"\s+", "", str(raw_ref)).upper()
    if len(cleaned) < 4:
        raise ValidationError(f"payment_reference too short: {cleaned!r}")
    return cleaned


def normalize_date(raw_date: str | None) -> str:
    """Parse supported bank/ledger date strings into ISO YYYY-MM-DD."""
    if raw_date is None or not str(raw_date).strip():
        raise ValidationError("Blank or missing date")
    text = str(raw_date).strip()
    for fmt in SUPPORTED_DATE_FORMATS:
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    raise ValidationError(f"Unsupported date format: {raw_date!r}")


def parse_positive_amount(raw_val: str | None, field_name: str, allow_zero: bool = False) -> float:
    """Validate numeric currency field and round to 2 decimal places."""
    if raw_val is None or not str(raw_val).strip():
        raise ValidationError(f"Missing {field_name}")
    cleaned = str(raw_val).strip().replace(",", "").replace("₹", "")
    try:
        val = float(cleaned)
    except ValueError as exc:
        raise ValidationError(f"Non-numeric {field_name}: {raw_val!r}") from exc
    if allow_zero:
        if val < 0:
            raise ValidationError(f"Negative {field_name}: {val}")
    else:
        if val <= 0:
            raise ValidationError(f"Non-positive {field_name}: {val}")
    return round(val, 2)


def compute_row_hash(source_type: str, row: dict[str, str]) -> str:
    payload = json.dumps({"source": source_type, "row": row}, sort_keys=True, ensure_ascii=True)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with Path(path).open("rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _validate_ledger_row(row: dict[str, str]) -> tuple:
    txn_id = (row.get("transaction_id") or "").strip()
    if not txn_id:
        raise ValidationError("Missing transaction_id")
    ref_raw = str(row.get("payment_reference") or "")
    ref_norm = normalize_reference(ref_raw)
    customer_id = (row.get("customer_id") or "").strip()
    if not customer_id:
        raise ValidationError("Missing customer_id")
    txn_date = normalize_date(row.get("transaction_date"))
    expected_amount = parse_positive_amount(row.get("expected_amount"), "expected_amount")
    method = (row.get("payment_method") or "").strip().upper()
    if not method:
        raise ValidationError("Missing payment_method")
    status = (row.get("payment_status") or "").strip().upper() or "CAPTURED"
    return (txn_id, ref_raw.strip(), ref_norm, customer_id, txn_date, expected_amount, method, status)


def _validate_settlement_row(row: dict[str, str]) -> tuple:
    sid = (row.get("settlement_id") or "").strip()
    if not sid:
        raise ValidationError("Missing settlement_id")
    ref_raw = str(row.get("payment_reference") or "")
    ref_norm = normalize_reference(ref_raw)
    stl_date = normalize_date(row.get("settlement_date"))
    stl_amt = parse_positive_amount(row.get("settlement_amount"), "settlement_amount")
    fee = parse_positive_amount(row.get("transaction_fee"), "transaction_fee", allow_zero=True)
    gross = round(stl_amt + fee, 2)
    provider = (row.get("provider") or "").strip().upper() or "UNKNOWN"
    status = (row.get("settlement_status") or "").strip().upper() or "SETTLED"
    return (sid, ref_raw.strip(), ref_norm, stl_date, stl_amt, fee, gross, provider, status)


def ingest_file(
    csv_path: Path | str,
    source_type: str,
    run_id: str,
    db_path: Path | str,
    log_dir: Path = LOGS_DIR,
) -> dict:
    """Validate CSV rows into SQLite staging, enqueue valid rows, and persist idempotently."""
    if source_type not in ("ledger", "settlement"):
        raise ValueError(f"Unsupported source_type: {source_type}")

    path = Path(csv_path)
    if not path.exists():
        raise FileNotFoundError(f"CSV file not found: {path}")

    logger = _get_ingestion_logger(log_dir)
    init_db(db_path)

    required_cols = LEDGER_REQUIRED_COLS if source_type == "ledger" else SETTLEMENT_REQUIRED_COLS
    now_iso = datetime.now().isoformat(timespec="seconds")

    processing_queue: queue.Queue[tuple[str, tuple]] = queue.Queue()
    staging_rows: list[tuple] = []
    rejected_count = 0
    total_read = 0

    with path.open("r", newline="", encoding="utf-8") as f:
        reader = csv.DictReader(f)
        if not reader.fieldnames or not required_cols.issubset(set(reader.fieldnames)):
            missing = sorted(required_cols - set(reader.fieldnames or []))
            raise ValueError(f"{path.name} missing required columns: {missing}")

        for row_num, raw_row in enumerate(reader, start=2):
            total_read += 1
            row_hash = compute_row_hash(source_type, raw_row)
            raw_json = json.dumps(raw_row, sort_keys=True, ensure_ascii=True)
            rec_key = (
                (raw_row.get("transaction_id") or "").strip()
                if source_type == "ledger"
                else (raw_row.get("settlement_id") or "").strip()
            )
            try:
                parsed = _validate_ledger_row(raw_row) if source_type == "ledger" else _validate_settlement_row(raw_row)
                staging_rows.append((source_type, rec_key or None, row_num, row_hash, raw_json, "PROCESSED", None, run_id, now_iso))
                processing_queue.put((row_hash, parsed))
            except Exception as exc:
                rejected_count += 1
                reason = str(exc)
                staging_rows.append((source_type, rec_key or None, row_num, row_hash, raw_json, "REJECTED", reason, run_id, now_iso))
                logger.warning("REJECTED %s row %d (key=%s): %s | payload=%s", source_type, row_num, rec_key or "NONE", reason, raw_json)

    # Drain processing queue into structured target batches
    valid_records: list[tuple] = []
    while not processing_queue.empty():
        row_hash, parsed = processing_queue.get()
        valid_records.append((*parsed, row_hash, now_iso))
        processing_queue.task_done()

    with get_connection(db_path) as conn:
        conn.executemany(
            """
            INSERT OR IGNORE INTO staging_records
                (source_type, record_key, row_number, row_hash, raw_payload, status, error_reason, run_id, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            staging_rows,
        )

        if source_type == "ledger":
            before = conn.execute("SELECT COUNT(*) FROM ledger_transactions").fetchone()[0]
            conn.executemany(
                """
                INSERT OR IGNORE INTO ledger_transactions
                    (transaction_id, payment_reference, payment_reference_norm, customer_id,
                     transaction_date, expected_amount, payment_method, payment_status,
                     row_hash, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                valid_records,
            )
            after = conn.execute("SELECT COUNT(*) FROM ledger_transactions").fetchone()[0]
        else:
            before = conn.execute("SELECT COUNT(*) FROM settlement_transactions").fetchone()[0]
            conn.executemany(
                """
                INSERT OR IGNORE INTO settlement_transactions
                    (settlement_id, payment_reference, payment_reference_norm, settlement_date,
                     settlement_amount, transaction_fee, gross_amount, provider, settlement_status,
                     row_hash, ingested_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                valid_records,
            )
            after = conn.execute("SELECT COUNT(*) FROM settlement_transactions").fetchone()[0]

        conn.commit()

    inserted = after - before
    logger.info(
        "INGESTION %s complete | file=%s | read=%d | valid=%d | inserted=%d | rejected=%d",
        source_type,
        path.name,
        total_read,
        len(valid_records),
        inserted,
        rejected_count,
    )

    return {
        "source_type": source_type,
        "file": str(path),
        "total_read": total_read,
        "valid_rows": len(valid_records),
        "newly_inserted": inserted,
        "deduplicated_skipped": len(valid_records) - inserted,
        "rejected_rows": rejected_count,
    }
