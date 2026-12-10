"""End-to-end tests for reconciliation reporting, evaluation, and workbench resolution."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from src.generator import generate_datasets
from src.reconciliation import run_reconciliation_pipeline
from src.reporting import evaluate_against_answer_key
from src.workbench import get_exception_details, list_exceptions, resolve_exception


def test_end_to_end_reconciliation_evaluation_and_workbench(tmp_path: Path) -> None:
    data_dir = tmp_path / "data"
    reports_dir = tmp_path / "reports"
    logs_dir = tmp_path / "logs"
    db_path = tmp_path / "recon.db"

    generate_datasets(num_transactions=10000, seed=42, output_dir=data_dir)
    res = run_reconciliation_pipeline(
        ledger_csv=data_dir / "expected_ledger.csv",
        settlement_csv=data_dir / "bank_settlements.csv",
        db_path=db_path,
        reports_dir=reports_dir,
        log_dir=logs_dir,
    )

    assert (reports_dir / "daily_reconciliation_report.csv").exists()
    assert (reports_dir / "reconciliation_summary.json").exists()
    assert res["stats"]["overall"]["total_expected_transactions"] == 10000
    assert res["stats"]["overall"]["money_value_at_risk"] > 0

    eval_res = evaluate_against_answer_key(db_path, data_dir / "answer_key.csv", reports_dir)
    metrics_df = pd.read_csv(reports_dir / "error_metrics.csv")
    assert len(metrics_df) == 5
    assert eval_res["overall_precision"] > 0.85
    assert eval_res["overall_recall"] > 0.85

    # Workbench resolution flow
    excs = list_exceptions(db_path=db_path, status="OPEN", limit=5)
    assert len(excs) > 0
    eid = excs[0]["exception_id"]
    details = resolve_exception(
        exception_id=eid,
        resolution_reason="Bank confirmed T+1 settlement adjustment",
        resolved_by="Finance Ops",
        user_comment="Verified via NEFT UTR",
        db_path=db_path,
    )
    assert details["exception"]["exception_status"] == "RESOLVED"
    assert len(details["history"]) == 2
    assert details["history"][0]["action"] == "CREATED"
    assert details["history"][1]["action"] == "RESOLVED"

    fetched = get_exception_details(eid, db_path)
    assert fetched is not None
    assert fetched["exception"]["resolved_by"] == "Finance Ops"
