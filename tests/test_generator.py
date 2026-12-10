"""Tests for synthetic dataset generator and answer key integrity."""

from __future__ import annotations

from pathlib import Path

import pandas as pd

from src.generator import generate_datasets


def test_generator_creates_10k_plus_and_all_error_types(tmp_path: Path) -> None:
    info = generate_datasets(num_transactions=10050, seed=42, output_dir=tmp_path)
    assert info["ledger_count"] == 10050
    assert info["settlement_count"] > 9500

    ledger_df = pd.read_csv(tmp_path / "expected_ledger.csv")
    stl_df = pd.read_csv(tmp_path / "bank_settlements.csv")
    ak_df = pd.read_csv(tmp_path / "answer_key.csv")

    assert list(ledger_df.columns) == [
        "transaction_id",
        "payment_reference",
        "customer_id",
        "transaction_date",
        "expected_amount",
        "payment_method",
        "payment_status",
    ]
    assert list(stl_df.columns) == [
        "settlement_id",
        "payment_reference",
        "settlement_date",
        "settlement_amount",
        "transaction_fee",
        "provider",
        "settlement_status",
    ]
    assert {
        "MISSING_SETTLEMENT",
        "DUPLICATE_SETTLEMENT",
        "AMOUNT_MISMATCH",
        "LATE_SETTLEMENT",
        "REFERENCE_MISMATCH",
    }.issubset(set(ak_df["seeded_error_type"].unique()))


def test_generator_is_reproducible_with_fixed_seed(tmp_path: Path) -> None:
    dir1 = tmp_path / "run1"
    dir2 = tmp_path / "run2"
    generate_datasets(num_transactions=10000, seed=99, output_dir=dir1)
    generate_datasets(num_transactions=10000, seed=99, output_dir=dir2)

    assert (dir1 / "expected_ledger.csv").read_text(encoding="utf-8") == (
        dir2 / "expected_ledger.csv"
    ).read_text(encoding="utf-8")
    assert (dir1 / "bank_settlements.csv").read_text(encoding="utf-8") == (
        dir2 / "bank_settlements.csv"
    ).read_text(encoding="utf-8")
