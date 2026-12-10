"""Two-pass payment reconciliation matcher using exact keys and RapidFuzz scoring."""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path

from rapidfuzz import fuzz

from src.database import get_connection


@dataclass(frozen=True)
class MatcherConfig:
    ref_similarity_threshold: float = 85.0
    max_date_tolerance_days: int = 2
    min_date_tolerance_days: int = -1
    amt_tolerance_flat: float = 1.0
    amt_tolerance_pct: float = 0.005  # 0.5%
    ambiguity_margin: float = 0.015
    low_confidence_cutoff: float = 0.90
    weight_ref: float = 0.55
    weight_amount: float = 0.30
    weight_date: float = 0.15


def within_amount_tolerance(expected: float, gross: float, cfg: MatcherConfig = MatcherConfig()) -> bool:
    tol = max(cfg.amt_tolerance_flat, expected * cfg.amt_tolerance_pct)
    return abs(expected - gross) <= tol + 1e-9


def compute_candidate_score(
    ref_sim: float,
    expected_amt: float,
    gross_amt: float,
    date_diff_days: int,
    cfg: MatcherConfig = MatcherConfig(),
) -> float:
    ref_norm = ref_sim / 100.0
    rel_amt_diff = abs(expected_amt - gross_amt) / max(expected_amt, 1.0)
    amt_score = max(0.0, 1.0 - min(rel_amt_diff / 0.10, 1.0))
    date_score = max(0.0, 1.0 - (abs(date_diff_days) * 0.25))
    return round(
        cfg.weight_ref * ref_norm + cfg.weight_amount * amt_score + cfg.weight_date * date_score,
        4,
    )


def run_two_pass_matching(
    db_path: Path | str,
    run_id: str,
    cfg: MatcherConfig = MatcherConfig(),
) -> dict:
    """Execute Pass 1 (exact) and Pass 2 (fuzzy) matching without accessing answer_key."""
    now_iso = datetime.now().isoformat(timespec="seconds")

    with get_connection(db_path) as conn:
        ledgers = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM ledger_transactions ORDER BY transaction_id ASC"
            ).fetchall()
        ]
        settlements = [
            dict(r)
            for r in conn.execute(
                "SELECT * FROM settlement_transactions ORDER BY settlement_id ASC"
            ).fetchall()
        ]

    ledger_by_id = {r["transaction_id"]: r for r in ledgers}
    settlement_by_id = {r["settlement_id"]: r for r in settlements}

    ledger_by_ref: dict[str, list[dict]] = defaultdict(list)
    for row in ledgers:
        ledger_by_ref[row["payment_reference_norm"]].append(row)

    matched_ledger_ids: set[str] = set()
    matched_settlement_ids: set[str] = set()
    duplicate_settlements: list[dict] = []
    matched_refs_to_ledger: dict[str, dict] = {}
    match_records: list[dict] = []

    def record_match(
        l_row: dict,
        s_row: dict,
        match_pass: str,
        match_status: str,
        ref_sim: float,
        amt_diff: float,
        date_diff: int,
        confidence: float,
        needs_review: bool,
    ) -> None:
        tid = l_row["transaction_id"]
        sid = s_row["settlement_id"]
        matched_ledger_ids.add(tid)
        matched_settlement_ids.add(sid)
        matched_refs_to_ledger[l_row["payment_reference_norm"]] = l_row
        match_records.append(
            {
                "match_id": f"{tid}__{sid}",
                "transaction_id": tid,
                "settlement_id": sid,
                "match_pass": match_pass,
                "match_status": match_status,
                "reference_similarity": round(ref_sim, 2),
                "amount_difference": round(amt_diff, 2),
                "date_difference_days": date_diff,
                "confidence_score": round(confidence, 4),
                "needs_review": 1 if needs_review else 0,
                "run_id": run_id,
                "matched_at": now_iso,
            }
        )

    # ------------------------------------------------------------------
    # PASS 1: Exact matching on normalized reference and gross amount
    # ------------------------------------------------------------------
    for s in settlements:
        ref = s["payment_reference_norm"]
        candidates = ledger_by_ref.get(ref)
        if not candidates:
            continue

        # Check if this reference is already settled -> duplicate settlement
        if ref in matched_refs_to_ledger:
            orig_l = matched_refs_to_ledger[ref]
            duplicate_settlements.append(
                {
                    "transaction_id": orig_l["transaction_id"],
                    "settlement_id": s["settlement_id"],
                    "expected_amount": orig_l["expected_amount"],
                    "actual_amount": s["gross_amount"],
                    "detection_date": s["settlement_date"],
                    "reason": (
                        f"Duplicate settlement {s['settlement_id']} for reference {ref} "
                        f"already matched to {orig_l['transaction_id']}."
                    ),
                }
            )
            matched_settlement_ids.add(s["settlement_id"])
            continue

        # Exact reference + exact gross amount match
        for l in candidates:
            if l["transaction_id"] in matched_ledger_ids:
                continue
            amt_diff = round(l["expected_amount"] - s["gross_amount"], 2)
            if abs(amt_diff) <= 0.01:
                l_date = date.fromisoformat(l["transaction_date"])
                s_date = date.fromisoformat(s["settlement_date"])
                date_diff = (s_date - l_date).days
                status = "MATCHED_LATE" if date_diff > 0 else "EXACT_MATCH"
                record_match(l, s, "PASS_1_EXACT", status, 100.0, 0.0, date_diff, 1.0, False)
                break

    # ------------------------------------------------------------------
    # PASS 2A: Exact reference with amount mismatch (link for classification)
    # ------------------------------------------------------------------
    for s in settlements:
        sid = s["settlement_id"]
        if sid in matched_settlement_ids:
            continue
        ref = s["payment_reference_norm"]
        if ref in matched_refs_to_ledger:
            orig_l = matched_refs_to_ledger[ref]
            duplicate_settlements.append(
                {
                    "transaction_id": orig_l["transaction_id"],
                    "settlement_id": sid,
                    "expected_amount": orig_l["expected_amount"],
                    "actual_amount": s["gross_amount"],
                    "detection_date": s["settlement_date"],
                    "reason": f"Duplicate settlement {sid} with same exact reference {ref}.",
                }
            )
            matched_settlement_ids.add(sid)
            continue

        unmatched_cands = [l for l in ledger_by_ref.get(ref, []) if l["transaction_id"] not in matched_ledger_ids]
        if unmatched_cands:
            l = unmatched_cands[0]
            l_date = date.fromisoformat(l["transaction_date"])
            s_date = date.fromisoformat(s["settlement_date"])
            date_diff = (s_date - l_date).days
            amt_diff = round(l["expected_amount"] - s["gross_amount"], 2)
            # Small discrepancy within tolerance is still treated as exact-ref fuzzy match;
            # larger discrepancies are linked with MATCHED_WITH_EXCEPTION so classifier flags AMOUNT_MISMATCH.
            is_tol = within_amount_tolerance(l["expected_amount"], s["gross_amount"], cfg)
            status = "FUZZY_MATCH" if (is_tol and date_diff <= 0) else "MATCHED_WITH_EXCEPTION"
            conf = compute_candidate_score(100.0, l["expected_amount"], s["gross_amount"], date_diff, cfg)
            record_match(
                l,
                s,
                "PASS_2_FUZZY",
                status,
                100.0,
                amt_diff,
                date_diff,
                conf,
                needs_review=(not is_tol or conf < cfg.low_confidence_cutoff),
            )

    # ------------------------------------------------------------------
    # PASS 2B: Fuzzy matching via RapidFuzz + date window + amount tolerance
    # ------------------------------------------------------------------
    rem_ledgers = [l for l in ledgers if l["transaction_id"] not in matched_ledger_ids]
    rem_settlements = [s for s in settlements if s["settlement_id"] not in matched_settlement_ids]

    # Block remaining ledgers by transaction_date to keep matching fast on 10k+ rows
    ledgers_by_date: dict[str, list[dict]] = defaultdict(list)
    for l in rem_ledgers:
        ledgers_by_date[l["transaction_date"]].append(l)

    candidate_proposals: list[tuple[float, float, str, str, float, int]] = []
    ambiguous_settlements: list[dict] = []

    for s in rem_settlements:
        s_date = date.fromisoformat(s["settlement_date"])
        s_ref = s["payment_reference_norm"]
        s_gross = s["gross_amount"]

        # Gather ledger candidates within [-1, +2] days of settlement_date
        local_cands: list[tuple[float, float, dict, int]] = []
        for delta in range(cfg.min_date_tolerance_days, cfg.max_date_tolerance_days + 1):
            # settlement_date - transaction_date = delta => transaction_date = settlement_date - delta
            from datetime import timedelta

            target_date = (s_date - timedelta(days=delta)).isoformat()
            for l in ledgers_by_date.get(target_date, ()):
                if not within_amount_tolerance(l["expected_amount"], s_gross, cfg):
                    continue
                ref_sim = float(fuzz.ratio(l["payment_reference_norm"], s_ref))
                if ref_sim < cfg.ref_similarity_threshold:
                    continue
                score = compute_candidate_score(ref_sim, l["expected_amount"], s_gross, delta, cfg)
                local_cands.append((score, ref_sim, l, delta))

        if not local_cands:
            continue

        local_cands.sort(key=lambda x: (x[0], x[1]), reverse=True)
        best_score, best_sim, best_l, best_delta = local_cands[0]

        # Do not auto-match ambiguous candidates where two ledger rows score nearly identically
        if len(local_cands) > 1:
            second_score = local_cands[1][0]
            if (best_score - second_score) < cfg.ambiguity_margin:
                ambiguous_settlements.append(
                    {
                        "settlement_id": s["settlement_id"],
                        "reason": (
                            f"Ambiguous fuzzy match ({len(local_cands)} candidates within "
                            f"{cfg.ambiguity_margin:.3f} score margin); withheld to prevent false match."
                        ),
                    }
                )
                continue

        candidate_proposals.append(
            (
                best_score,
                best_sim,
                best_l["transaction_id"],
                s["settlement_id"],
                round(best_l["expected_amount"] - s_gross, 2),
                best_delta,
            )
        )

    # Global 1-to-1 greedy assignment by highest confidence score
    candidate_proposals.sort(key=lambda x: (x[0], x[1], x[2]), reverse=True)
    for score, ref_sim, tid, sid, amt_diff, date_diff in candidate_proposals:
        if tid in matched_ledger_ids or sid in matched_settlement_ids:
            continue
        l_row = ledger_by_id[tid]
        s_row = settlement_by_id[sid]
        needs_review = score < cfg.low_confidence_cutoff or ref_sim < 92.0
        status = "LOW_CONFIDENCE_REVIEW" if needs_review else "FUZZY_MATCH"
        record_match(l_row, s_row, "PASS_2_FUZZY", status, ref_sim, amt_diff, date_diff, score, needs_review)

    # Persist matched_transactions idempotently
    with get_connection(db_path) as conn:
        before = conn.execute("SELECT COUNT(*) FROM matched_transactions").fetchone()[0]
        conn.executemany(
            """
            INSERT OR IGNORE INTO matched_transactions
                (match_id, transaction_id, settlement_id, match_pass, match_status,
                 reference_similarity, amount_difference, date_difference_days,
                 confidence_score, needs_review, run_id, matched_at)
            VALUES (
                :match_id, :transaction_id, :settlement_id, :match_pass, :match_status,
                :reference_similarity, :amount_difference, :date_difference_days,
                :confidence_score, :needs_review, :run_id, :matched_at
            )
            """,
            match_records,
        )
        conn.commit()
        after = conn.execute("SELECT COUNT(*) FROM matched_transactions").fetchone()[0]

    unmatched_ledgers = [l for l in ledgers if l["transaction_id"] not in matched_ledger_ids]
    unmatched_settlements = [s for s in settlements if s["settlement_id"] not in matched_settlement_ids]

    return {
        "total_ledger": len(ledgers),
        "total_settlement": len(settlements),
        "matched_count": len(match_records),
        "newly_inserted_matches": after - before,
        "match_records": match_records,
        "duplicate_settlements": duplicate_settlements,
        "unmatched_ledgers": unmatched_ledgers,
        "unmatched_settlements": unmatched_settlements,
        "ambiguous_settlements": ambiguous_settlements,
    }
