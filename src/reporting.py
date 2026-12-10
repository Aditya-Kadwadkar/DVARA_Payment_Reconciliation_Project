"""Report generation and post-pipeline answer-key evaluation."""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pandas as pd

from src.database import DATA_DIR, REPORTS_DIR, get_connection

SEEDED_EVAL_TYPES = (
    "MISSING_SETTLEMENT",
    "DUPLICATE_SETTLEMENT",
    "AMOUNT_MISMATCH",
    "LATE_SETTLEMENT",
    "REFERENCE_MISMATCH",
)


def write_reconciliation_reports(
    db_path: Path | str,
    reports_dir: Path | str = REPORTS_DIR,
    stats: dict | None = None,
) -> dict:
    """Export daily_reconciliation_report.csv, reconciliation_summary.json, and transaction details."""
    from src.reconciliation import compute_daily_reconciliation_stats

    rdir = Path(reports_dir)
    rdir.mkdir(parents=True, exist_ok=True)
    if stats is None:
        stats = compute_daily_reconciliation_stats(db_path)

    daily_df = pd.DataFrame(stats["daily"])
    daily_csv = rdir / "daily_reconciliation_report.csv"
    daily_df.to_csv(daily_csv, index=False)

    # Transaction-level reconciliation results CSV
    with get_connection(db_path) as conn:
        txn_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT l.transaction_id,
                       l.payment_reference AS expected_reference,
                       l.customer_id,
                       l.transaction_date,
                       l.expected_amount,
                       l.payment_method,
                       m.settlement_id,
                       s.payment_reference AS settled_reference,
                       s.settlement_date,
                       s.settlement_amount,
                       s.transaction_fee,
                       s.gross_amount AS settled_gross_amount,
                       COALESCE(m.match_pass, 'UNMATCHED') AS match_pass,
                       COALESCE(m.match_status, 'UNMATCHED') AS match_status,
                       m.reference_similarity,
                       m.amount_difference,
                       m.date_difference_days,
                       m.confidence_score,
                       e.exception_type,
                       e.exception_status,
                       e.amount_at_risk
                FROM ledger_transactions l
                LEFT JOIN matched_transactions m ON l.transaction_id = m.transaction_id
                LEFT JOIN settlement_transactions s ON m.settlement_id = s.settlement_id
                LEFT JOIN exceptions e ON l.transaction_id = e.transaction_id
                    AND e.exception_type != 'DUPLICATE_SETTLEMENT'
                ORDER BY l.transaction_id ASC
                """
            ).fetchall()
        ]
    txn_csv = rdir / "transaction_reconciliation_results.csv"
    pd.DataFrame(txn_rows).to_csv(txn_csv, index=False)

    summary_payload = {
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "money_value_at_risk_definition": (
            "MISSING_SETTLEMENT: expected_amount; AMOUNT_MISMATCH: |expected_amount - actual_gross_amount|; "
            "LATE_SETTLEMENT: expected_amount (delayed settlement exposure); REFERENCE_MISMATCH: expected_amount; "
            "DUPLICATE_SETTLEMENT: excess duplicate gross_amount (primary ledger amount is not double-counted); "
            "UNMATCHED_UNKNOWN: orphan settlement gross_amount."
        ),
        "overall": stats["overall"],
        "daily": stats["daily"],
        "result_hash": stats["result_hash"],
    }
    summary_json = rdir / "reconciliation_summary.json"
    summary_json.write_text(json.dumps(summary_payload, indent=2), encoding="utf-8")

    return {
        "daily_csv": str(daily_csv),
        "summary_json": str(summary_json),
        "transaction_csv": str(txn_csv),
    }


def evaluate_against_answer_key(
    db_path: Path | str,
    answer_key_csv: Path | str = DATA_DIR / "answer_key.csv",
    reports_dir: Path | str = REPORTS_DIR,
) -> dict:
    """Evaluate reconciliation output against answer_key.csv ONLY after pipeline execution."""
    ak_path = Path(answer_key_csv)
    if not ak_path.exists():
        raise FileNotFoundError(f"Answer key not found: {ak_path}")

    ak_df = pd.read_csv(ak_path, keep_default_na=False)
    rdir = Path(reports_dir)
    rdir.mkdir(parents=True, exist_ok=True)

    with get_connection(db_path) as conn:
        exc_rows = [dict(r) for r in conn.execute("SELECT * FROM exceptions").fetchall()]
        match_rows = [dict(r) for r in conn.execute("SELECT * FROM matched_transactions").fetchall()]

    exc_df = pd.DataFrame(exc_rows)
    if exc_df.empty:
        exc_df = pd.DataFrame(columns=["transaction_id", "settlement_id", "exception_type"])
    exc_df["transaction_id"] = exc_df["transaction_id"].fillna("")
    exc_df["settlement_id"] = exc_df["settlement_id"].fillna("")

    metrics_rows: list[dict] = []
    total_seeded = 0
    total_tp = 0
    total_fp = 0
    total_fn = 0

    for err_type in SEEDED_EVAL_TYPES:
        seeded_sub = ak_df[ak_df["seeded_error_type"] == err_type]
        pred_sub = exc_df[exc_df["exception_type"] == err_type]

        if err_type == "DUPLICATE_SETTLEMENT":
            seeded_keys = set(zip(seeded_sub["transaction_id"], seeded_sub["settlement_id"]))
            pred_keys = set(zip(pred_sub["transaction_id"], pred_sub["settlement_id"]))
        elif err_type == "MISSING_SETTLEMENT":
            seeded_keys = set(seeded_sub["transaction_id"])
            pred_keys = set(pred_sub["transaction_id"])
        else:
            # Verify both transaction_id and settlement_id align with the seeded anomaly
            seeded_keys = set(zip(seeded_sub["transaction_id"], seeded_sub["settlement_id"]))
            pred_keys = set(zip(pred_sub["transaction_id"], pred_sub["settlement_id"]))

        tp = len(seeded_keys & pred_keys)
        fp = len(pred_keys - seeded_keys)
        fn = len(seeded_keys - pred_keys)

        precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
        recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
        f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0

        total_seeded += len(seeded_keys)
        total_tp += tp
        total_fp += fp
        total_fn += fn

        metrics_rows.append(
            {
                "error_type": err_type,
                "seeded_count": len(seeded_keys),
                "predicted_count": len(pred_keys),
                "true_positives": tp,
                "false_positives": fp,
                "missed_errors": fn,
                "precision": round(precision, 4),
                "recall": round(recall, 4),
                "f1_score": round(f1, 4),
            }
        )

    # Identify false matches in matched_transactions
    missing_txns = set(ak_df[ak_df["seeded_error_type"] == "MISSING_SETTLEMENT"]["transaction_id"])
    orphan_stls = set(ak_df[ak_df["seeded_error_type"] == "UNMATCHED_UNKNOWN"]["settlement_id"])
    stl_to_true_txn = {
        r["settlement_id"]: r["transaction_id"]
        for _, r in ak_df.iterrows()
        if r["settlement_id"] and r["transaction_id"]
    }
    seeded_ref_pairs = set(
        zip(
            ak_df[ak_df["seeded_error_type"] == "REFERENCE_MISMATCH"]["transaction_id"],
            ak_df[ak_df["seeded_error_type"] == "REFERENCE_MISMATCH"]["settlement_id"],
        )
    )

    false_matches: list[dict] = []
    for m in match_rows:
        tid = m["transaction_id"]
        sid = m["settlement_id"]
        is_false = False
        reason = ""
        if tid in missing_txns:
            is_false = True
            reason = "Matched a ledger transaction that was seeded as MISSING_SETTLEMENT."
        elif sid in orphan_stls:
            is_false = True
            reason = "Matched an orphan UNMATCHED_UNKNOWN settlement to a ledger transaction."
        elif sid in stl_to_true_txn and stl_to_true_txn[sid] != tid:
            is_false = True
            reason = f"Paired settlement {sid} with {tid} instead of true {stl_to_true_txn[sid]}."
        elif m["reference_similarity"] < 100.0 and (tid, sid) not in seeded_ref_pairs:
            is_false = True
            reason = "Fuzzy matched pair whose references were not a seeded reference mismatch."

        if is_false:
            false_matches.append(
                {
                    "transaction_id": tid,
                    "settlement_id": sid,
                    "match_pass": m["match_pass"],
                    "reference_similarity": m["reference_similarity"],
                    "confidence_score": m["confidence_score"],
                    "reason": reason,
                }
            )

    # Collect concrete examples of missed errors for post-mortem analysis
    missed_examples: list[dict] = []
    pred_by_type = {
        et: set(zip(exc_df[exc_df["exception_type"] == et]["transaction_id"], exc_df[exc_df["exception_type"] == et]["settlement_id"]))
        for et in SEEDED_EVAL_TYPES
    }
    for _, row in ak_df.iterrows():
        et = row["seeded_error_type"]
        if et not in SEEDED_EVAL_TYPES:
            continue
        key = row["transaction_id"] if et == "MISSING_SETTLEMENT" else (row["transaction_id"], row["settlement_id"])
        pred_set = (
            set(exc_df[exc_df["exception_type"] == "MISSING_SETTLEMENT"]["transaction_id"])
            if et == "MISSING_SETTLEMENT"
            else pred_by_type[et]
        )
        if key not in pred_set and len(missed_examples) < 25:
            missed_examples.append(
                {
                    "seeded_error_type": et,
                    "transaction_id": row["transaction_id"],
                    "settlement_id": row["settlement_id"],
                    "original_reference": row["original_reference"],
                    "modified_reference": row["modified_reference"],
                    "expected_amount": row["expected_amount"],
                    "actual_amount": row["actual_amount"],
                    "description": row["description"],
                }
            )

    overall_prec = total_tp / (total_tp + total_fp) if (total_tp + total_fp) > 0 else 0.0
    overall_rec = total_tp / (total_tp + total_fn) if (total_tp + total_fn) > 0 else 0.0
    overall_f1 = (
        2 * overall_prec * overall_rec / (overall_prec + overall_rec)
        if (overall_prec + overall_rec) > 0
        else 0.0
    )

    metrics_df = pd.DataFrame(metrics_rows)
    metrics_csv = rdir / "error_metrics.csv"
    metrics_df.to_csv(metrics_csv, index=False)

    eval_summary = {
        "evaluated_at": datetime.now().isoformat(timespec="seconds"),
        "total_seeded_errors": total_seeded,
        "total_correctly_detected": total_tp,
        "total_missed_errors": total_fn,
        "total_false_positives": total_fp,
        "false_matches_count": len(false_matches),
        "overall_precision": round(overall_prec, 4),
        "overall_recall": round(overall_rec, 4),
        "overall_f1_score": round(overall_f1, 4),
        "per_error_metrics": metrics_rows,
        "false_matches_sample": false_matches[:15],
        "missed_errors_sample": missed_examples,
    }
    eval_json = rdir / "evaluation_details.json"
    eval_json.write_text(json.dumps(eval_summary, indent=2), encoding="utf-8")

    return eval_summary
