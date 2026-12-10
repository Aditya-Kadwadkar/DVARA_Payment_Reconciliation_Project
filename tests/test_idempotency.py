"""Idempotency test: running the pipeline twice on identical files creates zero duplicates."""

from __future__ import annotations

from pathlib import Path

from src.database import get_connection
from src.generator import generate_datasets
from src.reconciliation import run_reconciliation_pipeline
from src.workbench import list_exceptions, resolve_exception


def _snapshot_db_counts(db_path: Path) -> dict:
    with get_connection(db_path) as conn:
        return {
            "ledger_transactions": conn.execute("SELECT COUNT(*) FROM ledger_transactions").fetchone()[0],
            "settlement_transactions": conn.execute("SELECT COUNT(*) FROM settlement_transactions").fetchone()[0],
            "staging_records": conn.execute("SELECT COUNT(*) FROM staging_records").fetchone()[0],
            "matched_transactions": conn.execute("SELECT COUNT(*) FROM matched_transactions").fetchone()[0],
            "exceptions": conn.execute("SELECT COUNT(*) FROM exceptions").fetchone()[0],
            "exception_history": conn.execute("SELECT COUNT(*) FROM exception_history").fetchone()[0],
            "reconciliation_reports": conn.execute("SELECT COUNT(*) FROM reconciliation_reports").fetchone()[0],
        }


def test_double_run_creates_zero_duplicates_and_identical_results(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    reports_dir = tmp_path / "reports"
    logs_dir = tmp_path / "logs"
    db_path = tmp_path / "recon.db"

    generate_datasets(num_transactions=10000, seed=7, output_dir=data_dir)

    ledger_csv = data_dir / "expected_ledger.csv"
    stl_csv = data_dir / "bank_settlements.csv"

    run1 = run_reconciliation_pipeline(
        ledger_csv=ledger_csv,
        settlement_csv=stl_csv,
        db_path=db_path,
        reports_dir=reports_dir,
        log_dir=logs_dir,
    )
    snap1 = _snapshot_db_counts(db_path)

    # Resolve one exception before rerun to verify operator work is preserved
    open_excs = list_exceptions(db_path=db_path, status="OPEN", limit=1)
    assert len(open_excs) == 1
    target_exc_id = open_excs[0]["exception_id"]
    resolve_exception(
        exception_id=target_exc_id,
        resolution_reason="Confirmed with bank UTR statement",
        resolved_by="QA Tester",
        user_comment="Test resolution preservation",
        db_path=db_path,
    )
    snap_after_resolve = _snapshot_db_counts(db_path)

    # Second run on identical files
    run2 = run_reconciliation_pipeline(
        ledger_csv=ledger_csv,
        settlement_csv=stl_csv,
        db_path=db_path,
        reports_dir=reports_dir,
        log_dir=logs_dir,
    )
    snap2 = _snapshot_db_counts(db_path)

    assert snap2 == snap_after_resolve
    assert snap2["ledger_transactions"] == snap1["ledger_transactions"]
    assert snap2["settlement_transactions"] == snap1["settlement_transactions"]
    assert snap2["matched_transactions"] == snap1["matched_transactions"]
    assert snap2["exceptions"] == snap1["exceptions"]
    assert snap2["reconciliation_reports"] == snap1["reconciliation_reports"]

    assert run2["matching"]["newly_inserted_matches"] == 0
    assert run2["classification"]["newly_inserted_exceptions"] == 0
    assert run2["classification"]["newly_inserted_history"] == 0

    # Total Value at Risk and overall totals remain identical
    assert run1["stats"]["overall"]["total_expected_collection_value"] == run2["stats"]["overall"]["total_expected_collection_value"]
    assert run1["stats"]["overall"]["total_matched_value"] == run2["stats"]["overall"]["total_matched_value"]
    assert run1["stats"]["overall"]["money_value_at_risk"] == run2["stats"]["overall"]["money_value_at_risk"]

    # Resolved status was NOT overwritten by rerun
    with get_connection(db_path) as conn:
        row = conn.execute(
            "SELECT exception_status, resolution_reason FROM exceptions WHERE exception_id = ?",
            (target_exc_id,),
        ).fetchone()
        assert row["exception_status"] == "RESOLVED"
        assert row["resolution_reason"] == "Confirmed with bank UTR statement"
