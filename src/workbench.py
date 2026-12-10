"""Exception Workbench backend for viewing, resolving, and auditing exceptions."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from src.database import DB_PATH, get_connection


def list_exceptions(
    db_path: Path | str = DB_PATH,
    exception_type: str | None = None,
    status: str | None = None,
    detection_date: str | None = None,
    transaction_id_query: str | None = None,
    limit: int = 200,
) -> list[dict]:
    """Query exceptions with optional filters for dashboard and CLI."""
    clauses = ["1=1"]
    params: list = []

    if exception_type and exception_type != "ALL":
        clauses.append("exception_type = ?")
        params.append(exception_type)
    if status and status != "ALL":
        clauses.append("exception_status = ?")
        params.append(status)
    if detection_date and detection_date != "ALL":
        clauses.append("detection_date = ?")
        params.append(detection_date)
    if transaction_id_query and transaction_id_query.strip():
        q = f"%{transaction_id_query.strip()}%"
        clauses.append("(transaction_id LIKE ? OR settlement_id LIKE ? OR exception_id LIKE ?)")
        params.extend([q, q, q])

    where_sql = " AND ".join(clauses)
    sql = f"""
        SELECT *
        FROM exceptions
        WHERE {where_sql}
        ORDER BY
            CASE exception_status WHEN 'OPEN' THEN 0 WHEN 'IN_REVIEW' THEN 1 ELSE 2 END,
            amount_at_risk DESC,
            detection_date DESC,
            exception_id ASC
        LIMIT ?
    """
    params.append(limit)

    with get_connection(db_path) as conn:
        return [dict(r) for r in conn.execute(sql, params).fetchall()]


def get_exception_details(exception_id: str, db_path: Path | str = DB_PATH) -> dict | None:
    """Return exception record joined with ledger, settlement, match metadata, and full history."""
    with get_connection(db_path) as conn:
        exc = conn.execute("SELECT * FROM exceptions WHERE exception_id = ?", (exception_id,)).fetchone()
        if not exc:
            return None
        exc_dict = dict(exc)

        ledger = None
        if exc_dict["transaction_id"]:
            row = conn.execute(
                "SELECT * FROM ledger_transactions WHERE transaction_id = ?",
                (exc_dict["transaction_id"],),
            ).fetchone()
            ledger = dict(row) if row else None

        settlement = None
        if exc_dict["settlement_id"]:
            row = conn.execute(
                "SELECT * FROM settlement_transactions WHERE settlement_id = ?",
                (exc_dict["settlement_id"],),
            ).fetchone()
            settlement = dict(row) if row else None

        match_info = None
        if exc_dict["transaction_id"] and exc_dict["settlement_id"]:
            row = conn.execute(
                "SELECT * FROM matched_transactions WHERE transaction_id = ? AND settlement_id = ?",
                (exc_dict["transaction_id"], exc_dict["settlement_id"]),
            ).fetchone()
            match_info = dict(row) if row else None

        history = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM exception_history WHERE exception_id = ? ORDER BY history_id ASC",
                (exception_id,),
            ).fetchall()
        ]

    return {
        "exception": exc_dict,
        "ledger": ledger,
        "settlement": settlement,
        "match_info": match_info,
        "history": history,
    }


def resolve_exception(
    exception_id: str,
    resolution_reason: str,
    resolved_by: str = "Ops Analyst",
    user_comment: str = "",
    new_status: str = "RESOLVED",
    db_path: Path | str = DB_PATH,
) -> dict:
    """Mark an exception RESOLVED (or IN_REVIEW / OPEN) and append an immutable audit history entry."""
    reason_clean = (resolution_reason or "").strip()
    if not reason_clean:
        raise ValueError("A resolution reason is required.")
    actor_clean = (resolved_by or "").strip() or "Ops Analyst"
    comment_clean = (user_comment or "").strip()
    if new_status not in ("OPEN", "IN_REVIEW", "RESOLVED"):
        raise ValueError(f"Invalid status: {new_status}")

    now_iso = datetime.now().isoformat(timespec="seconds")

    with get_connection(db_path) as conn:
        current = conn.execute(
            "SELECT exception_id, exception_status FROM exceptions WHERE exception_id = ?",
            (exception_id,),
        ).fetchone()
        if not current:
            raise LookupError(f"Exception not found: {exception_id}")

        old_status = current["exception_status"]
        hist_count = conn.execute(
            "SELECT COUNT(*) FROM exception_history WHERE exception_id = ?",
            (exception_id,),
        ).fetchone()[0]
        event_key = f"{new_status}:{exception_id}:{hist_count + 1}"

        resolved_at = now_iso if new_status == "RESOLVED" else None
        conn.execute(
            """
            UPDATE exceptions
            SET exception_status = ?,
                resolution_reason = ?,
                resolved_by = ?,
                resolved_at = ?,
                user_comment = ?,
                updated_at = ?
            WHERE exception_id = ?
            """,
            (new_status, reason_clean, actor_clean, resolved_at, comment_clean, now_iso, exception_id),
        )
        conn.execute(
            """
            INSERT INTO exception_history
                (event_key, exception_id, action, old_status, new_status, actor, reason, comment, changed_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                event_key,
                exception_id,
                "RESOLVED" if new_status == "RESOLVED" else "STATUS_UPDATED",
                old_status,
                new_status,
                actor_clean,
                reason_clean,
                comment_clean,
                now_iso,
            ),
        )
        conn.commit()

    return get_exception_details(exception_id, db_path)
