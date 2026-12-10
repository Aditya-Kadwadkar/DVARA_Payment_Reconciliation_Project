"""Streamlit Operations Console & Exception Workbench for Payment Reconciliation."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pandas as pd
import plotly.express as px
import plotly.graph_objects as go
import streamlit as st

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from src.classifier import EXCEPTION_TYPES
from src.database import DB_PATH, LOGS_DIR, REPORTS_DIR, get_connection
from src.reconciliation import compute_daily_reconciliation_stats
from src.workbench import get_exception_details, list_exceptions, resolve_exception

st.set_page_config(
    page_title="Payment Reconciliation Console",
    layout="wide",
    initial_sidebar_state="expanded",
)

# Force readable typography and clean light-mode tables/metrics
st.markdown(
    """
    <style>
    html, body, [class*="css"] {
        font-size: 16px;
        color: #111827;
    }
    .block-container {
        padding-top: 1.75rem;
        padding-bottom: 2.5rem;
        max-width: 1400px;
    }
    h1 {
        font-size: 2rem !important;
        font-weight: 700 !important;
        color: #111827 !important;
        margin-bottom: 0.25rem !important;
    }
    h2, h3 {
        font-size: 1.25rem !important;
        font-weight: 600 !important;
        color: #1F2937 !important;
    }
    div[data-testid="stMetric"] {
        background-color: #F9FAFB;
        border: 1px solid #D1D5DB;
        border-radius: 6px;
        padding: 0.9rem 1rem;
    }
    div[data-testid="stMetricLabel"] p {
        color: #374151 !important;
        font-size: 0.95rem !important;
        font-weight: 600 !important;
    }
    div[data-testid="stMetricValue"] {
        color: #111827 !important;
        font-size: 1.65rem !important;
        font-weight: 700 !important;
    }
    section[data-testid="stSidebar"] {
        background-color: #F3F4F6;
        border-right: 1px solid #E5E7EB;
    }
    section[data-testid="stSidebar"] * {
        font-size: 1rem !important;
    }
    .subtitle-text {
        color: #4B5563;
        font-size: 1rem;
        margin-bottom: 1.25rem;
    }
    .kpi-note {
        color: #4B5563;
        font-size: 0.88rem;
        margin-top: 0.25rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def fmt_inr(val: float | int) -> str:
    return f"₹{val:,.2f}"


@st.cache_data(ttl=15)
def load_overview_data() -> tuple[dict, pd.DataFrame]:
    stats = compute_daily_reconciliation_stats(DB_PATH)
    daily_df = pd.DataFrame(stats["daily"])
    return stats, daily_df


def load_eval_metrics() -> pd.DataFrame | None:
    path = REPORTS_DIR / "error_metrics.csv"
    if path.exists():
        return pd.read_csv(path)
    return None


def _style_plotly(fig: go.Figure, height: int = 360) -> go.Figure:
    fig.update_layout(
        template="plotly_white",
        height=height,
        font=dict(size=13, color="#1F2937"),
        paper_bgcolor="#FFFFFF",
        plot_bgcolor="#FFFFFF",
        margin=dict(t=24, b=32, l=16, r=16),
        legend=dict(font=dict(size=13, color="#1F2937")),
    )
    fig.update_xaxes(tickfont=dict(size=12, color="#374151"), title_font=dict(size=13, color="#1F2937"), gridcolor="#E5E7EB")
    fig.update_yaxes(tickfont=dict(size=12, color="#374151"), title_font=dict(size=13, color="#1F2937"), gridcolor="#E5E7EB")
    return fig


def render_sidebar() -> str:
    st.sidebar.markdown("### Payment Reconciliation")
    st.sidebar.caption("Collections & Settlement Ops")
    page = st.sidebar.radio(
        "Navigation",
        [
            "Dashboard Overview",
            "Transaction Explorer",
            "Exception Workbench",
            "Reconciliation Reports",
            "System Logs",
        ],
        label_visibility="collapsed",
    )
    st.sidebar.divider()
    with get_connection(DB_PATH) as conn:
        last_run = conn.execute(
            "SELECT run_id, finished_at, status FROM reconciliation_runs ORDER BY started_at DESC LIMIT 1"
        ).fetchone()
    if last_run:
        st.sidebar.write(f"**Last Run:** `{last_run['run_id']}`")
        st.sidebar.caption(f"Status: {last_run['status']}  \n{last_run['finished_at'] or 'running'}")
    return page


def render_overview() -> None:
    st.title("Reconciliation Overview")
    st.markdown(
        '<p class="subtitle-text">Expected ledger collections compared against bank/UPI settlements and open exposure.</p>',
        unsafe_allow_html=True,
    )

    stats, daily_df = load_overview_data()
    ov = stats["overall"]

    total_txns = ov["total_expected_transactions"]
    matched = ov["total_matched_transactions"]
    unmatched = ov["unmatched_transactions"]
    accuracy = (matched / total_txns * 100.0) if total_txns else 0.0

    with get_connection(DB_PATH) as conn:
        total_exc = conn.execute("SELECT COUNT(*) FROM exceptions").fetchone()[0]
        open_exc = conn.execute("SELECT COUNT(*) FROM exceptions WHERE exception_status != 'RESOLVED'").fetchone()[0]

    # Two clean rows of 3 KPI cards so numbers and labels have plenty of breathing room
    r1c1, r1c2, r1c3 = st.columns(3)
    with r1c1:
        st.metric("Total Expected Transactions", f"{total_txns:,}")
        st.markdown(f'<div class="kpi-note">Expected value: {fmt_inr(ov["total_expected_collection_value"])}</div>', unsafe_allow_html=True)
    with r1c2:
        st.metric("Successfully Matched", f"{matched:,}")
        st.markdown(f'<div class="kpi-note">Exact: {ov["exact_matches"]:,} &nbsp;|&nbsp; Fuzzy: {ov["fuzzy_matches"]:,}</div>', unsafe_allow_html=True)
    with r1c3:
        st.metric("Matching Accuracy", f"{accuracy:.2f}%")
        st.markdown(f'<div class="kpi-note">Matched value: {fmt_inr(ov["total_matched_value"])}</div>', unsafe_allow_html=True)

    st.write("")
    r2c1, r2c2, r2c3 = st.columns(3)
    with r2c1:
        st.metric("Unmatched Transactions", f"{unmatched:,}")
        st.markdown(f'<div class="kpi-note">Unmatched value: {fmt_inr(ov["total_unmatched_value"])}</div>', unsafe_allow_html=True)
    with r2c2:
        st.metric("Exceptions Detected", f"{total_exc:,}")
        st.markdown(f'<div class="kpi-note">Open: {open_exc:,} &nbsp;|&nbsp; Resolved: {total_exc - open_exc:,}</div>', unsafe_allow_html=True)
    with r2c3:
        st.metric("Total Money at Risk", fmt_inr(ov["money_value_at_risk"]))
        st.markdown(f'<div class="kpi-note">Open exposure: {fmt_inr(ov["open_money_value_at_risk"])}</div>', unsafe_allow_html=True)

    st.divider()
    col_left, col_right = st.columns(2)

    with col_left:
        st.subheader("Matched vs. Unmatched Transactions")
        match_chart_df = pd.DataFrame(
            {
                "Category": ["Exact Match (Pass 1)", "Fuzzy Match (Pass 2)", "Unmatched"],
                "Transactions": [ov["exact_matches"], ov["fuzzy_matches"], unmatched],
            }
        )
        fig_match = px.bar(
            match_chart_df,
            x="Category",
            y="Transactions",
            text="Transactions",
            color="Category",
            color_discrete_map={
                "Exact Match (Pass 1)": "#1E3A5F",
                "Fuzzy Match (Pass 2)": "#3B82F6",
                "Unmatched": "#B91C1C",
            },
        )
        fig_match.update_traces(texttemplate="%{text:,}", textposition="outside", textfont=dict(size=13, color="#111827"))
        fig_match.update_layout(showlegend=False, xaxis_title="", yaxis_title="Transaction Count")
        st.plotly_chart(_style_plotly(fig_match, height=360), width="stretch")

    with col_right:
        st.subheader("Exception Types Distribution")
        exc_dist = pd.DataFrame(
            [
                {"Exception Type": "MISSING_SETTLEMENT", "Count": ov["missing_settlements"]},
                {"Exception Type": "LATE_SETTLEMENT", "Count": ov["late_settlements"]},
                {"Exception Type": "AMOUNT_MISMATCH", "Count": ov["amount_mismatches"]},
                {"Exception Type": "REFERENCE_MISMATCH", "Count": ov["reference_mismatches"]},
                {"Exception Type": "DUPLICATE_SETTLEMENT", "Count": ov["duplicate_settlements"]},
                {"Exception Type": "UNMATCHED_UNKNOWN", "Count": ov["unmatched_unknown"]},
            ]
        ).sort_values("Count", ascending=True)
        fig_exc = px.bar(
            exc_dist,
            x="Count",
            y="Exception Type",
            text="Count",
            orientation="h",
            color_discrete_sequence=["#334155"],
        )
        fig_exc.update_traces(textposition="outside", textfont=dict(size=12, color="#111827"))
        fig_exc.update_layout(yaxis_title="", xaxis_title="Exception Count")
        st.plotly_chart(_style_plotly(fig_exc, height=360), width="stretch")

    col_t1, col_t2 = st.columns(2)
    with col_t1:
        st.subheader("Daily Settlement Trends")
        if not daily_df.empty:
            fig_trend = go.Figure()
            fig_trend.add_trace(
                go.Scatter(
                    x=daily_df["report_date"],
                    y=daily_df["exact_matches"],
                    mode="lines+markers",
                    name="Exact Matches",
                    line=dict(color="#1E3A5F", width=2.5),
                    marker=dict(size=7),
                )
            )
            fig_trend.add_trace(
                go.Scatter(
                    x=daily_df["report_date"],
                    y=daily_df["fuzzy_matches"],
                    mode="lines+markers",
                    name="Fuzzy Matches",
                    line=dict(color="#2563EB", width=2.5),
                    marker=dict(size=7),
                )
            )
            fig_trend.add_trace(
                go.Scatter(
                    x=daily_df["report_date"],
                    y=daily_df["unmatched_transactions"],
                    mode="lines+markers",
                    name="Unmatched",
                    line=dict(color="#B91C1C", width=2.5),
                    marker=dict(size=7),
                )
            )
            fig_trend.update_layout(xaxis_title="Date", yaxis_title="Transactions")
            st.plotly_chart(_style_plotly(fig_trend, height=360), width="stretch")

    with col_t2:
        st.subheader("Expected vs. Actual Settlement Amounts")
        if not daily_df.empty:
            fig_val = go.Figure(
                data=[
                    go.Bar(name="Expected Value", x=daily_df["report_date"], y=daily_df["total_expected_value"], marker_color="#1E3A5F"),
                    go.Bar(name="Settled Gross Value", x=daily_df["report_date"], y=daily_df["total_settled_value"], marker_color="#60A5FA"),
                ]
            )
            fig_val.update_layout(barmode="group", xaxis_title="Date", yaxis_title="Amount (INR)")
            st.plotly_chart(_style_plotly(fig_val, height=360), width="stretch")

    eval_df = load_eval_metrics()
    if eval_df is not None:
        st.divider()
        st.subheader("Answer-Key Evaluation Metrics (Post-Pipeline Audit)")
        st.dataframe(eval_df, width="stretch", hide_index=True)


def render_transaction_explorer() -> None:
    st.title("Transaction Explorer")
    st.markdown(
        '<p class="subtitle-text">Search expected ledger transactions and inspect their matched bank settlements.</p>',
        unsafe_allow_html=True,
    )

    with get_connection(DB_PATH) as conn:
        dates = ["ALL"] + [
            r[0] for r in conn.execute("SELECT DISTINCT transaction_date FROM ledger_transactions ORDER BY transaction_date").fetchall()
        ]
        statuses = ["ALL", "EXACT_MATCH", "FUZZY_MATCH", "MATCHED_LATE", "MATCHED_WITH_EXCEPTION", "LOW_CONFIDENCE_REVIEW", "UNMATCHED"]

    c1, c2, c3, c4 = st.columns([2, 2, 1.5, 1.5])
    txn_q = c1.text_input("Transaction ID", placeholder="e.g. TXN2026120100012")
    ref_q = c2.text_input("Payment Reference", placeholder="e.g. UPI261201")
    sel_date = c3.selectbox("Transaction Date", dates)
    sel_status = c4.selectbox("Match Status", statuses)

    clauses = ["1=1"]
    params: list = []
    if txn_q.strip():
        clauses.append("l.transaction_id LIKE ?")
        params.append(f"%{txn_q.strip()}%")
    if ref_q.strip():
        clauses.append("(l.payment_reference_norm LIKE ? OR s.payment_reference_norm LIKE ?)")
        q_ref = f"%{ref_q.strip().upper()}%"
        params.extend([q_ref, q_ref])
    if sel_date != "ALL":
        clauses.append("l.transaction_date = ?")
        params.append(sel_date)
    if sel_status == "UNMATCHED":
        clauses.append("m.match_status IS NULL")
    elif sel_status != "ALL":
        clauses.append("m.match_status = ?")
        params.append(sel_status)

    where_sql = " AND ".join(clauses)
    sql = f"""
        SELECT l.transaction_id, l.payment_reference AS expected_ref, l.transaction_date,
               l.expected_amount, l.payment_method,
               m.settlement_id, s.payment_reference AS settled_ref, s.settlement_date,
               s.settlement_amount, s.transaction_fee, s.gross_amount,
               COALESCE(m.match_status, 'UNMATCHED') AS match_status,
               m.match_pass, m.reference_similarity, m.amount_difference, m.confidence_score
        FROM ledger_transactions l
        LEFT JOIN matched_transactions m ON l.transaction_id = m.transaction_id
        LEFT JOIN settlement_transactions s ON m.settlement_id = s.settlement_id
        WHERE {where_sql}
        ORDER BY l.transaction_id ASC
        LIMIT 250
    """
    with get_connection(DB_PATH) as conn:
        rows = [dict(r) for r in conn.execute(sql, params).fetchall()]

    st.caption(f"Showing {len(rows)} matching record(s) (capped at 250).")
    if rows:
        st.dataframe(pd.DataFrame(rows), width="stretch", hide_index=True)
    else:
        st.info("No transactions match the selected filters.")


def render_exception_workbench() -> None:
    st.title("Exception Workbench")
    st.markdown(
        '<p class="subtitle-text">Filter reconciliation exceptions, compare expected vs. settled records, and record resolutions.</p>',
        unsafe_allow_html=True,
    )

    with get_connection(DB_PATH) as conn:
        dates = ["ALL"] + [
            r[0] for r in conn.execute("SELECT DISTINCT detection_date FROM exceptions ORDER BY detection_date").fetchall()
        ]

    f1, f2, f3, f4 = st.columns([2, 1.5, 1.5, 2])
    f_type = f1.selectbox("Exception Type", ["ALL", *EXCEPTION_TYPES])
    f_status = f2.selectbox("Status", ["ALL", "OPEN", "IN_REVIEW", "RESOLVED"])
    f_date = f3.selectbox("Detection Date", dates)
    f_txn = f4.text_input("Search Transaction / Settlement / Exception ID")

    exceptions = list_exceptions(
        DB_PATH,
        exception_type=f_type,
        status=f_status,
        detection_date=f_date,
        transaction_id_query=f_txn,
        limit=250,
    )

    if not exceptions:
        st.info("No exceptions match the current filters.")
        return

    exc_df = pd.DataFrame(exceptions)[
        [
            "exception_id",
            "exception_type",
            "exception_status",
            "transaction_id",
            "settlement_id",
            "expected_amount",
            "actual_amount",
            "difference",
            "amount_at_risk",
            "detection_date",
        ]
    ]
    st.dataframe(exc_df, width="stretch", hide_index=True, height=280)

    selected_id = st.selectbox(
        "Select Exception to Inspect & Resolve",
        [e["exception_id"] for e in exceptions],
        format_func=lambda eid: next(
            f"{e['exception_id']} | {e['exception_type']} | {e['exception_status']} | Txn: {e['transaction_id'] or 'N/A'}"
            for e in exceptions
            if e["exception_id"] == eid
        ),
    )

    details = get_exception_details(selected_id, DB_PATH)
    if not details:
        return

    exc = details["exception"]
    st.divider()
    d_left, d_right = st.columns(2)

    with d_left:
        st.subheader("Expected Ledger Transaction")
        if details["ledger"]:
            st.json(details["ledger"])
        else:
            st.warning("No linked ledger transaction (orphan bank credit).")

        st.subheader("Matching & Detection Details")
        st.write(f"**Type:** `{exc['exception_type']}` | **Status:** `{exc['exception_status']}`")
        st.write(f"**Amount Difference:** {fmt_inr(exc['difference'])} | **Value at Risk:** {fmt_inr(exc['amount_at_risk'])}")
        st.write(f"**Detection Reason:** {exc['detection_reason']}")
        if details["match_info"]:
            m = details["match_info"]
            st.write(
                f"**Pass:** {m['match_pass']} | **Ref Similarity:** {m['reference_similarity']}% | "
                f"**Confidence:** {m['confidence_score']}"
            )

    with d_right:
        st.subheader("Actual Bank Settlement")
        if details["settlement"]:
            st.json(details["settlement"])
        else:
            st.warning("No bank settlement record received.")

        st.subheader("Resolve Exception")
        with st.form(key=f"resolve_form_{selected_id}"):
            new_status = st.selectbox("Action Status", ["RESOLVED", "IN_REVIEW", "OPEN"], index=0)
            actor = st.text_input("Reviewed By", value="Ops Analyst")
            reason = st.text_input("Resolution Reason (required)", value=exc.get("resolution_reason") or "")
            comment = st.text_area("Analyst Comment", value=exc.get("user_comment") or "", height=90)
            submitted = st.form_submit_button("Save Resolution")

            if submitted:
                if not reason.strip():
                    st.error("Please enter a resolution reason before saving.")
                else:
                    resolve_exception(
                        exception_id=selected_id,
                        resolution_reason=reason,
                        resolved_by=actor,
                        user_comment=comment,
                        new_status=new_status,
                        db_path=DB_PATH,
                    )
                    st.cache_data.clear()
                    st.success(f"{selected_id} updated to {new_status}.")
                    st.rerun()

    st.subheader("Exception Audit History")
    st.dataframe(pd.DataFrame(details["history"]), width="stretch", hide_index=True)


def render_reports() -> None:
    st.title("Reconciliation Reports")
    st.markdown(
        '<p class="subtitle-text">Daily reconciliation summaries, exposure totals, and downloadable CSV exports.</p>',
        unsafe_allow_html=True,
    )

    daily_path = REPORTS_DIR / "daily_reconciliation_report.csv"
    eval_path = REPORTS_DIR / "error_metrics.csv"
    summary_path = REPORTS_DIR / "reconciliation_summary.json"

    if daily_path.exists():
        daily_df = pd.read_csv(daily_path)
        st.subheader("Daily Reconciliation Report")
        st.dataframe(daily_df, width="stretch", hide_index=True)
        st.download_button(
            "Download daily_reconciliation_report.csv",
            data=daily_path.read_bytes(),
            file_name="daily_reconciliation_report.csv",
            mime="text/csv",
        )

    if eval_path.exists():
        st.subheader("Precision, Recall & F1 Evaluation Metrics")
        eval_df = pd.read_csv(eval_path)
        st.dataframe(eval_df, width="stretch", hide_index=True)
        st.download_button(
            "Download error_metrics.csv",
            data=eval_path.read_bytes(),
            file_name="error_metrics.csv",
            mime="text/csv",
        )

    if summary_path.exists():
        with st.expander("View reconciliation_summary.json"):
            st.json(json.loads(summary_path.read_text(encoding="utf-8")))


def render_logs() -> None:
    st.title("System Logs & Rejected Rows")
    st.markdown(
        '<p class="subtitle-text">Dead-letter validation rejections, execution history, and pipeline logs.</p>',
        unsafe_allow_html=True,
    )

    with get_connection(DB_PATH) as conn:
        rejected = [
            dict(r)
            for r in conn.execute(
                "SELECT staging_id, source_type, record_key, row_number, error_reason, raw_payload, created_at "
                "FROM staging_records WHERE status = 'REJECTED' ORDER BY staging_id DESC LIMIT 200"
            ).fetchall()
        ]
        runs = [
            dict(r)
            for r in conn.execute(
                "SELECT run_id, started_at, finished_at, status, result_hash FROM reconciliation_runs ORDER BY started_at DESC LIMIT 20"
            ).fetchall()
        ]

    st.subheader(f"Rejected Input Rows ({len(rejected)})")
    if rejected:
        st.dataframe(pd.DataFrame(rejected), width="stretch", hide_index=True)
    else:
        st.info("No rejected rows logged.")

    st.subheader("Recent Pipeline Runs")
    if runs:
        st.dataframe(pd.DataFrame(runs), width="stretch", hide_index=True)

    c1, c2 = st.columns(2)
    with c1:
        st.subheader("ingestion.log (latest)")
        ing_log = LOGS_DIR / "ingestion.log"
        if ing_log.exists():
            lines = ing_log.read_text(encoding="utf-8").splitlines()[-40:]
            st.code("\n".join(lines), language="text")
    with c2:
        st.subheader("reconciliation.log (latest)")
        rec_log = LOGS_DIR / "reconciliation.log"
        if rec_log.exists():
            lines = rec_log.read_text(encoding="utf-8").splitlines()[-40:]
            st.code("\n".join(lines), language="text")


def main() -> None:
    if not DB_PATH.exists():
        st.error("Database not found. Run `python run_pipeline.py` first to generate data and execute reconciliation.")
        return

    page = render_sidebar()
    if page == "Dashboard Overview":
        render_overview()
    elif page == "Transaction Explorer":
        render_transaction_explorer()
    elif page == "Exception Workbench":
        render_exception_workbench()
    elif page == "Reconciliation Reports":
        render_reports()
    elif page == "System Logs":
        render_logs()


if __name__ == "__main__":
    main()
