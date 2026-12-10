"""Exception classification and idempotent exception/history persistence."""

from __future__ import annotations

import hashlib
from datetime import datetime
from pathlib import Path

from src.database import get_connection
from src.matcher import MatcherConfig, within_amount_tolerance

EXCEPTION_TYPES = (
    "MISSING_SETTLEMENT",
    "DUPLICATE_SETTLEMENT",
    "AMOUNT_MISMATCH",
    "LATE_SETTLEMENT",
    "REFERENCE_MISMATCH",
    "UNMATCHED_UNKNOWN",
)


def _make_exception_id(exc_key: str) -> str:
    digest = hashlib.sha256(exc_key.encode("utf-8")).hexdigest()[:12].upper()
    return f"EXC-{digest}"


def classify_and_store_exceptions(
    db_path: Path | str,
    matching_result: dict,
    cfg: MatcherConfig = MatcherConfig(),
) -> dict:
    """Classify all unmatched or anomalous transactions and persist exceptions + history idempotently."""
    now_iso = datetime.now().isoformat(timespec="seconds")

    with get_connection(db_path) as conn:
        ledgers = {
            r["transaction_id"]: dict(r)
            for r in conn.execute("SELECT * FROM ledger_transactions").fetchall()
        }
        settlements = {
            r["settlement_id"]: dict(r)
            for r in conn.execute("SELECT * FROM settlement_transactions").fetchall()
        }

    ambiguous_notes = {
        item["settlement_id"]: item["reason"]
        for item in matching_result.get("ambiguous_settlements", [])
    }

    exception_rows: list[dict] = []
    history_rows: list[dict] = []

    def add_exception(
        exc_type: str,
        transaction_id: str | None,
        settlement_id: str | None,
        expected_amount: float,
        actual_amount: float,
        amount_at_risk: float,
        detection_date: str,
        reason: str,
    ) -> None:
        exc_key = f"{exc_type}:{transaction_id or 'NONE'}:{settlement_id or 'NONE'}"
        exc_id = _make_exception_id(exc_key)
        diff = round(expected_amount - actual_amount, 2)
        exception_rows.append(
            {
                "exception_id": exc_id,
                "exception_key": exc_key,
                "transaction_id": transaction_id,
                "settlement_id": settlement_id,
                "exception_type": exc_type,
                "expected_amount": round(expected_amount, 2),
                "actual_amount": round(actual_amount, 2),
                "difference": diff,
                "amount_at_risk": round(amount_at_risk, 2),
                "detection_date": detection_date,
                "exception_status": "OPEN",
                "detection_reason": reason,
                "created_at": now_iso,
                "updated_at": now_iso,
            }
        )
        history_rows.append(
            {
                "event_key": f"CREATED:{exc_key}",
                "exception_id": exc_id,
                "action": "CREATED",
                "old_status": None,
                "new_status": "OPEN",
                "actor": "RECON_CLASSIFIER",
                "reason": reason,
                "comment": None,
                "changed_at": now_iso,
            }
        )

    # 1. Matched pairs that still carry anomalies (Reference, Amount, Late)
    for m in matching_result["match_records"]:
        tid = m["transaction_id"]
        sid = m["settlement_id"]
        l_row = ledgers[tid]
        s_row = settlements[sid]
        exp_amt = l_row["expected_amount"]
        act_amt = s_row["gross_amount"]
        ref_sim = m["reference_similarity"]
        date_diff = m["date_difference_days"]

        has_ref_mismatch = ref_sim < 100.0
        has_amt_mismatch = not within_amount_tolerance(exp_amt, act_amt, cfg)
        has_late = date_diff > 0

        if not (has_ref_mismatch or has_amt_mismatch or has_late):
            continue

        findings: list[str] = []
        if has_ref_mismatch:
            findings.append(
                f"Reference mismatch ({s_row['payment_reference']} vs {l_row['payment_reference']}, sim={ref_sim:.1f}%)"
            )
        if has_amt_mismatch:
            findings.append(
                f"Amount mismatch (expected INR {exp_amt:.2f}, settled gross INR {act_amt:.2f})"
            )
        if has_late:
            findings.append(
                f"Late settlement by {date_diff} day(s) ({s_row['settlement_date']} vs {l_row['transaction_date']})"
            )
        combined_reason = "; ".join(findings)

        # Primary classification priority preserves single crisp category while keeping all findings in reason
        if has_ref_mismatch:
            add_exception(
                "REFERENCE_MISMATCH",
                tid,
                sid,
                exp_amt,
                act_amt,
                exp_amt,
                s_row["settlement_date"],
                combined_reason,
            )
        elif has_amt_mismatch:
            add_exception(
                "AMOUNT_MISMATCH",
                tid,
                sid,
                exp_amt,
                act_amt,
                abs(exp_amt - act_amt),
                s_row["settlement_date"],
                combined_reason,
            )
        elif has_late:
            add_exception(
                "LATE_SETTLEMENT",
                tid,
                sid,
                exp_amt,
                act_amt,
                exp_amt,
                s_row["settlement_date"],
                combined_reason,
            )

    # 2. Duplicate settlements detected during matching
    for dup in matching_result["duplicate_settlements"]:
        add_exception(
            "DUPLICATE_SETTLEMENT",
            dup["transaction_id"],
            dup["settlement_id"],
            dup["expected_amount"],
            dup["actual_amount"],
            dup["actual_amount"],
            dup["detection_date"],
            dup["reason"],
        )

    # 3. Unmatched ledger transactions -> MISSING_SETTLEMENT
    for l_row in matching_result["unmatched_ledgers"]:
        add_exception(
            "MISSING_SETTLEMENT",
            l_row["transaction_id"],
            None,
            l_row["expected_amount"],
            0.0,
            l_row["expected_amount"],
            l_row["transaction_date"],
            f"No settlement received for {l_row['payment_reference']} (INR {l_row['expected_amount']:.2f}).",
        )

    # 4. Unmatched settlement credits -> UNMATCHED_UNKNOWN
    for s_row in matching_result["unmatched_settlements"]:
        sid = s_row["settlement_id"]
        note = ambiguous_notes.get(sid)
        reason = note or (
            f"Settlement {sid} ({s_row['payment_reference']}, INR {s_row['gross_amount']:.2f}) "
            f"could not be linked to any expected ledger transaction."
        )
        add_exception(
            "UNMATCHED_UNKNOWN",
            None,
            sid,
            0.0,
            s_row["gross_amount"],
            s_row["gross_amount"],
            s_row["settlement_date"],
            reason,
        )

    with get_connection(db_path) as conn:
        before_exc = conn.execute("SELECT COUNT(*) FROM exceptions").fetchone()[0]
        before_hist = conn.execute("SELECT COUNT(*) FROM exception_history").fetchone()[0]

        conn.executemany(
            """
            INSERT OR IGNORE INTO exceptions
                (exception_id, exception_key, transaction_id, settlement_id, exception_type,
                 expected_amount, actual_amount, difference, amount_at_risk, detection_date,
                 exception_status, detection_reason, created_at, updated_at)
            VALUES (
                :exception_id, :exception_key, :transaction_id, :settlement_id, :exception_type,
                :expected_amount, :actual_amount, :difference, :amount_at_risk, :detection_date,
                :exception_status, :detection_reason, :created_at, :updated_at
            )
            """,
            exception_rows,
        )
        conn.executemany(
            """
            INSERT OR IGNORE INTO exception_history
                (event_key, exception_id, action, old_status, new_status, actor, reason, comment, changed_at)
            VALUES (
                :event_key, :exception_id, :action, :old_status, :new_status, :actor, :reason, :comment, :changed_at
            )
            """,
            history_rows,
        )
        conn.commit()

        after_exc = conn.execute("SELECT COUNT(*) FROM exceptions").fetchone()[0]
        after_hist = conn.execute("SELECT COUNT(*) FROM exception_history").fetchone()[0]

    by_type: dict[str, int] = {}
    for row in exception_rows:
        t = row["exception_type"]
        by_type[t] = by_type.get(t, 0) + 1

    return {
        "total_exceptions_classified": len(exception_rows),
        "newly_inserted_exceptions": after_exc - before_exc,
        "newly_inserted_history": after_hist - before_hist,
        "by_type": by_type,
    }
