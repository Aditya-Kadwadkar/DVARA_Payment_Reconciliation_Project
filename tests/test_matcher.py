"""Tests for date/reference normalization, bad-row isolation, and two-pass matching."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from src.classifier import classify_and_store_exceptions
from src.database import get_connection, init_db
from src.ingestion import ingest_file, normalize_date, normalize_reference
from src.matcher import run_two_pass_matching


def _write_csv(path: Path, rows: list[dict]) -> None:
    pd.DataFrame(rows).to_csv(path, index=False)


def test_date_and_reference_normalization() -> None:
    assert normalize_date("2026-12-01") == "2026-12-01"
    assert normalize_date("01/12/2026") == "2026-12-01"
    assert normalize_date("01-Dec-2026") == "2026-12-01"
    assert normalize_date("12-01-2026") == "2026-12-01"
    assert normalize_reference("  upi26  1201001 ") == "UPI261201001"


def test_ingestion_isolates_bad_rows_without_halting(tmp_path: Path) -> None:
    db_path = tmp_path / "test.db"
    init_db(db_path)

    stl_csv = tmp_path / "stl.csv"
    _write_csv(
        stl_csv,
        [
            {
                "settlement_id": "STL001",
                "payment_reference": "  UPI2612010001 ",
                "settlement_date": "01/12/2026",
                "settlement_amount": "990.00",
                "transaction_fee": "10.00",
                "provider": "AXIS_UPI",
                "settlement_status": "SETTLED",
            },
            {
                "settlement_id": "STL002",
                "payment_reference": "UPI2612010002",
                "settlement_date": "99-99-2026",
                "settlement_amount": "500.00",
                "transaction_fee": "0.00",
                "provider": "AXIS_UPI",
                "settlement_status": "SETTLED",
            },
            {
                "settlement_id": "STL003",
                "payment_reference": "UPI2612010003",
                "settlement_date": "2026-12-01",
                "settlement_amount": "NOT_A_NUMBER",
                "transaction_fee": "0.00",
                "provider": "AXIS_UPI",
                "settlement_status": "SETTLED",
            },
        ],
    )

    stats = ingest_file(stl_csv, "settlement", "RUN-TEST", db_path, log_dir=tmp_path / "logs")
    assert stats["valid_rows"] == 1
    assert stats["rejected_rows"] == 2

    with get_connection(db_path) as conn:
        rejected = conn.execute("SELECT error_reason FROM staging_records WHERE status='REJECTED'").fetchall()
        assert len(rejected) == 2


def test_exact_fuzzy_duplicate_amount_and_missing_detection(tmp_path: Path) -> None:
    db_path = tmp_path / "recon.db"
    init_db(db_path)

    ledger_csv = tmp_path / "ledger.csv"
    stl_csv = tmp_path / "stl.csv"

    _write_csv(
        ledger_csv,
        [
            {"transaction_id": "T1", "payment_reference": "UPI261201000011", "customer_id": "C1", "transaction_date": "2026-12-01", "expected_amount": "1000.00", "payment_method": "UPI", "payment_status": "CAPTURED"},
            {"transaction_id": "T2", "payment_reference": "UPI261201000022", "customer_id": "C2", "transaction_date": "2026-12-01", "expected_amount": "1500.00", "payment_method": "UPI", "payment_status": "CAPTURED"},
            {"transaction_id": "T3", "payment_reference": "UPI261201000033", "customer_id": "C3", "transaction_date": "2026-12-01", "expected_amount": "2000.00", "payment_method": "NEFT", "payment_status": "CAPTURED"},
            {"transaction_id": "T4", "payment_reference": "UPI261201000044", "customer_id": "C4", "transaction_date": "2026-12-01", "expected_amount": "2500.00", "payment_method": "IMPS", "payment_status": "CAPTURED"},
            {"transaction_id": "T5", "payment_reference": "UPI261201000055", "customer_id": "C5", "transaction_date": "2026-12-01", "expected_amount": "3000.00", "payment_method": "NACH", "payment_status": "CAPTURED"},
        ],
    )

    _write_csv(
        stl_csv,
        [
            # T1: Exact match after fee + duplicate
            {"settlement_id": "S1", "payment_reference": "  upi261201000011 ", "settlement_date": "01-Dec-2026", "settlement_amount": "990.00", "transaction_fee": "10.00", "provider": "AXIS_UPI", "settlement_status": "SETTLED"},
            {"settlement_id": "S1_DUP", "payment_reference": "UPI261201000011", "settlement_date": "2026-12-01", "settlement_amount": "990.00", "transaction_fee": "10.00", "provider": "AXIS_UPI", "settlement_status": "SETTLED"},
            # T2: Reference typo -> fuzzy match + REFERENCE_MISMATCH
            {"settlement_id": "S2", "payment_reference": "UPI26120100002X", "settlement_date": "2026-12-01", "settlement_amount": "1500.00", "transaction_fee": "0.00", "provider": "AXIS_UPI", "settlement_status": "SETTLED"},
            # T3: Amount mismatch (short by Rs 300)
            {"settlement_id": "S3", "payment_reference": "UPI261201000033", "settlement_date": "2026-12-01", "settlement_amount": "1700.00", "transaction_fee": "0.00", "provider": "HDFC_BANK", "settlement_status": "SETTLED"},
            # T4: Late settlement (+1 day)
            {"settlement_id": "S4", "payment_reference": "UPI261201000044", "settlement_date": "2026-12-02", "settlement_amount": "2500.00", "transaction_fee": "0.00", "provider": "ICICI_BANK", "settlement_status": "SETTLED"},
            # T5 omitted -> MISSING_SETTLEMENT
        ],
    )

    ingest_file(ledger_csv, "ledger", "RUN-1", db_path, log_dir=tmp_path / "logs")
    ingest_file(stl_csv, "settlement", "RUN-1", db_path, log_dir=tmp_path / "logs")
    m_res = run_two_pass_matching(db_path, "RUN-1")
    c_res = classify_and_store_exceptions(db_path, m_res)

    assert c_res["by_type"]["DUPLICATE_SETTLEMENT"] == 1
    assert c_res["by_type"]["REFERENCE_MISMATCH"] == 1
    assert c_res["by_type"]["AMOUNT_MISMATCH"] == 1
    assert c_res["by_type"]["LATE_SETTLEMENT"] == 1
    assert c_res["by_type"]["MISSING_SETTLEMENT"] == 1
