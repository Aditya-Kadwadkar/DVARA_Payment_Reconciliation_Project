"""Command-line entry point for dataset generation, reconciliation, and evaluation."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from src.database import DATA_DIR, DB_PATH, LOGS_DIR, REPORTS_DIR
from src.generator import generate_datasets
from src.reconciliation import run_reconciliation_pipeline
from src.reporting import evaluate_against_answer_key


def main() -> None:
    parser = argparse.ArgumentParser(description="Dvara Payment Reconciliation Engine CLI")
    parser.add_argument("--generate", action="store_true", help="Regenerate synthetic ledger, settlements, and answer key")
    parser.add_argument("--transactions", type=int, default=10500, help="Number of expected ledger rows (min 10000)")
    parser.add_argument("--seed", type=int, default=42, help="Random seed for dataset generation")
    parser.add_argument("--skip-eval", action="store_true", help="Skip post-pipeline answer-key evaluation")
    parser.add_argument("--verify-rerun", action="store_true", help="Run pipeline twice to verify idempotency")
    args = parser.parse_args()

    ledger_csv = DATA_DIR / "expected_ledger.csv"
    settlement_csv = DATA_DIR / "bank_settlements.csv"
    answer_csv = DATA_DIR / "answer_key.csv"

    if args.generate or not (ledger_csv.exists() and settlement_csv.exists()):
        gen_info = generate_datasets(num_transactions=args.transactions, seed=args.seed, output_dir=DATA_DIR)
        print("Generated dataset:", json.dumps(gen_info, indent=2))

    run1 = run_reconciliation_pipeline(
        ledger_csv=ledger_csv,
        settlement_csv=settlement_csv,
        db_path=DB_PATH,
        reports_dir=REPORTS_DIR,
        log_dir=LOGS_DIR,
    )
    print(f"Run 1 complete: {run1['run_id']} | hash={run1['stats']['result_hash'][:16]}")
    print("Overall stats:", json.dumps(run1["stats"]["overall"], indent=2))

    if args.verify_rerun:
        run2 = run_reconciliation_pipeline(
            ledger_csv=ledger_csv,
            settlement_csv=settlement_csv,
            db_path=DB_PATH,
            reports_dir=REPORTS_DIR,
            log_dir=LOGS_DIR,
        )
        same_hash = run1["stats"]["result_hash"] == run2["stats"]["result_hash"]
        print(
            f"Run 2 complete: {run2['run_id']} | hash={run2['stats']['result_hash'][:16]} | "
            f"identical_results={same_hash} | new_matches={run2['matching']['newly_inserted_matches']} | "
            f"new_exceptions={run2['classification']['newly_inserted_exceptions']}"
        )

    if not args.skip_eval and answer_csv.exists():
        eval_res = evaluate_against_answer_key(DB_PATH, answer_csv, REPORTS_DIR)
        print(
            f"Evaluation: Precision={eval_res['overall_precision']:.4f}, "
            f"Recall={eval_res['overall_recall']:.4f}, F1={eval_res['overall_f1_score']:.4f}, "
            f"FalseMatches={eval_res['false_matches_count']}"
        )


if __name__ == "__main__":
    main()
