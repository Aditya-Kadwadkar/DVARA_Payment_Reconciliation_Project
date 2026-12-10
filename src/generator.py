"""Synthetic Indian payment dataset generator (ledger, messy settlements, answer key).

Generates at least 10,000 expected collection records across multiple days with
realistic INR amounts, payment rails, bank providers, MDR fees, formatting
variations, and deliberately seeded reconciliation anomalies.
"""

from __future__ import annotations

import random
from datetime import date, datetime, timedelta
from pathlib import Path

import pandas as pd
from faker import Faker

from src.database import DATA_DIR

PAYMENT_METHODS = ("UPI", "IMPS", "NEFT", "NACH")
METHOD_WEIGHTS = (0.56, 0.18, 0.14, 0.12)
PROVIDERS_BY_METHOD = {
    "UPI": ("AXIS_UPI", "HDFC_UPI", "RAZORPAY"),
    "IMPS": ("HDFC_BANK", "ICICI_BANK"),
    "NEFT": ("HDFC_BANK", "ICICI_BANK", "SBI_NEFT"),
    "NACH": ("NPCI_NACH", "AXIS_NACH"),
}

COMMON_EMI_AMOUNTS = (500.0, 1000.0, 1250.0, 1500.0, 2000.0, 2500.0, 3500.0, 5000.0)

DATE_FORMATS = (
    "%Y-%m-%d",
    "%Y-%m-%d",
    "%d/%m/%Y",
    "%d-%b-%Y",
    "%m-%d-%Y",
    "%Y/%m/%d",
)


def _format_messy_date(d: date, rng: random.Random) -> str:
    fmt = rng.choice(DATE_FORMATS)
    return d.strftime(fmt)


def _add_ref_whitespace(ref: str, rng: random.Random) -> str:
    roll = rng.random()
    if roll < 0.12:
        return f"  {ref} "
    if roll < 0.20:
        return f" {ref}\t"
    if roll < 0.26:
        return f"{ref[:4]}  {ref[4:]}"
    return ref


def _compute_fee(gross: float, method: str, rng: random.Random) -> float:
    if method == "UPI" and gross <= 2000.0 and rng.random() < 0.65:
        return 0.0
    rate = rng.uniform(0.004, 0.015)
    fee = min(25.0, max(1.50, round(gross * rate, 2)))
    if fee >= gross:
        return 0.0
    return fee


def _corrupt_reference(ref: str, rng: random.Random, hard_case: bool = False) -> tuple[str, str]:
    if hard_case:
        # Short truncation or heavy edit that challenges fuzzy similarity
        if rng.random() < 0.5:
            return ref[:8], "severe_truncation_8chars"
        chars = list(ref)
        for pos in rng.sample(range(3, len(chars)), k=min(4, len(chars) - 3)):
            chars[pos] = rng.choice("XYZ987")
        return "".join(chars), "multi_char_corruption"

    mode = rng.choice(("swap", "replace", "truncate", "drop_char"))
    if mode == "swap" and len(ref) >= 10:
        idx = rng.randint(5, len(ref) - 2)
        chars = list(ref)
        chars[idx], chars[idx + 1] = chars[idx + 1], chars[idx]
        if "".join(chars) == ref:
            chars[idx] = "9" if chars[idx] != "9" else "7"
        return "".join(chars), "adjacent_char_swap"
    if mode == "replace":
        idx = rng.randint(4, len(ref) - 1)
        chars = list(ref)
        chars[idx] = rng.choice([c for c in "0123456789ABCDEF" if c != chars[idx]])
        return "".join(chars), "single_char_typo"
    if mode == "truncate":
        cut = rng.randint(2, 3)
        return ref[:-cut], f"truncated_last_{cut}_chars"
    # drop_char
    idx = rng.randint(4, len(ref) - 2)
    return ref[:idx] + ref[idx + 1 :], "dropped_character"


def generate_datasets(
    num_transactions: int = 10500,
    seed: int = 42,
    start_date_str: str = "2026-12-01",
    num_days: int = 5,
    output_dir: Path | str = DATA_DIR,
) -> dict:
    """Generate expected_ledger.csv, bank_settlements.csv, and answer_key.csv."""
    if num_transactions < 10000:
        raise ValueError("num_transactions must be at least 10,000")

    rng = random.Random(seed)
    fake = Faker("en_IN")
    fake.seed_instance(seed)

    out_path = Path(output_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    start_date = date.fromisoformat(start_date_str)
    dates = [start_date + timedelta(days=i) for i in range(num_days)]

    # Seeded category counts (summing to num_transactions)
    n_missing = 220
    n_duplicate = 140
    n_amount_mismatch = 180
    n_late = 170
    n_ref_mismatch = 170
    n_clean = num_transactions - (n_missing + n_duplicate + n_amount_mismatch + n_late + n_ref_mismatch)

    categories = (
        ["CLEAN"] * n_clean
        + ["MISSING_SETTLEMENT"] * n_missing
        + ["DUPLICATE_SETTLEMENT"] * n_duplicate
        + ["AMOUNT_MISMATCH"] * n_amount_mismatch
        + ["LATE_SETTLEMENT"] * n_late
        + ["REFERENCE_MISMATCH"] * n_ref_mismatch
    )
    rng.shuffle(categories)

    # Pre-generate realistic Indian customer pool
    customers = [f"CUST{10000 + i}" for i in range(2500)]

    ledger_rows: list[dict] = []
    settlement_rows: list[dict] = []
    answer_rows: list[dict] = []

    stl_counter = 1
    hard_ref_seeded = 0
    subtle_amt_seeded = 0

    def next_settlement_id(d: date) -> str:
        nonlocal stl_counter
        sid = f"STL{d.strftime('%Y%m%d')}{stl_counter:06d}"
        stl_counter += 1
        return sid

    for idx, category in enumerate(categories, start=1):
        txn_date = dates[(idx - 1) % num_days]
        method = rng.choices(PAYMENT_METHODS, weights=METHOD_WEIGHTS, k=1)[0]
        prefix = {"UPI": "UPI", "IMPS": "IMP", "NEFT": "NEF", "NACH": "NAC"}[method]
        txn_id = f"TXN{txn_date.strftime('%Y%m%d')}{idx:05d}"
        ref = f"{prefix}{txn_date.strftime('%y%m%d')}{idx:06d}{rng.randint(10, 99)}"
        customer_id = rng.choice(customers)
        provider = rng.choice(PROVIDERS_BY_METHOD[method])

        if rng.random() < 0.42:
            expected_amt = rng.choice(COMMON_EMI_AMOUNTS)
        else:
            expected_amt = round(rng.uniform(250.0, 24000.0), 2)

        ledger_rows.append(
            {
                "transaction_id": txn_id,
                "payment_reference": ref,
                "customer_id": customer_id,
                "transaction_date": txn_date.isoformat(),
                "expected_amount": f"{expected_amt:.2f}",
                "payment_method": method,
                "payment_status": "CAPTURED",
            }
        )

        if category == "CLEAN":
            fee = _compute_fee(expected_amt, method, rng)
            net_amt = round(expected_amt - fee, 2)
            sid = next_settlement_id(txn_date)
            settlement_rows.append(
                {
                    "settlement_id": sid,
                    "payment_reference": _add_ref_whitespace(ref, rng),
                    "settlement_date": _format_messy_date(txn_date, rng),
                    "settlement_amount": f"{net_amt:.2f}",
                    "transaction_fee": f"{fee:.2f}",
                    "provider": provider,
                    "settlement_status": "SETTLED",
                }
            )

        elif category == "MISSING_SETTLEMENT":
            answer_rows.append(
                {
                    "transaction_id": txn_id,
                    "settlement_id": "",
                    "seeded_error_type": "MISSING_SETTLEMENT",
                    "original_reference": ref,
                    "modified_reference": "",
                    "expected_amount": f"{expected_amt:.2f}",
                    "actual_amount": "0.00",
                    "description": "Expected ledger collection omitted from bank settlement file.",
                }
            )

        elif category == "DUPLICATE_SETTLEMENT":
            fee = _compute_fee(expected_amt, method, rng)
            net_amt = round(expected_amt - fee, 2)
            sid1 = next_settlement_id(txn_date)
            settlement_rows.append(
                {
                    "settlement_id": sid1,
                    "payment_reference": _add_ref_whitespace(ref, rng),
                    "settlement_date": _format_messy_date(txn_date, rng),
                    "settlement_amount": f"{net_amt:.2f}",
                    "transaction_fee": f"{fee:.2f}",
                    "provider": provider,
                    "settlement_status": "SETTLED",
                }
            )
            sid2 = next_settlement_id(txn_date)
            dup_date = txn_date if rng.random() < 0.75 else txn_date + timedelta(days=1)
            settlement_rows.append(
                {
                    "settlement_id": sid2,
                    "payment_reference": _add_ref_whitespace(ref, rng),
                    "settlement_date": _format_messy_date(dup_date, rng),
                    "settlement_amount": f"{net_amt:.2f}",
                    "transaction_fee": f"{fee:.2f}",
                    "provider": provider,
                    "settlement_status": "SETTLED",
                }
            )
            answer_rows.append(
                {
                    "transaction_id": txn_id,
                    "settlement_id": sid2,
                    "seeded_error_type": "DUPLICATE_SETTLEMENT",
                    "original_reference": ref,
                    "modified_reference": ref,
                    "expected_amount": f"{expected_amt:.2f}",
                    "actual_amount": f"{expected_amt:.2f}",
                    "description": f"Duplicate credit row {sid2} alongside primary settlement {sid1}.",
                }
            )

        elif category == "AMOUNT_MISMATCH":
            fee = _compute_fee(expected_amt, method, rng)
            if subtle_amt_seeded < 12 and expected_amt >= 1000.0:
                # Subtle short-payment inside the Rs 1 / 0.5% fuzzy tolerance edge
                subtle_amt_seeded += 1
                delta = round(min(4.0, expected_amt * rng.uniform(0.002, 0.004)), 2)
                wrong_gross = round(expected_amt - delta, 2)
                desc = "Subtle short-settlement within 0.5% tolerance edge."
            elif rng.random() < 0.75:
                delta = round(max(25.0, expected_amt * rng.uniform(0.04, 0.35)), 2)
                wrong_gross = round(max(10.0, expected_amt - delta), 2)
                desc = f"Short-settled gross amount by INR {expected_amt - wrong_gross:.2f}."
            else:
                delta = round(max(30.0, expected_amt * rng.uniform(0.04, 0.25)), 2)
                wrong_gross = round(expected_amt + delta, 2)
                desc = f"Over-settled gross amount by INR {wrong_gross - expected_amt:.2f}."

            net_amt = round(max(1.0, wrong_gross - fee), 2)
            actual_gross = round(net_amt + fee, 2)
            sid = next_settlement_id(txn_date)
            settlement_rows.append(
                {
                    "settlement_id": sid,
                    "payment_reference": _add_ref_whitespace(ref, rng),
                    "settlement_date": _format_messy_date(txn_date, rng),
                    "settlement_amount": f"{net_amt:.2f}",
                    "transaction_fee": f"{fee:.2f}",
                    "provider": provider,
                    "settlement_status": "SETTLED",
                }
            )
            answer_rows.append(
                {
                    "transaction_id": txn_id,
                    "settlement_id": sid,
                    "seeded_error_type": "AMOUNT_MISMATCH",
                    "original_reference": ref,
                    "modified_reference": ref,
                    "expected_amount": f"{expected_amt:.2f}",
                    "actual_amount": f"{actual_gross:.2f}",
                    "description": desc,
                }
            )

        elif category == "LATE_SETTLEMENT":
            delay = 1 if rng.random() < 0.85 else 2
            s_date = txn_date + timedelta(days=delay)
            fee = _compute_fee(expected_amt, method, rng)
            net_amt = round(expected_amt - fee, 2)
            sid = next_settlement_id(s_date)
            settlement_rows.append(
                {
                    "settlement_id": sid,
                    "payment_reference": _add_ref_whitespace(ref, rng),
                    "settlement_date": _format_messy_date(s_date, rng),
                    "settlement_amount": f"{net_amt:.2f}",
                    "transaction_fee": f"{fee:.2f}",
                    "provider": provider,
                    "settlement_status": "SETTLED",
                }
            )
            answer_rows.append(
                {
                    "transaction_id": txn_id,
                    "settlement_id": sid,
                    "seeded_error_type": "LATE_SETTLEMENT",
                    "original_reference": ref,
                    "modified_reference": ref,
                    "expected_amount": f"{expected_amt:.2f}",
                    "actual_amount": f"{expected_amt:.2f}",
                    "description": f"Settlement received T+{delay} day(s) after transaction date.",
                }
            )

        elif category == "REFERENCE_MISMATCH":
            is_hard = hard_ref_seeded < 10 and expected_amt in COMMON_EMI_AMOUNTS
            if is_hard:
                hard_ref_seeded += 1
            bad_ref, subtype = _corrupt_reference(ref, rng, hard_case=is_hard)
            fee = _compute_fee(expected_amt, method, rng)
            net_amt = round(expected_amt - fee, 2)
            sid = next_settlement_id(txn_date)
            settlement_rows.append(
                {
                    "settlement_id": sid,
                    "payment_reference": _add_ref_whitespace(bad_ref, rng),
                    "settlement_date": _format_messy_date(txn_date, rng),
                    "settlement_amount": f"{net_amt:.2f}",
                    "transaction_fee": f"{fee:.2f}",
                    "provider": provider,
                    "settlement_status": "SETTLED",
                }
            )
            answer_rows.append(
                {
                    "transaction_id": txn_id,
                    "settlement_id": sid,
                    "seeded_error_type": "REFERENCE_MISMATCH",
                    "original_reference": ref,
                    "modified_reference": bad_ref,
                    "expected_amount": f"{expected_amt:.2f}",
                    "actual_amount": f"{expected_amt:.2f}",
                    "description": f"Reference altered ({subtype}): {ref} -> {bad_ref}.",
                }
            )

    # Orphan bank credits (no corresponding ledger transaction -> UNMATCHED_UNKNOWN)
    for k in range(1, 21):
        d = rng.choice(dates)
        sid = next_settlement_id(d)
        orphan_ref = f"UNALLOC{d.strftime('%y%m%d')}{k:05d}"
        amt = round(rng.uniform(300.0, 10000.0), 2)
        settlement_rows.append(
            {
                "settlement_id": sid,
                "payment_reference": orphan_ref,
                "settlement_date": _format_messy_date(d, rng),
                "settlement_amount": f"{amt:.2f}",
                "transaction_fee": "0.00",
                "provider": "HDFC_BANK",
                "settlement_status": "SETTLED",
            }
        )
        answer_rows.append(
            {
                "transaction_id": "",
                "settlement_id": sid,
                "seeded_error_type": "UNMATCHED_UNKNOWN",
                "original_reference": "",
                "modified_reference": orphan_ref,
                "expected_amount": "0.00",
                "actual_amount": f"{amt:.2f}",
                "description": "Orphan settlement credit absent from expected ledger.",
            }
        )

    # Inject a small batch of malformed rows into bank_settlements.csv for ingestion testing
    malformed_specs = [
        ("missing_reference", {"payment_reference": "   ", "settlement_amount": "1500.00", "transaction_fee": "0.00", "settlement_date": dates[0].isoformat()}),
        ("non_numeric_amount", {"payment_reference": "BADAMT261201001", "settlement_amount": "INVALID", "transaction_fee": "0.00", "settlement_date": dates[0].isoformat()}),
        ("negative_amount", {"payment_reference": "NEGAMT261201002", "settlement_amount": "-250.00", "transaction_fee": "0.00", "settlement_date": dates[0].isoformat()}),
        ("invalid_date", {"payment_reference": "BADDATE261201003", "settlement_amount": "850.00", "transaction_fee": "0.00", "settlement_date": "99-99-2026"}),
        ("missing_settlement_id", {"payment_reference": "NOID261201004", "settlement_amount": "900.00", "transaction_fee": "0.00", "settlement_date": dates[1].isoformat()}),
    ]
    for m_idx in range(15):
        reason, fields = malformed_specs[m_idx % len(malformed_specs)]
        sid = "" if reason == "missing_settlement_id" else next_settlement_id(dates[0])
        settlement_rows.append(
            {
                "settlement_id": sid,
                "payment_reference": fields["payment_reference"] + (f"_{m_idx}" if fields["payment_reference"].strip() else ""),
                "settlement_date": fields["settlement_date"],
                "settlement_amount": fields["settlement_amount"],
                "transaction_fee": fields["transaction_fee"],
                "provider": "AXIS_UPI",
                "settlement_status": "SETTLED",
            }
        )

    # Shuffle settlement rows so row order does not correlate with ledger order
    rng.shuffle(settlement_rows)

    ledger_df = pd.DataFrame(ledger_rows)
    settlement_df = pd.DataFrame(settlement_rows)
    answer_df = pd.DataFrame(answer_rows)

    ledger_path = out_path / "expected_ledger.csv"
    settlement_path = out_path / "bank_settlements.csv"
    answer_path = out_path / "answer_key.csv"

    ledger_df.to_csv(ledger_path, index=False)
    settlement_df.to_csv(settlement_path, index=False)
    answer_df.to_csv(answer_path, index=False)

    return {
        "ledger_file": str(ledger_path),
        "settlement_file": str(settlement_path),
        "answer_key_file": str(answer_path),
        "ledger_count": len(ledger_df),
        "settlement_count": len(settlement_df),
        "answer_key_count": len(answer_df),
        "seeded_breakdown": answer_df["seeded_error_type"].value_counts().to_dict(),
    }
