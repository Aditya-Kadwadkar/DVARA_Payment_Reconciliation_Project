"""End-to-end daily reconciliation orchestrator."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import datetime
from pathlib import Path

from src.classifier import classify_and_store_exceptions
from src.database import DATA_DIR, DB_PATH, LOGS_DIR, REPORTS_DIR, get_connection, init_db
from src.ingestion import file_sha256, ingest_file
from src.matcher import MatcherConfig, run_two_pass_matching


def _get_recon_logger(log_dir: Path = LOGS_DIR) -> logging.Logger:
    log_dir.mkdir(parents=True, exist_ok=True)
    logger = logging.getLogger("recon.engine")
    if not logger.handlers:
        logger.setLevel(logging.INFO)
        fh = logging.FileHandler(log_dir / "reconciliation.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s | %(levelname)s | %(message)s"))
        logger.addHandler(fh)
    return logger


def compute_daily_reconciliation_stats(db_path: Path | str) -> dict:
    """Aggregate overall and per-day reconciliation totals without double-counting duplicates."""
    with get_connection(db_path) as conn:
        ledger_totals = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(expected_amount), 0.0) AS val FROM ledger_transactions"
        ).fetchone()
        settlement_totals = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(SUM(gross_amount), 0.0) AS val FROM settlement_transactions"
        ).fetchone()

        pass_counts = conn.execute(
            """
            SELECT match_pass, COUNT(*) AS cnt, COALESCE(SUM(l.expected_amount), 0.0) AS val
            FROM matched_transactions m
            JOIN ledger_transactions l ON m.transaction_id = l.transaction_id
            GROUP BY match_pass
            """
        ).fetchall()
        pass_map = {r["match_pass"]: {"cnt": r["cnt"], "val": round(r["val"], 2)} for r in pass_counts}

        exc_counts = conn.execute(
            """
            SELECT exception_type, COUNT(*) AS cnt, COALESCE(SUM(amount_at_risk), 0.0) AS risk
            FROM exceptions
            GROUP BY exception_type
            """
        ).fetchall()
        exc_map = {r["exception_type"]: {"cnt": r["cnt"], "risk": round(r["risk"], 2)} for r in exc_counts}

        # Deduplicate risk by (exception_type, transaction_id, settlement_id) implicitly via unique exceptions;
        # avoid double-counting primary matched principal alongside duplicate credits.
        total_risk = round(
            conn.execute("SELECT COALESCE(SUM(amount_at_risk), 0.0) FROM exceptions").fetchone()[0], 2
        )
        open_risk = round(
            conn.execute(
                "SELECT COALESCE(SUM(amount_at_risk), 0.0) FROM exceptions WHERE exception_status != 'RESOLVED'"
            ).fetchone()[0],
            2,
        )

        # Unmatched ledger value
        unmatched_ledger_row = conn.execute(
            """
            SELECT COUNT(*) AS cnt, COALESCE(SUM(l.expected_amount), 0.0) AS val
            FROM ledger_transactions l
            LEFT JOIN matched_transactions m ON l.transaction_id = m.transaction_id
            WHERE m.transaction_id IS NULL
            """
        ).fetchone()

        # Daily breakdown by ledger transaction_date
        dates = [
            r["transaction_date"]
            for r in conn.execute(
                "SELECT DISTINCT transaction_date FROM ledger_transactions ORDER BY transaction_date ASC"
            ).fetchall()
        ]

        daily_rows: list[dict] = []
        for d in dates:
            l_day = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(expected_amount), 0.0) AS val FROM ledger_transactions WHERE transaction_date = ?",
                (d,),
            ).fetchone()
            s_day = conn.execute(
                "SELECT COUNT(*) AS cnt, COALESCE(SUM(gross_amount), 0.0) AS val FROM settlement_transactions WHERE settlement_date = ?",
                (d,),
            ).fetchone()
            m_day = conn.execute(
                """
                SELECT m.match_pass, COUNT(*) AS cnt, COALESCE(SUM(l.expected_amount), 0.0) AS val
                FROM matched_transactions m
                JOIN ledger_transactions l ON m.transaction_id = l.transaction_id
                WHERE l.transaction_date = ?
                GROUP BY m.match_pass
                """,
                (d,),
            ).fetchall()
            m_day_map = {r["match_pass"]: {"cnt": r["cnt"], "val": round(r["val"], 2)} for r in m_day}

            e_day = conn.execute(
                """
                SELECT exception_type, COUNT(*) AS cnt, COALESCE(SUM(amount_at_risk), 0.0) AS risk
                FROM exceptions
                WHERE detection_date = ?
                GROUP BY exception_type
                """,
                (d,),
            ).fetchall()
            e_day_map = {r["exception_type"]: {"cnt": r["cnt"], "risk": round(r["risk"], 2)} for r in e_day}

            unmatched_day = conn.execute(
                """
                SELECT COUNT(*) AS cnt, COALESCE(SUM(l.expected_amount), 0.0) AS val
                FROM ledger_transactions l
                LEFT JOIN matched_transactions m ON l.transaction_id = m.transaction_id
                WHERE l.transaction_date = ? AND m.transaction_id IS NULL
                """,
                (d,),
            ).fetchone()

            exact_d = m_day_map.get("PASS_1_EXACT", {}).get("cnt", 0)
            fuzzy_d = m_day_map.get("PASS_2_FUZZY", {}).get("cnt", 0)
            matched_val_d = round(
                m_day_map.get("PASS_1_EXACT", {}).get("val", 0.0)
                + m_day_map.get("PASS_2_FUZZY", {}).get("val", 0.0),
                2,
            )
            day_risk = round(sum(v["risk"] for v in e_day_map.values()), 2)

            daily_rows.append(
                {
                    "report_date": d,
                    "total_expected_txns": l_day["cnt"],
                    "total_settlement_txns": s_day["cnt"],
                    "exact_matches": exact_d,
                    "fuzzy_matches": fuzzy_d,
                    "missing_settlements": e_day_map.get("MISSING_SETTLEMENT", {}).get("cnt", 0),
                    "duplicate_settlements": e_day_map.get("DUPLICATE_SETTLEMENT", {}).get("cnt", 0),
                    "amount_mismatches": e_day_map.get("AMOUNT_MISMATCH", {}).get("cnt", 0),
                    "late_settlements": e_day_map.get("LATE_SETTLEMENT", {}).get("cnt", 0),
                    "reference_mismatches": e_day_map.get("REFERENCE_MISMATCH", {}).get("cnt", 0),
                    "unmatched_transactions": unmatched_day["cnt"],
                    "total_expected_value": round(l_day["val"], 2),
                    "total_settled_value": round(s_day["val"], 2),
                    "total_matched_value": matched_val_d,
                    "total_unmatched_value": round(unmatched_day["val"], 2),
                    "money_value_at_risk": day_risk,
                }
            )

    exact_total = pass_map.get("PASS_1_EXACT", {}).get("cnt", 0)
    fuzzy_total = pass_map.get("PASS_2_FUZZY", {}).get("cnt", 0)
    matched_val_total = round(
        pass_map.get("PASS_1_EXACT", {}).get("val", 0.0)
        + pass_map.get("PASS_2_FUZZY", {}).get("val", 0.0),
        2,
    )

    overall = {
        "total_expected_transactions": ledger_totals["cnt"],
        "total_settlement_transactions": settlement_totals["cnt"],
        "exact_matches": exact_total,
        "fuzzy_matches": fuzzy_total,
        "total_matched_transactions": exact_total + fuzzy_total,
        "missing_settlements": exc_map.get("MISSING_SETTLEMENT", {}).get("cnt", 0),
        "duplicate_settlements": exc_map.get("DUPLICATE_SETTLEMENT", {}).get("cnt", 0),
        "amount_mismatches": exc_map.get("AMOUNT_MISMATCH", {}).get("cnt", 0),
        "late_settlements": exc_map.get("LATE_SETTLEMENT", {}).get("cnt", 0),
        "reference_mismatches": exc_map.get("REFERENCE_MISMATCH", {}).get("cnt", 0),
        "unmatched_unknown": exc_map.get("UNMATCHED_UNKNOWN", {}).get("cnt", 0),
        "unmatched_transactions": unmatched_ledger_row["cnt"],
        "total_expected_collection_value": round(ledger_totals["val"], 2),
        "total_settled_value": round(settlement_totals["val"], 2),
        "total_matched_value": matched_val_total,
        "total_unmatched_value": round(unmatched_ledger_row["val"], 2),
        "money_value_at_risk": total_risk,
        "open_money_value_at_risk": open_risk,
        "value_at_risk_by_type": {k: v["risk"] for k, v in sorted(exc_map.items())},
    }

    canonical_payload = json.dumps({"overall": overall, "daily": daily_rows}, sort_keys=True)
    result_hash = hashlib.sha256(canonical_payload.encode("utf-8")).hexdigest()

    return {
        "overall": overall,
        "daily": daily_rows,
        "result_hash": result_hash,
    }


def run_reconciliation_pipeline(
    ledger_csv: Path | str = DATA_DIR / "expected_ledger.csv",
    settlement_csv: Path | str = DATA_DIR / "bank_settlements.csv",
    db_path: Path | str = DB_PATH,
    reports_dir: Path | str = REPORTS_DIR,
    log_dir: Path | str = LOGS_DIR,
    cfg: MatcherConfig = MatcherConfig(),
) -> dict:
    """Execute full ingestion -> two-pass matching -> classification -> DB report persistence."""
    ledger_path = Path(ledger_csv)
    settlement_path = Path(settlement_csv)
    db_file = Path(db_path)
    init_db(db_file)
    logger = _get_recon_logger(Path(log_dir))

    ledger_hash = file_sha256(ledger_path)
    settlement_hash = file_sha256(settlement_path)
    started_at = datetime.now().isoformat(timespec="seconds")
    run_seed = f"{started_at}|{ledger_hash[:12]}|{settlement_hash[:12]}|{datetime.now().microsecond}"
    run_id = "RUN-" + hashlib.sha256(run_seed.encode("utf-8")).hexdigest()[:12].upper()

    with get_connection(db_file) as conn:
        conn.execute(
            """
            INSERT INTO reconciliation_runs
                (run_id, started_at, ledger_hash, settlement_hash, status)
            VALUES (?, ?, ?, ?, ?)
            """,
            (run_id, started_at, ledger_hash, settlement_hash, "RUNNING"),
        )
        conn.commit()

    logger.info("Starting reconciliation run %s", run_id)

    ledger_ingest = ingest_file(ledger_path, "ledger", run_id, db_file, Path(log_dir))
    settlement_ingest = ingest_file(settlement_path, "settlement", run_id, db_file, Path(log_dir))

    match_res = run_two_pass_matching(db_file, run_id, cfg)
    class_res = classify_and_store_exceptions(db_file, match_res, cfg)

    stats = compute_daily_reconciliation_stats(db_file)
    finished_at = datetime.now().isoformat(timespec="seconds")

    # Upsert daily reconciliation_reports idempotently (no duplicate dates on rerun)
    with get_connection(db_file) as conn:
        for d in stats["daily"]:
            conn.execute(
                """
                INSERT INTO reconciliation_reports (
                    report_date, run_id, total_expected_txns, total_settlement_txns,
                    exact_matches, fuzzy_matches, missing_settlements, duplicate_settlements,
                    amount_mismatches, late_settlements, reference_mismatches, unmatched_transactions,
                    total_expected_value, total_settled_value, total_matched_value,
                    total_unmatched_value, money_value_at_risk, report_json, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(report_date) DO UPDATE SET
                    run_id = excluded.run_id,
                    total_expected_txns = excluded.total_expected_txns,
                    total_settlement_txns = excluded.total_settlement_txns,
                    exact_matches = excluded.exact_matches,
                    fuzzy_matches = excluded.fuzzy_matches,
                    missing_settlements = excluded.missing_settlements,
                    duplicate_settlements = excluded.duplicate_settlements,
                    amount_mismatches = excluded.amount_mismatches,
                    late_settlements = excluded.late_settlements,
                    reference_mismatches = excluded.reference_mismatches,
                    unmatched_transactions = excluded.unmatched_transactions,
                    total_expected_value = excluded.total_expected_value,
                    total_settled_value = excluded.total_settled_value,
                    total_matched_value = excluded.total_matched_value,
                    total_unmatched_value = excluded.total_unmatched_value,
                    money_value_at_risk = excluded.money_value_at_risk,
                    report_json = excluded.report_json
                """,
                (
                    d["report_date"],
                    run_id,
                    d["total_expected_txns"],
                    d["total_settlement_txns"],
                    d["exact_matches"],
                    d["fuzzy_matches"],
                    d["missing_settlements"],
                    d["duplicate_settlements"],
                    d["amount_mismatches"],
                    d["late_settlements"],
                    d["reference_mismatches"],
                    d["unmatched_transactions"],
                    d["total_expected_value"],
                    d["total_settled_value"],
                    d["total_matched_value"],
                    d["total_unmatched_value"],
                    d["money_value_at_risk"],
                    json.dumps(d),
                    finished_at,
                ),
            )

        conn.execute(
            """
            UPDATE reconciliation_runs
            SET finished_at = ?, status = ?, metrics_json = ?, result_hash = ?
            WHERE run_id = ?
            """,
            (finished_at, "COMPLETED", json.dumps(stats["overall"]), stats["result_hash"], run_id),
        )
        conn.commit()

    from src.reporting import write_reconciliation_reports

    report_paths = write_reconciliation_reports(db_file, Path(reports_dir), stats)

    logger.info(
        "Completed %s | exact=%d | fuzzy=%d | exceptions=%d | var=INR %.2f | result_hash=%s",
        run_id,
        stats["overall"]["exact_matches"],
        stats["overall"]["fuzzy_matches"],
        class_res["total_exceptions_classified"],
        stats["overall"]["money_value_at_risk"],
        stats["result_hash"][:16],
    )

    return {
        "run_id": run_id,
        "ledger_ingestion": ledger_ingest,
        "settlement_ingestion": settlement_ingest,
        "matching": {
            "matched_count": match_res["matched_count"],
            "newly_inserted_matches": match_res["newly_inserted_matches"],
            "duplicates_detected": len(match_res["duplicate_settlements"]),
            "ambiguous_withheld": len(match_res["ambiguous_settlements"]),
        },
        "classification": class_res,
        "stats": stats,
        "report_paths": report_paths,
    }
