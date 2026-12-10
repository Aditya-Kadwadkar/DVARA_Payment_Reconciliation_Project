# Payment Reconciliation Engine — Project Write-Up

## 1. Overview

I built a two-pass payment reconciliation system in Python and SQLite to match daily collection ledgers against bank and UPI settlement files. On a generated 5-day dataset of 10,500 expected transactions (total value INR 82,804,688.78) and 10,455 bank settlement rows, the pipeline isolated 15 malformed CSV rows without crashing, matched 10,270 transactions, flagged 898 exceptions totaling INR 5,841,226.09 in money at risk, and exposed an interactive Streamlit workbench for resolving cases with audit history.

## 2. How the Matching Rules Were Chosen

I split matching into two passes so obvious matches do not get mixed up with fuzzy comparisons:

- **Pass 1 (Exact Match):** Strips leading, trailing, and stray internal spaces from `payment_reference`, converts to uppercase, and checks for an exact match against `expected_amount` using gross settlement (`settlement_amount + transaction_fee`). This resolved 9,930 transactions, including 170 T+1/T+2 late settlements that matched on reference and amount and were flagged based on the date difference.
- **Pass 2 (Fuzzy Match):** Runs only on leftover unmatched rows, grouped by a `[-1, +2]` day window so we do not compare every row against the whole ledger. A candidate pair is considered only if the amount is within `max(INR 1.00, 0.5% of expected_amount)` and RapidFuzz `fuzz.ratio` is at least `85%`, ranked by a weighted score (`0.55` reference similarity + `0.30` amount closeness + `0.15` date closeness). If two candidates on the same day and EMI amount (like INR 500 or INR 1,500) score within `0.015` of each other, the matcher leaves them unmatched instead of guessing.

## 3. Results Against the Answer Key

Evaluating the pipeline output against `data/answer_key.csv` (strictly after matching finished) gave **0 false matches**, overall **Precision = 0.9885**, **Recall = 0.9750**, and **F1 = 0.9817**:

| Error Type | Seeded | Predicted | True Positives | False Positives | Missed | Precision | Recall | F1 |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| `MISSING_SETTLEMENT` | 220 | 230 | 220 | 10 | 0 | 0.9565 | 1.0000 | 0.9778 |
| `DUPLICATE_SETTLEMENT` | 140 | 140 | 140 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| `AMOUNT_MISMATCH` | 180 | 168 | 168 | 0 | 12 | 1.0000 | 0.9333 | 0.9655 |
| `LATE_SETTLEMENT` | 170 | 170 | 170 | 0 | 0 | 1.0000 | 1.0000 | 1.0000 |
| `REFERENCE_MISMATCH` | 170 | 160 | 160 | 0 | 10 | 1.0000 | 0.9412 | 0.9697 |

Total money value at risk across the 5 days was **INR 5,841,226.09** (INR 1,763,371.11 missing, INR 1,284,072.11 reference mismatch, INR 1,260,702.75 late settlements, INR 1,200,722.60 duplicate excess credits, INR 219,588.13 amount discrepancies, and INR 112,769.39 orphan bank credits). Duplicate settlements count only the extra credit amount so the original payment is not double-counted.

## 4. What the Matcher Got Wrong, and Why

1. **10 severely truncated or corrupted references (missed `REFERENCE_MISMATCH`, 10 false-positive `MISSING_SETTLEMENT`):** For example, `TXN2026120400264` had its reference cut down to 8 characters (`IMP26120400026494` -> `IMP26120`), and `TXN2026120400964` had 4 characters altered (`NEF2Z12Y40009X4X5`). Those fell below the 85% RapidFuzz cutoff (~64%–77%). Because many customers pay identical EMI amounts like INR 500 or INR 1,250 on the same day, lowering the cutoff caused wrong pairings, so keeping the 85% rule kept false matches at 0 and pushed those 10 cases to manual review.
2. **12 small short-payments (missed `AMOUNT_MISMATCH`):** Twelve cases such as `TXN2026120500115` (expected INR 1,500.00 vs. settled gross INR 1,496.00) were short by INR 2.86–4.00, which fell inside the `0.5%` fuzzy tolerance in Pass 2A. Since the settlement file already reports `transaction_fee` in its own column, applying a 0.5% tolerance when the reference already matched 100% hid real short-payments.

## 5. How Reruns Are Made Safe

Running `run_pipeline.py` twice on the exact same CSVs inserts **0 new matches, 0 new exceptions, and 0 duplicate history rows**, and returns the same deterministic result hash (`ab1de4511d3ae3fb`):

- Every row gets a SHA-256 `row_hash` and is saved via `INSERT OR IGNORE` with `UNIQUE` constraints on `row_hash`, `transaction_id`, and `settlement_id`.
- Matches and exceptions use deterministic primary/unique keys (`{transaction_id}__{settlement_id}` and `{exception_type}:{transaction_id}:{settlement_id}`), so any exception already marked `RESOLVED` in the workbench keeps its resolution status, reason, and audit history untouched across reruns.
- Daily summary rows use `report_date` as primary key with idempotent upsert.

## 6. What I Would Do Differently With More Time

With more time, I would add **multi-day rolling settlement tracking** and **stricter fee-column rules**. Right now each run reconciles a static snapshot, so a `MISSING_SETTLEMENT` from Day 1 stays open until an analyst resolves it even if Day 2's bank file settles it late. Automatically closing prior-day missing items when a late settlement arrives—and disabling the 0.5% amount tolerance whenever an exact reference already has an explicit fee column—would eliminate both the manual overhead and the 12 missed short-payments.
