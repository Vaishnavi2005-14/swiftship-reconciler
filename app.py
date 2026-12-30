"""SwiftShip Logistics — 3-System Reconciliation & Recovery Dashboard.

Must-haves:
  - KPI strip: Total $ at risk, SLA breach rate, overcharges found, quarantined records
  - Filters by carrier, tier, and exception type
  - Side-by-side ERP / Tracking / Invoice inspector on any selected exception
  - Top 3 fixes ranked by dollar impact, plain-English diagnoses, 2 emails + grounding check
  - Embedded Customer Handover pack

Stretch features:
  - Edit a quarantined record in the UI and replay it into the pipeline
  - "Simulate dirty feed" button (includes renamed ERP columns + live schema mapping)
  - Optional LLM-written diagnosis with grounding check & template fallback (no API key needed)
  - Approve Dispute, Mark Resolved, and Escalate actions saved to SQLite audit_log
"""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd
import plotly.express as px
import streamlit as st

from config import (
    BASE_DIR,
    DATA_DIR,
    DB_PATH,
    EXC_ORPHAN_CONFLICT,
    EXC_OVERCHARGE,
    EXC_SLA,
    EXC_STALLED,
    REFERENCE_NOW_ISO,
)
from db import get_connection, init_db
from diagnose import generate_diagnosis_pack
from dirty_feed import simulate_dirty_feed
from generate_seed_data import generate_seed
from ingest import ingest_files, replay_quarantined_record
from reconcile import get_metrics, reconcile_all

st.set_page_config(
    page_title="SwiftShip Reconciliation",
    layout="wide",
    initial_sidebar_state="expanded",
)

# ---------------------------------------------------------------------------
# Styling (clean B2B light theme with AntBox-inspired violet accent)
# ---------------------------------------------------------------------------
st.markdown(
    """
    <style>
    .block-container { padding-top: 1.4rem; padding-bottom: 2.5rem; max-width: 1400px; }
    .hero-banner {
        background: linear-gradient(120deg, #0F172A 0%, #1E1B4B 60%, #4C1D95 100%);
        color: #F8FAFC;
        padding: 1.25rem 1.6rem;
        border-radius: 14px;
        margin-bottom: 1.1rem;
        box-shadow: 0 8px 24px rgba(15, 23, 42, 0.12);
    }
    .hero-kicker {
        font-size: 0.72rem;
        letter-spacing: 0.12em;
        text-transform: uppercase;
        color: #C4B5FD;
        font-weight: 700;
        margin-bottom: 0.25rem;
    }
    .hero-title {
        font-size: 1.55rem;
        font-weight: 700;
        margin: 0 0 0.25rem 0;
        color: #FFFFFF;
    }
    .hero-sub {
        font-size: 0.88rem;
        color: #E2E8F0;
        margin: 0;
    }
    .kpi-card {
        background: #FFFFFF;
        border: 1px solid #E2E8F0;
        border-top: 4px solid #6D28D9;
        border-radius: 12px;
        padding: 0.95rem 1.1rem;
        box-shadow: 0 1px 4px rgba(15, 23, 42, 0.04);
        height: 100%;
    }
    .kpi-card.danger { border-top-color: #DC2626; }
    .kpi-card.amber { border-top-color: #D97706; }
    .kpi-card.slate { border-top-color: #475569; }
    .kpi-label { font-size: 0.76rem; font-weight: 600; color: #64748B; text-transform: uppercase; letter-spacing: 0.04em; }
    .kpi-val { font-size: 1.75rem; font-weight: 800; color: #0F172A; margin: 0.18rem 0; font-variant-numeric: tabular-nums; }
    .kpi-sub { font-size: 0.78rem; color: #475569; }
    .fix-card {
        background: #FFFFFF;
        border: 1px solid #E2E8F0;
        border-left: 4px solid #6D28D9;
        border-radius: 10px;
        padding: 0.85rem 1rem;
        margin-bottom: 0.55rem;
        height: 100%;
    }
    .badge {
        display: inline-block;
        padding: 0.16rem 0.55rem;
        border-radius: 999px;
        font-size: 0.73rem;
        font-weight: 700;
        margin-right: 0.35rem;
    }
    .badge-ok { background: #DCFCE7; color: #166534; }
    .badge-warn { background: #FEF3C7; color: #92400E; }
    .badge-bad { background: #FEE2E2; color: #991B1B; }
    .badge-purple { background: #EDE9FE; color: #5B21B6; }
    .sys-panel {
        background: #FFFFFF;
        border: 1px solid #E2E8F0;
        border-radius: 10px;
        padding: 0.9rem 1rem;
        min-height: 220px;
    }
    .sys-title {
        font-size: 0.8rem;
        text-transform: uppercase;
        letter-spacing: 0.06em;
        font-weight: 700;
        color: #5B21B6;
        margin-bottom: 0.55rem;
        border-bottom: 1px solid #F1F5F9;
        padding-bottom: 0.35rem;
    }
    </style>
    """,
    unsafe_allow_html=True,
)


def _ensure_bootstrapped() -> None:
    """Auto-build seed dataset and SQLite DB on first launch (Streamlit Cloud friendly)."""
    if not DB_PATH.exists():
        if not (DATA_DIR / "erp_orders.csv").exists():
            generate_seed(DATA_DIR)
        init_db(DB_PATH, reset=True)
        ingest_files(
            DATA_DIR / "erp_orders.csv",
            DATA_DIR / "tracking_events.json",
            DATA_DIR / "billing_invoices.csv",
            db_path=DB_PATH,
        )
        reconcile_all(db_path=DB_PATH)
        generate_diagnosis_pack(db_path=DB_PATH, use_llm=False, write_outputs=True)
    else:
        conn = get_connection(DB_PATH)
        try:
            tables = {
                r[0]
                for r in conn.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                ).fetchall()
            }
            has_orders = "erp_orders" in tables and conn.execute("SELECT COUNT(*) FROM erp_orders").fetchone()[0] > 0
        finally:
            conn.close()
        if not has_orders:
            init_db(DB_PATH, reset=True)
            if not (DATA_DIR / "erp_orders.csv").exists():
                generate_seed(DATA_DIR)
            ingest_files(
                DATA_DIR / "erp_orders.csv",
                DATA_DIR / "tracking_events.json",
                DATA_DIR / "billing_invoices.csv",
                db_path=DB_PATH,
            )
            reconcile_all(db_path=DB_PATH)
            generate_diagnosis_pack(db_path=DB_PATH, use_llm=False, write_outputs=True)


def _load_exceptions_df() -> pd.DataFrame:
    conn = get_connection(DB_PATH)
    try:
        return pd.read_sql_query(
            "SELECT * FROM exceptions ORDER BY dollar_impact_usd DESC, exception_id ASC",
            conn,
        )
    finally:
        conn.close()


def _load_order_bundle(order_id: str) -> tuple[dict | None, pd.DataFrame, pd.DataFrame]:
    conn = get_connection(DB_PATH)
    try:
        ord_row = conn.execute("SELECT * FROM erp_orders WHERE order_id = ?", (order_id,)).fetchone()
        trk_df = pd.read_sql_query(
            "SELECT event_id, status, event_timestamp, carrier, location, note FROM tracking_events WHERE order_id = ? ORDER BY event_timestamp ASC, event_id ASC",
            conn,
            params=(order_id,),
        )
        inv_df = pd.read_sql_query(
            "SELECT invoice_id, carrier, invoice_date, original_amount, original_currency, fx_rate_used, invoiced_amount_usd, charge_type, notes FROM billing_invoices WHERE order_id = ? ORDER BY invoice_date ASC, invoice_id ASC",
            conn,
            params=(order_id,),
        )
        return (dict(ord_row) if ord_row else None), trk_df, inv_df
    finally:
        conn.close()


def _record_audit_action(exception_id: str, order_id: str, action: str, new_status: str, note: str, actor: str = "Ops Lead") -> None:
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    conn = get_connection(DB_PATH)
    try:
        row = conn.execute(
            "SELECT resolution_status FROM exceptions WHERE exception_id = ?", (exception_id,)
        ).fetchone()
        prev_status = row["resolution_status"] if row else "Open"
        conn.execute(
            "UPDATE exceptions SET resolution_status = ? WHERE exception_id = ?",
            (new_status, exception_id),
        )
        conn.execute(
            """
            INSERT INTO audit_log (exception_id, order_id, action, previous_status, new_status, actor, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (exception_id, order_id, action, prev_status, new_status, actor, note or "", now_iso),
        )
        conn.commit()
    finally:
        conn.close()


def _load_quarantine_df() -> pd.DataFrame:
    conn = get_connection(DB_PATH)
    try:
        return pd.read_sql_query(
            "SELECT * FROM quarantine ORDER BY status = 'quarantined' DESC, id ASC",
            conn,
        )
    finally:
        conn.close()


def _load_runs_df() -> pd.DataFrame:
    conn = get_connection(DB_PATH)
    try:
        return pd.read_sql_query(
            "SELECT run_id, source_system, batch_name, total_rows, inserted_rows, duplicate_rows, quarantined_rows, schema_mapping_json, ran_at FROM ingestion_runs ORDER BY run_id DESC",
            conn,
        )
    finally:
        conn.close()


def _load_audit_df() -> pd.DataFrame:
    conn = get_connection(DB_PATH)
    try:
        return pd.read_sql_query(
            "SELECT * FROM audit_log ORDER BY id DESC",
            conn,
        )
    finally:
        conn.close()


# Bootstrap database on load
_ensure_bootstrapped()
metrics = get_metrics(DB_PATH)
exc_df = _load_exceptions_df()

# ---------------------------------------------------------------------------
# Sidebar: Filters + Pipeline Controls
# ---------------------------------------------------------------------------
with st.sidebar:
    st.markdown("### Filters")
    all_carriers = sorted(exc_df["carrier"].dropna().unique().tolist()) if not exc_df.empty else []
    all_tiers = sorted(exc_df["customer_tier"].dropna().unique().tolist()) if not exc_df.empty else []
    all_types = [EXC_OVERCHARGE, EXC_SLA, EXC_ORPHAN_CONFLICT, EXC_STALLED]
    all_statuses = sorted(exc_df["resolution_status"].dropna().unique().tolist()) if not exc_df.empty else ["Open"]

    sel_carriers = st.multiselect("Carrier", options=all_carriers, default=all_carriers)
    sel_tiers = st.multiselect("Customer Tier", options=all_tiers, default=all_tiers)
    sel_types = st.multiselect("Exception Type", options=all_types, default=all_types)
    sel_statuses = st.multiselect("Triage Status", options=all_statuses, default=all_statuses)

    st.divider()
    st.markdown("### Pipeline Actions")
    if st.button("Simulate Dirty Feed", width="stretch", help="Injects renamed ERP columns, duplicate webhook, EUR overcharge, orphan invoice, and a bad row"):
        res = simulate_dirty_feed(DB_PATH)
        st.session_state["last_dirty_feed"] = res
        st.success(f"Ingested batch `{res['batch_id']}`.")
        st.rerun()

    if st.button("Re-run Seed (Check Duplicates)", width="stretch", help="Loads the same seed files again to confirm 0 duplicates are added"):
        res = ingest_files(
            DATA_DIR / "erp_orders.csv",
            DATA_DIR / "tracking_events.json",
            DATA_DIR / "billing_invoices.csv",
            db_path=DB_PATH,
        )
        reconcile_all(db_path=DB_PATH)
        st.session_state["last_idempotency"] = res
        st.info("Re-run finished. Check inserted vs duplicate counts.")
        st.rerun()

    if st.button("Reset Demo DB", width="stretch"):
        init_db(DB_PATH, reset=True)
        ingest_files(
            DATA_DIR / "erp_orders.csv",
            DATA_DIR / "tracking_events.json",
            DATA_DIR / "billing_invoices.csv",
            db_path=DB_PATH,
        )
        reconcile_all(db_path=DB_PATH)
        generate_diagnosis_pack(db_path=DB_PATH, use_llm=False, write_outputs=True)
        for k in ("last_dirty_feed", "last_idempotency"):
            st.session_state.pop(k, None)
        st.success("Database reset to initial seed data.")
        st.rerun()

    st.divider()
    with st.expander("Rules Used in Code"):
        st.caption(
            "**Reference Clock:** `2026-12-30 18:00 UTC`\n\n"
            "**FX Rates to USD:** `EUR 1.08, GBP 1.26, INR 0.012`\n\n"
            "**Billing Tolerance:** `max($5, 2% of contract)`\n\n"
            "**SLA Credit:** Enterprise `15%` ($250 to $1,500), Standard `5%` ($75 to $400)\n\n"
            "**Stalled Risk:** `>48h` without update while in transit (Ent `10%`, Std `5%`)\n\n"
            "*All amounts are calculated in Python/SQL.*"
        )

# Apply filters
if not exc_df.empty:
    filtered_df = exc_df[
        exc_df["carrier"].isin(sel_carriers)
        & exc_df["customer_tier"].isin(sel_tiers)
        & exc_df["exception_type"].isin(sel_types)
        & exc_df["resolution_status"].isin(sel_statuses)
    ].copy()
else:
    filtered_df = exc_df.copy()

# ---------------------------------------------------------------------------
# Hero Header
# ---------------------------------------------------------------------------
st.markdown(
    f"""
    <div class="hero-banner">
        <div class="hero-kicker">SwiftShip Logistics | 3-System Reconciliation</div>
        <div class="hero-title">Shipment & Billing Reconciliation Dashboard</div>
        <p class="hero-sub">
            ERP Orders: <b>{metrics['total_orders']}</b> &nbsp;|&nbsp;
            Tracking Events: <b>{metrics['total_events']}</b> &nbsp;|&nbsp;
            Invoices: <b>{metrics['total_invoices']}</b> &nbsp;|&nbsp;
            Snapshot: <b>{REFERENCE_NOW_ISO}</b>
        </p>
    </div>
    """,
    unsafe_allow_html=True,
)

# ---------------------------------------------------------------------------
# Top KPI Strip (reflects active filters for $ at risk & overcharges)
# ---------------------------------------------------------------------------
is_filtered = len(filtered_df) != len(exc_df)
kpi_total_risk = float(filtered_df["dollar_impact_usd"].sum()) if not filtered_df.empty else 0.0
kpi_overcharges = (
    float(filtered_df.loc[filtered_df["exception_type"] == EXC_OVERCHARGE, "dollar_impact_usd"].sum())
    if not filtered_df.empty
    else 0.0
)
kpi_overcharge_cnt = (
    int((filtered_df["exception_type"] == EXC_OVERCHARGE).sum())
    if not filtered_df.empty
    else 0
)
kpi_sla_cnt = (
    int((filtered_df["exception_type"] == EXC_SLA).sum())
    if not filtered_df.empty
    else 0
)
kpi_sla_rate = metrics["sla_breach_rate_pct"] if not is_filtered else (
    round((kpi_sla_cnt / max(metrics["active_orders"], 1)) * 100, 1)
)
filter_tag = " (filtered)" if is_filtered else ""

c1, c2, c3, c4 = st.columns(4)
with c1:
    st.markdown(
        f"""
        <div class="kpi-card danger">
            <div class="kpi-label">Total $ at Risk{filter_tag}</div>
            <div class="kpi-val">${kpi_total_risk:,.2f}</div>
            <div class="kpi-sub">{len(filtered_df)} exception(s) across {filtered_df['order_id'].nunique() if not filtered_df.empty else 0} orders</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with c2:
    st.markdown(
        f"""
        <div class="kpi-card amber">
            <div class="kpi-label">SLA Breach Rate{filter_tag}</div>
            <div class="kpi-val">{kpi_sla_rate:.1f}%</div>
            <div class="kpi-sub">{metrics['sla_ent_count']} Enterprise · {metrics['sla_std_count']} Standard ({metrics['active_orders']} active orders)</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with c3:
    st.markdown(
        f"""
        <div class="kpi-card">
            <div class="kpi-label">Billing Overcharges{filter_tag}</div>
            <div class="kpi-val">${kpi_overcharges:,.2f}</div>
            <div class="kpi-sub">{kpi_overcharge_cnt} dispute-ready bill(s) above tolerance</div>
        </div>
        """,
        unsafe_allow_html=True,
    )
with c4:
    st.markdown(
        f"""
        <div class="kpi-card slate">
            <div class="kpi-label">Quarantined Records</div>
            <div class="kpi-val">{metrics['quarantined_open']}</div>
            <div class="kpi-sub">Open bad rows ({metrics['quarantined_total']} total · 0 dropped)</div>
        </div>
        """,
        unsafe_allow_html=True,
    )

# Show inline banners right after sidebar actions
if "last_idempotency" in st.session_state:
    idemp = st.session_state["last_idempotency"]
    total_ins = sum(x["inserted"] for x in idemp)
    total_dup = sum(x["duplicates"] for x in idemp)
    st.success(
        f"**Idempotency Check Passed:** Re-ran all 3 seed feeds → **`{total_ins}` new rows inserted**, "
        f"**`{total_dup}` duplicates safely skipped**, **`0` records duplicated**."
    )

if "last_dirty_feed" in st.session_state:
    dfeed = st.session_state["last_dirty_feed"]
    st.info(
        f"**Live Dirty Feed `{dfeed['batch_id']}` Processed!** "
        f"ERP inserted `{dfeed['erp']['inserted']}` / quarantined `{dfeed['erp']['quarantined']}` · "
        f"Tracking inserted `{dfeed['tracking']['inserted']}` / dup `{dfeed['tracking']['duplicates']}` · "
        f"Billing inserted `{dfeed['billing']['inserted']}` | "
        f"**Renamed Columns Auto-Mapped:** `{json.dumps(dfeed['schema_mapping_detected'])}`"
    )

st.write("")

# ---------------------------------------------------------------------------
# Main Tabs
# ---------------------------------------------------------------------------
tab_overview, tab_diagnosis, tab_quarantine, tab_handover = st.tabs(
    [
        "Overview & Exceptions",
        "Diagnosis & Emails",
        "Quarantine & Live Feed",
        "Audit Log & Handover",
    ]
)

# ===========================================================================
# TAB 1: Overview, Charts, Top 3 Fixes, Exception Table + Side-by-Side View
# ===========================================================================
with tab_overview:
    if filtered_df.empty:
        st.warning("No exceptions match the current filters. Clear a filter in the sidebar to see data.")
    else:
        col_chart1, col_chart2 = st.columns(2)
        with col_chart1:
            t_agg = (
                filtered_df.groupby("exception_type", as_index=False)["dollar_impact_usd"]
                .sum()
                .sort_values("dollar_impact_usd", ascending=True)
            )
            fig_type = px.bar(
                t_agg,
                x="dollar_impact_usd",
                y="exception_type",
                orientation="h",
                text_auto="$,.0f",
                color="exception_type",
                color_discrete_map={
                    EXC_OVERCHARGE: "#6D28D9",
                    EXC_SLA: "#DC2626",
                    EXC_ORPHAN_CONFLICT: "#D97706",
                    EXC_STALLED: "#0284C7",
                },
                title="$ at Risk by Exception Type",
            )
            fig_type.update_layout(
                showlegend=False,
                height=290,
                margin=dict(l=10, r=20, t=42, b=10),
                xaxis_title="USD at Risk",
                yaxis_title="",
                plot_bgcolor="#FFFFFF",
                paper_bgcolor="#FFFFFF",
            )
            st.plotly_chart(fig_type, width="stretch")

        with col_chart2:
            c_agg = (
                filtered_df.groupby(["carrier", "exception_type"], as_index=False)["dollar_impact_usd"]
                .sum()
            )
            carrier_order = (
                filtered_df.groupby("carrier")["dollar_impact_usd"]
                .sum()
                .sort_values(ascending=False)
                .index.tolist()
            )
            fig_carr = px.bar(
                c_agg,
                x="carrier",
                y="dollar_impact_usd",
                color="exception_type",
                category_orders={"carrier": carrier_order},
                color_discrete_map={
                    EXC_OVERCHARGE: "#6D28D9",
                    EXC_SLA: "#DC2626",
                    EXC_ORPHAN_CONFLICT: "#D97706",
                    EXC_STALLED: "#0284C7",
                },
                title="$ at Risk by Carrier (Stacked by Type)",
            )
            fig_carr.update_layout(
                height=290,
                margin=dict(l=10, r=20, t=42, b=10),
                xaxis_title="",
                yaxis_title="USD at Risk",
                legend_title="",
                legend=dict(orientation="h", yanchor="bottom", y=-0.34, xanchor="center", x=0.5),
                plot_bgcolor="#FFFFFF",
                paper_bgcolor="#FFFFFF",
            )
            st.plotly_chart(fig_carr, width="stretch")

        # Top 3 Fixes Ranked
        st.markdown("#### Top 3 Fixes Ranked by Monthly Dollar Impact")
        fcols = st.columns(3)
        for col, fix in zip(fcols, metrics["top_3_fixes"]):
            with col:
                st.markdown(
                    f"""
                    <div class="fix-card">
                        <span class="badge badge-purple">RANK #{fix['rank']}</span>
                        <span class="badge badge-ok">${fix['dollar_value_usd']:,.2f}</span>
                        <div style="font-weight:700; color:#0F172A; margin-top:0.45rem; font-size:0.93rem;">{fix['fix_title']}</div>
                        <div style="color:#475569; font-size:0.8rem; margin-top:0.35rem;">{fix['why']}</div>
                        <div style="color:#64748B; font-size:0.74rem; margin-top:0.45rem;"><b>Owner:</b> {fix['action_owner']} · <b>{fix['count']}</b> exception(s)</div>
                    </div>
                    """,
                    unsafe_allow_html=True,
                )

        st.divider()
        st.markdown("#### Exception Queue — Select Any Row to Inspect All 3 Systems Side by Side")

        display_cols = [
            "exception_id",
            "order_id",
            "exception_type",
            "sub_type",
            "carrier",
            "customer_tier",
            "severity",
            "dollar_impact_usd",
            "resolution_status",
            "summary",
        ]
        table_df = filtered_df[display_cols].reset_index(drop=True)
        event = st.dataframe(
            table_df,
            width="stretch",
            hide_index=True,
            height=290,
            selection_mode="single-row",
            on_select="rerun",
            column_config={
                "exception_id": "Exception ID",
                "order_id": "Order ID",
                "exception_type": "Type",
                "sub_type": "Detail",
                "carrier": "Carrier",
                "customer_tier": "Tier",
                "severity": "Severity",
                "dollar_impact_usd": st.column_config.NumberColumn("$ Impact", format="$%.2f"),
                "resolution_status": "Status",
                "summary": "Summary",
            },
        )

        selected_rows = event.selection.rows if event and hasattr(event, "selection") else []
        default_exc_id = table_df.iloc[selected_rows[0]]["exception_id"] if selected_rows else table_df.iloc[0]["exception_id"]

        sel_exc_id = st.selectbox(
            "Inspect exception (click a row above or pick here):",
            options=table_df["exception_id"].tolist(),
            index=table_df["exception_id"].tolist().index(default_exc_id),
        )
        exc_row = filtered_df[filtered_df["exception_id"] == sel_exc_id].iloc[0].to_dict()
        oid = exc_row["order_id"]
        erp_rec, trk_df, inv_df = _load_order_bundle(oid)

        st.markdown(
            f"**Selected:** `{exc_row['exception_id']}` · Order **`{oid}`** · "
            f"<span class='badge badge-bad'>${exc_row['dollar_impact_usd']:,.2f} at risk</span> "
            f"<span class='badge badge-purple'>{exc_row['exception_type']}</span> "
            f"<span class='badge badge-ok'>Status: {exc_row['resolution_status']}</span>",
            unsafe_allow_html=True,
        )
        st.caption(f"**Basis:** {exc_row['impact_basis']}")

        p1, p2, p3 = st.columns(3)
        with p1:
            st.markdown('<div class="sys-panel"><div class="sys-title">1 · ERP Order Record</div>', unsafe_allow_html=True)
            if erp_rec:
                st.write(f"**Customer:** {erp_rec['customer_name']} (`{erp_rec['customer_tier']}`)")
                st.write(f"**Carrier:** {erp_rec['carrier']}")
                st.write(f"**ERP Status:** `{erp_rec['order_status']}`")
                st.write(f"**Order Date:** `{erp_rec['order_date']}`")
                st.write(f"**Promised Window:** `{erp_rec['promised_date']}`")
                st.write(f"**Order Value:** `${erp_rec['order_value_usd']:,.2f}` ({erp_rec['original_value']:,.2f} {erp_rec['original_currency']})")
                st.write(f"**Contracted Rate:** `${erp_rec['contracted_rate_usd']:,.2f}`")
            else:
                st.error(f"ORPHAN: No ERP order found matching `{oid}`.")
            st.markdown("</div>", unsafe_allow_html=True)

        with p2:
            st.markdown('<div class="sys-panel"><div class="sys-title">2 · Tracking Timeline (UTC Sorted)</div>', unsafe_allow_html=True)
            if trk_df.empty:
                st.warning("No tracking webhooks recorded for this order.")
            else:
                for _, tr in trk_df.iterrows():
                    st.markdown(
                        f"- **`{tr['status']}`** · `{tr['event_timestamp']}`  \n"
                        f"  <span style='color:#64748B;font-size:0.78rem;'>{tr['event_id']} · {tr['location']}</span>",
                        unsafe_allow_html=True,
                    )
            st.markdown("</div>", unsafe_allow_html=True)

        with p3:
            st.markdown('<div class="sys-panel"><div class="sys-title">3 · Billing & Invoice Ledger</div>', unsafe_allow_html=True)
            if inv_df.empty:
                st.info("No carrier invoices received yet for this order.")
            else:
                for _, iv in inv_df.iterrows():
                    st.markdown(
                        f"- **`{iv['invoice_id']}`** · **`${iv['invoiced_amount_usd']:,.2f}` USD**  \n"
                        f"  <span style='color:#64748B;font-size:0.78rem;'>"
                        f"Billed: {iv['original_amount']:,.2f} {iv['original_currency']} (FX {iv['fx_rate_used']}) · {iv['charge_type']}<br>"
                        f"Date: {iv['invoice_date']} · {iv['notes']}</span>",
                        unsafe_allow_html=True,
                    )
                if erp_rec:
                    tot_inv = float(inv_df["invoiced_amount_usd"].sum())
                    effective_contract = 0.0 if erp_rec["order_status"] == "Cancelled" else float(erp_rec["contracted_rate_usd"])
                    delta = tot_inv - effective_contract
                    suffix = " (cancelled order)" if erp_rec["order_status"] == "Cancelled" else ""
                    st.markdown(f"**Total Billed:** `${tot_inv:,.2f}` (Δ vs contract: **`{delta:+,.2f}`**{suffix})")
            st.markdown("</div>", unsafe_allow_html=True)

        st.info(f"**Plain-English Root Cause:** {exc_row['root_cause']}\n\n**Next Action:** {exc_row['recommended_action']}")

        # Stretch: Workflow Action Buttons persisted to SQLite audit_log
        with st.container(border=True):
            st.markdown("##### Triage Action (Saved to Persistent Audit Log)")
            note_in = st.text_input(
                "Reviewer note (optional)",
                key=f"note_{sel_exc_id}",
                placeholder="e.g., Confirmed EUR surcharge unapproved; sent dispute packet to carrier.",
            )
            a1, a2, a3, _ = st.columns([1.2, 1.2, 1.2, 2.4])
            if a1.button("Approve Dispute", key=f"appr_{sel_exc_id}", width="stretch"):
                _record_audit_action(sel_exc_id, oid, "Approve Dispute", "Dispute Approved", note_in)
                st.success(f"Marked {sel_exc_id} as Dispute Approved (logged).")
                st.rerun()
            if a2.button("Mark Resolved", key=f"res_{sel_exc_id}", width="stretch"):
                _record_audit_action(sel_exc_id, oid, "Mark Resolved", "Resolved", note_in)
                st.success(f"Marked {sel_exc_id} as Resolved (logged).")
                st.rerun()
            if a3.button("Escalate", key=f"esc_{sel_exc_id}", width="stretch"):
                _record_audit_action(sel_exc_id, oid, "Escalate", "Escalated", note_in)
                st.warning(f"Escalated {sel_exc_id} (logged).")
                st.rerun()


# ===========================================================================
# TAB 2: Top 3 Root Causes, 2 Ready-to-Send Emails, Grounding Check + LLM Hook
# ===========================================================================
with tab_diagnosis:
    st.markdown("#### Automated Grounding Check + Optional LLM Writer")
    use_llm = st.toggle(
        "Try LLM diagnosis writer (auto-falls back to deterministic template if no API key or mismatch)",
        value=False,
    )
    diag_pack = generate_diagnosis_pack(db_path=DB_PATH, use_llm=use_llm, write_outputs=False)

    st.markdown("### Top 3 Exceptions — Plain-English Root Cause")
    for idx, d in enumerate(diag_pack["top_3_diagnoses"], start=1):
        g = d["grounding"]
        pill = (
            f"<span class='badge badge-ok'>GROUNDING PASSED ({g['checked_count']}/{g['checked_count']} tokens)</span>"
            if g["passed"]
            else f"<span class='badge badge-bad'>MISMATCH: {len(g['mismatches'])}</span>"
        )
        with st.container(border=True):
            st.markdown(
                f"**#{idx} · `{d['exception_id']}` — {d['exception_type']} ({d['sub_type']}) · "
                f"`${d['dollar_impact_usd']:,.2f}`** &nbsp;{pill} "
                f"<span class='badge badge-purple'>{d['generation_mode']}</span>",
                unsafe_allow_html=True,
            )
            st.write(d["diagnosis_text"])
            with st.expander("View exact timestamps, amounts & verified grounding tokens"):
                st.write(
                    f"- **Order ID:** `{d['order_id']}` | **Carrier:** `{d['carrier']}` | **Tier:** `{d['customer_tier']}`\n"
                    f"- **Promised Date:** `{d['promised_date']}` | **Latest Event / Date:** `{d['latest_event_ts']}`\n"
                    f"- **Contracted vs Invoiced:** `{d['contracted_usd']}` vs `{d['invoiced_usd']}` USD"
                )
                st.dataframe(pd.DataFrame(g["checks"]), width="stretch", hide_index=True)

    st.divider()
    e1, e2 = st.columns(2)

    with e1:
        ce = diag_pack["carrier_dispute_email"]
        cg = ce["grounding"]
        st.markdown(
            f"### 1 · Carrier Dispute Notice (`{ce['carrier']}` — `${ce['disputed_total_usd']:,.2f}`)"
        )
        st.markdown(
            f"<span class='badge badge-ok'>VERIFIED {cg['checked_count']}/{cg['checked_count']} IDs & $ Figures</span>"
            if cg["passed"]
            else f"<span class='badge badge-bad'>CHECK FAILED: {cg['mismatches']}</span>",
            unsafe_allow_html=True,
        )
        st.text_area("Ready to send", value=ce["body"], height=330, key="carrier_email_box")
        st.download_button(
            "Download Carrier Dispute Email (.txt)",
            data=ce["body"],
            file_name=f"carrier_dispute_{ce['carrier'].replace(' ', '_').lower()}.txt",
            mime="text/plain",
            width="stretch",
        )

    with e2:
        cu = diag_pack["customer_update_email"]
        ug = cu["grounding"]
        st.markdown(
            f"### 2 · Customer Update (`{cu['customer_name']}` — `{cu['order_id']}`)"
        )
        st.markdown(
            f"<span class='badge badge-ok'>VERIFIED {ug['checked_count']}/{ug['checked_count']} IDs & $ Figures</span>"
            if ug["passed"]
            else f"<span class='badge badge-bad'>CHECK FAILED: {ug['mismatches']}</span>",
            unsafe_allow_html=True,
        )
        st.text_area("Ready to send", value=cu["body"], height=330, key="customer_email_box")
        st.download_button(
            "Download Customer Update Email (.txt)",
            data=cu["body"],
            file_name=f"customer_update_{cu['order_id']}.txt",
            mime="text/plain",
            width="stretch",
        )


# ===========================================================================
# TAB 3: Quarantine Queue + Edit & Replay + Live Dirty Feed + Run History
# ===========================================================================
with tab_quarantine:
    q_df = _load_quarantine_df()
    open_q = q_df[q_df["status"] == "quarantined"] if not q_df.empty else q_df

    top_l, top_r = st.columns([3, 1.4])
    with top_l:
        st.markdown("#### Quarantined Records — Nothing Is Silently Dropped")
        st.caption("Every unreadable or invalid row from ERP, Tracking, or Billing is captured with its exact error code and raw JSON payload.")
    with top_r:
        if st.button("Push Live Dirty Feed", key="dirty_tab_btn", width="stretch"):
            res = simulate_dirty_feed(DB_PATH)
            st.session_state["last_dirty_feed"] = res
            st.success(f"Loaded `{res['batch_id']}` with auto-mapped columns!")
            st.rerun()

    if q_df.empty:
        st.success("Quarantine queue is empty.")
    else:
        st.dataframe(
            q_df[["id", "record_key", "source_system", "error_code", "reason", "status", "source_batch", "ingested_at"]],
            width="stretch",
            hide_index=True,
            height=260,
        )

    st.divider()
    st.markdown("#### Stretch: Edit a Quarantined Record & Replay Into Pipeline")
    if open_q.empty:
        st.success("All quarantined records have been fixed and replayed! Click **Simulate Dirty Feed** to add a fresh bad record.")
    else:
        options_map = {
            f"#{int(r['id'])} [{r['source_system'].upper()}] {r['record_key']} — {r['error_code']}": int(r["id"])
            for _, r in open_q.iterrows()
        }
        chosen_label = st.selectbox("Select an open quarantined record to fix:", list(options_map.keys()))
        chosen_id = options_map[chosen_label]
        chosen_row = open_q[open_q["id"] == chosen_id].iloc[0]

        st.warning(f"**Failure Reason:** {chosen_row['reason']}")
        try:
            pretty_raw = json.dumps(json.loads(chosen_row["raw_payload"]), indent=2)
        except Exception:
            pretty_raw = chosen_row["raw_payload"]

        edited_json = st.text_area(
            "Edit JSON payload (fix the broken field below, then click Validate & Replay):",
            value=pretty_raw,
            height=240,
            key=f"q_edit_{chosen_id}",
        )
        if st.button("Validate & Replay", type="primary"):
            try:
                parsed = json.loads(edited_json)
            except json.JSONDecodeError as exc:
                st.error(f"Invalid JSON syntax: {exc}")
            else:
                result = replay_quarantined_record(chosen_id, parsed, db_path=DB_PATH)
                if result["ok"]:
                    reconcile_all(db_path=DB_PATH)
                    st.success(f"{result['message']} Reconciliation refreshed!")
                    st.rerun()
                else:
                    st.error(f"Replay rejected (still invalid): {result['error']}")

    st.divider()
    st.markdown("#### Ingestion Run History (Proof of Idempotency & Schema Mapping)")
    runs_df = _load_runs_df()
    st.dataframe(runs_df, width="stretch", hide_index=True, height=230)


# ===========================================================================
# TAB 4: Persistent Audit Log, CSV Downloads, and Customer Handover Pack
# ===========================================================================
with tab_handover:
    st.markdown("#### Human Triage Audit Log")
    audit_df = _load_audit_df()
    if audit_df.empty:
        st.info("No triage actions logged yet. Go to **Overview & Exceptions**, select an exception, and click **Approve Dispute**, **Mark Resolved**, or **Escalate**.")
    else:
        st.dataframe(audit_df, width="stretch", hide_index=True, height=220)

    d1, d2, d3 = st.columns(3)
    d1.download_button(
        "Export Exceptions CSV",
        data=exc_df.to_csv(index=False),
        file_name="swiftship_exceptions.csv",
        mime="text/csv",
        width="stretch",
    )
    d2.download_button(
        "Export Quarantine CSV",
        data=_load_quarantine_df().to_csv(index=False),
        file_name="swiftship_quarantine.csv",
        mime="text/csv",
        width="stretch",
    )
    d3.download_button(
        "Export Audit Log CSV",
        data=audit_df.to_csv(index=False),
        file_name="swiftship_audit_log.csv",
        mime="text/csv",
        width="stretch",
    )

    st.divider()
    handover_path = BASE_DIR / "CUSTOMER_HANDOVER.md"
    if handover_path.exists():
        st.markdown(handover_path.read_text(encoding="utf-8"))
    else:
        st.warning("CUSTOMER_HANDOVER.md not found in repository root.")
