"""Deterministic reconciliation engine across ERP, Tracking, and Billing tables.

Every dollar figure is calculated in Python/SQL — never by an LLM.
Preserves prior human resolution statuses (Approved Dispute / Resolved / Escalated)
so re-running reconciliation after new feeds never erases ops audit work.
"""

from __future__ import annotations

from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

from config import (
    BILLING_TOLERANCE_PCT,
    BILLING_TOLERANCE_USD,
    EXC_ORPHAN_CONFLICT,
    EXC_OVERCHARGE,
    EXC_SLA,
    EXC_STALLED,
    REFERENCE_NOW,
    REFERENCE_NOW_ISO,
    SLA_PENALTY_RULES,
    STALLED_HOURS_THRESHOLD,
    STALLED_RISK_RULES,
)
from db import get_connection


def _parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    s = ts.replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except ValueError:
        return None


def _fmt_usd(amount: float) -> str:
    return f"${amount:,.2f}"


def _calc_bounded_pct(base: float, rule: dict[str, float]) -> float:
    raw = base * rule["pct"]
    return round(min(max(raw, rule["min"]), rule["max"]), 2)


def reconcile_all(db_path=None, reference_now: datetime = REFERENCE_NOW) -> dict[str, Any]:
    """Run all 4 reconciliation rules and persist exceptions deterministically."""
    conn = get_connection(db_path) if db_path else get_connection()
    now_iso = reference_now.strftime("%Y-%m-%dT%H:%M:%SZ")

    try:
        # Preserve human triage statuses across re-runs
        existing_statuses: dict[str, str] = {
            r["exception_id"]: r["resolution_status"]
            for r in conn.execute("SELECT exception_id, resolution_status FROM exceptions").fetchall()
        }

        orders = {
            r["order_id"]: dict(r)
            for r in conn.execute("SELECT * FROM erp_orders ORDER BY order_id").fetchall()
        }

        tracking_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in conn.execute(
            "SELECT * FROM tracking_events ORDER BY event_timestamp ASC, event_id ASC"
        ).fetchall():
            tracking_by_order[r["order_id"]].append(dict(r))

        invoices_by_order: dict[str, list[dict[str, Any]]] = defaultdict(list)
        for r in conn.execute(
            "SELECT * FROM billing_invoices ORDER BY invoice_date ASC, invoice_id ASC"
        ).fetchall():
            invoices_by_order[r["order_id"]].append(dict(r))

        new_exceptions: list[dict[str, Any]] = []

        def add_exc(
            exc_id: str,
            order_id: str,
            exc_type: str,
            sub_type: str,
            carrier: str,
            tier: str,
            severity: str,
            dollar_impact: float,
            impact_basis: str,
            contracted_usd: float | None,
            invoiced_usd: float | None,
            promised_date: str | None,
            latest_event_ts: str | None,
            summary: str,
            root_cause: str,
            recommended_action: str,
            invoice_ids: list[str] | None = None,
            event_ids: list[str] | None = None,
        ) -> None:
            new_exceptions.append(
                {
                    "exception_id": exc_id,
                    "order_id": order_id,
                    "exception_type": exc_type,
                    "sub_type": sub_type,
                    "carrier": carrier,
                    "customer_tier": tier,
                    "severity": severity,
                    "dollar_impact_usd": round(dollar_impact, 2),
                    "impact_basis": impact_basis,
                    "contracted_usd": round(contracted_usd, 2) if contracted_usd is not None else None,
                    "invoiced_usd": round(invoiced_usd, 2) if invoiced_usd is not None else None,
                    "promised_date": promised_date,
                    "latest_event_ts": latest_event_ts,
                    "summary": summary,
                    "root_cause": root_cause,
                    "recommended_action": recommended_action,
                    "invoice_ids": ",".join(invoice_ids or []),
                    "event_ids": ",".join(event_ids or []),
                    "resolution_status": existing_statuses.get(exc_id, "Open"),
                    "detected_at": now_iso,
                }
            )

        # Evaluate every ERP order
        for oid, ord_row in orders.items():
            carrier = ord_row["carrier"]
            tier = ord_row["customer_tier"]
            status = ord_row["order_status"]
            order_val = float(ord_row["order_value_usd"])
            contracted = float(ord_row["contracted_rate_usd"])
            promised_dt = _parse_iso(ord_row["promised_date"])
            evts = tracking_by_order.get(oid, [])
            invs = invoices_by_order.get(oid, [])
            total_invoiced = round(sum(float(i["invoiced_amount_usd"]) for i in invs), 2)
            latest_evt = evts[-1] if evts else None
            latest_ts_str = latest_evt["event_timestamp"] if latest_evt else None
            latest_dt = _parse_iso(latest_ts_str)

            delivered_evts = [e for e in evts if e["status"] == "Delivered"]
            first_delivered = delivered_evts[0] if delivered_evts else None
            first_deliv_dt = _parse_iso(first_delivered["event_timestamp"]) if first_delivered else None
            inv_id_list = [i["invoice_id"] for i in invs]
            evt_id_list = [e["event_id"] for e in evts]

            # --- Rule 1: SLA Breach ---
            if status != "Cancelled" and promised_dt:
                sla_penalty = _calc_bounded_pct(order_val, SLA_PENALTY_RULES[tier])
                if first_deliv_dt and first_deliv_dt > promised_dt:
                    hours_late = round((first_deliv_dt - promised_dt).total_seconds() / 3600, 1)
                    days_late = round(hours_late / 24, 1)
                    add_exc(
                        exc_id=f"SLA-{oid}",
                        order_id=oid,
                        exc_type=EXC_SLA,
                        sub_type=f"{tier} - Delivered Late",
                        carrier=carrier,
                        tier=tier,
                        severity="High" if tier == "Enterprise" else "Medium",
                        dollar_impact=sla_penalty,
                        impact_basis=f"Contractual {int(SLA_PENALTY_RULES[tier]['pct']*100)}% SLA credit on {_fmt_usd(order_val)} order value",
                        contracted_usd=contracted,
                        invoiced_usd=total_invoiced if invs else None,
                        promised_date=ord_row["promised_date"],
                        latest_event_ts=first_delivered["event_timestamp"],
                        summary=f"{tier} order {oid} delivered {days_late} days ({hours_late}h) after promised window.",
                        root_cause=(
                            f"Order {oid} for {ord_row['customer_name']} ({tier}) via {carrier} was promised by "
                            f"{ord_row['promised_date']} but delivered at {first_delivered['event_timestamp']} "
                            f"({hours_late} hours late). Invoiced freight was {_fmt_usd(total_invoiced)} against "
                            f"{_fmt_usd(contracted)} contracted. Contractual SLA credit exposure is {_fmt_usd(sla_penalty)}."
                        ),
                        recommended_action=f"Issue proactive {tier} service update and request SLA fee credit from {carrier}.",
                        invoice_ids=inv_id_list,
                        event_ids=[first_delivered["event_id"]],
                    )
                elif not first_deliv_dt and reference_now > promised_dt:
                    hours_overdue = round((reference_now - promised_dt).total_seconds() / 3600, 1)
                    add_exc(
                        exc_id=f"SLA-{oid}",
                        order_id=oid,
                        exc_type=EXC_SLA,
                        sub_type=f"{tier} - Past Due Undelivered",
                        carrier=carrier,
                        tier=tier,
                        severity="Critical" if tier == "Enterprise" else "High",
                        dollar_impact=sla_penalty,
                        impact_basis=f"Contractual {int(SLA_PENALTY_RULES[tier]['pct']*100)}% SLA credit on {_fmt_usd(order_val)} order value",
                        contracted_usd=contracted,
                        invoiced_usd=total_invoiced if invs else None,
                        promised_date=ord_row["promised_date"],
                        latest_event_ts=latest_ts_str,
                        summary=f"{tier} order {oid} is {round(hours_overdue/24,1)} days past promised date and still not delivered.",
                        root_cause=(
                            f"Order {oid} for {ord_row['customer_name']} ({tier}) via {carrier} passed its promised window "
                            f"({ord_row['promised_date']}) with no Delivered event as of {now_iso} ({hours_overdue}h overdue). "
                            f"Last tracking scan: {latest_evt['status'] if latest_evt else 'None'} at {latest_ts_str or 'N/A'}. "
                            f"Invoiced {_fmt_usd(total_invoiced)} vs {_fmt_usd(contracted)} contracted."
                        ),
                        recommended_action=f"Escalate immediately with {carrier} operations hub and send proactive ETA update to {ord_row['customer_name']}.",
                        invoice_ids=inv_id_list,
                        event_ids=evt_id_list[-2:],
                    )

            # --- Rule 2: Billing Overcharge ---
            if status == "Cancelled" and invs:
                cancelled_sum = round(sum(float(i["invoiced_amount_usd"]) for i in invs), 2)
                add_exc(
                    exc_id=f"CHG-CANCEL-{oid}",
                    order_id=oid,
                    exc_type=EXC_OVERCHARGE,
                    sub_type="Cancelled Order Billed",
                    carrier=carrier,
                    tier=tier,
                    severity="High",
                    dollar_impact=cancelled_sum,
                    impact_basis="Full invoice billed for an ERP-cancelled order",
                    contracted_usd=0.0,
                    invoiced_usd=cancelled_sum,
                    promised_date=ord_row["promised_date"],
                    latest_event_ts=latest_ts_str,
                    summary=f"{carrier} billed {_fmt_usd(cancelled_sum)} on cancelled order {oid}.",
                    root_cause=(
                        f"ERP order {oid} ({ord_row['customer_name']}) is marked Cancelled, yet {carrier} issued "
                        f"invoice(s) {', '.join(inv_id_list)} totaling {_fmt_usd(cancelled_sum)} against $0.00 contracted "
                        f"charge for a cancelled booking."
                    ),
                    recommended_action=f"Dispute invoice {', '.join(inv_id_list)} with {carrier} for full credit of {_fmt_usd(cancelled_sum)}.",
                    invoice_ids=inv_id_list,
                    event_ids=evt_id_list,
                )
            elif invs:
                # Detect duplicate distinct invoice_ids for same order
                if len(invs) > 1:
                    primary = invs[0]
                    duplicates = invs[1:]
                    dup_total = round(sum(float(d["invoiced_amount_usd"]) for d in duplicates), 2)
                    dup_ids = [d["invoice_id"] for d in duplicates]
                    add_exc(
                        exc_id=f"CHG-DUP-{oid}",
                        order_id=oid,
                        exc_type=EXC_OVERCHARGE,
                        sub_type="Duplicate Invoice",
                        carrier=carrier,
                        tier=tier,
                        severity="High",
                        dollar_impact=dup_total,
                        impact_basis="Duplicate bill(s) for same order_id beyond primary invoice",
                        contracted_usd=contracted,
                        invoiced_usd=total_invoiced,
                        promised_date=ord_row["promised_date"],
                        latest_event_ts=latest_ts_str,
                        summary=f"Order {oid} billed {len(invs)} times by {carrier} (duplicate charge {_fmt_usd(dup_total)}).",
                        root_cause=(
                            f"Order {oid} ({ord_row['customer_name']}) was billed on primary invoice {primary['invoice_id']} "
                            f"({_fmt_usd(float(primary['invoiced_amount_usd']))}) and re-billed on {', '.join(dup_ids)} "
                            f"({_fmt_usd(dup_total)}). Total invoiced {_fmt_usd(total_invoiced)} vs {_fmt_usd(contracted)} contracted."
                        ),
                        recommended_action=f"Hold payment and request void/credit memo on duplicate invoice {', '.join(dup_ids)}.",
                        invoice_ids=inv_id_list,
                        event_ids=evt_id_list[-1:],
                    )

                # Detect rate overcharge on primary invoice (or any non-cancelled primary bill)
                primary = invs[0]
                primary_amt = float(primary["invoiced_amount_usd"])
                tolerance = max(BILLING_TOLERANCE_USD, BILLING_TOLERANCE_PCT * contracted)
                overage = round(primary_amt - contracted, 2)
                if overage > tolerance:
                    pct_over = round((overage / contracted) * 100, 1) if contracted > 0 else 100.0
                    add_exc(
                        exc_id=f"CHG-RATE-{oid}",
                        order_id=oid,
                        exc_type=EXC_OVERCHARGE,
                        sub_type="Rate Overcharge",
                        carrier=carrier,
                        tier=tier,
                        severity="Critical" if overage >= 800 else "High",
                        dollar_impact=overage,
                        impact_basis=f"Invoiced {_fmt_usd(primary_amt)} minus contracted {_fmt_usd(contracted)} (tolerance {_fmt_usd(tolerance)})",
                        contracted_usd=contracted,
                        invoiced_usd=primary_amt,
                        promised_date=ord_row["promised_date"],
                        latest_event_ts=latest_ts_str,
                        summary=f"{carrier} overcharged order {oid} by {_fmt_usd(overage)} (+{pct_over}% above contract).",
                        root_cause=(
                            f"Invoice {primary['invoice_id']} for order {oid} ({ord_row['customer_name']}, {tier}) "
                            f"was billed at {primary['original_amount']:,.2f} {primary['original_currency']} "
                            f"({_fmt_usd(primary_amt)} USD at FX {primary['fx_rate_used']}) vs contracted rate "
                            f"{_fmt_usd(contracted)} USD — an overcharge of {_fmt_usd(overage)} (+{pct_over}%), "
                            f"far above the {_fmt_usd(tolerance)} tolerance. Carrier note: '{primary['notes']}'."
                        ),
                        recommended_action=f"Send formal billing dispute to {carrier} citing {primary['invoice_id']} and contracted rate {_fmt_usd(contracted)}.",
                        invoice_ids=[primary["invoice_id"]],
                        event_ids=evt_id_list[-1:],
                    )

            # --- Rule 3: Stalled Shipment (>48h without update while in transit) ---
            if status != "Cancelled" and not first_deliv_dt and latest_dt:
                stale_hours = round((reference_now - latest_dt).total_seconds() / 3600, 1)
                if stale_hours > STALLED_HOURS_THRESHOLD:
                    risk_usd = _calc_bounded_pct(order_val, STALLED_RISK_RULES[tier])
                    add_exc(
                        exc_id=f"STALL-{oid}",
                        order_id=oid,
                        exc_type=EXC_STALLED,
                        sub_type=f"{tier} - Silent >{int(STALLED_HOURS_THRESHOLD)}h",
                        carrier=carrier,
                        tier=tier,
                        severity="High" if stale_hours >= 72 or tier == "Enterprise" else "Medium",
                        dollar_impact=risk_usd,
                        impact_basis=f"Potential escalation/credit exposure ({int(STALLED_RISK_RULES[tier]['pct']*100)}% of {_fmt_usd(order_val)})",
                        contracted_usd=contracted,
                        invoiced_usd=total_invoiced if invs else None,
                        promised_date=ord_row["promised_date"],
                        latest_event_ts=latest_ts_str,
                        summary=f"Order {oid} has no scan for {stale_hours}h (last: {latest_evt['status']}).",
                        root_cause=(
                            f"Order {oid} ({ord_row['customer_name']}, {tier}) via {carrier} stopped sending tracking "
                            f"webhooks after {latest_evt['status']} at {latest_evt['location']} on {latest_ts_str} "
                            f"({stale_hours} hours silent as of {now_iso}, threshold {int(STALLED_HOURS_THRESHOLD)}h). "
                            f"Invoiced {_fmt_usd(total_invoiced)} vs {_fmt_usd(contracted)} contracted."
                        ),
                        recommended_action=f"Open trace ticket with {carrier} hub ({latest_evt['location']}) to confirm physical scan before SLA expires.",
                        invoice_ids=inv_id_list,
                        event_ids=[latest_evt["event_id"]],
                    )

            # --- Rule 4a: Status Conflicts ---
            if status == "Cancelled" and evts:
                conflict_leak = order_val if any(e["status"] == "Delivered" for e in evts) else contracted
                add_exc(
                    exc_id=f"CONF-CANCEL-{oid}",
                    order_id=oid,
                    exc_type=EXC_ORPHAN_CONFLICT,
                    sub_type="Cancelled Order Shipped",
                    carrier=carrier,
                    tier=tier,
                    severity="Critical",
                    dollar_impact=conflict_leak,
                    impact_basis="ERP says Cancelled, but carrier physically moved/delivered goods",
                    contracted_usd=0.0,
                    invoiced_usd=total_invoiced if invs else None,
                    promised_date=ord_row["promised_date"],
                    latest_event_ts=latest_ts_str,
                    summary=f"Conflict: ERP cancelled {oid}, yet {carrier} recorded {latest_evt['status']}.",
                    root_cause=(
                        f"ERP order {oid} ({ord_row['customer_name']}) is marked Cancelled, contradicting {len(evts)} "
                        f"live {carrier} webhook(s) ending in '{latest_evt['status']}' at {latest_ts_str}. "
                        f"Exposure equals {_fmt_usd(conflict_leak)} in unrecoverable goods/freight if cancellation was not relayed."
                    ),
                    recommended_action=f"Confirm physical delivery with {ord_row['customer_name']} and verify why cancellation webhook did not reach {carrier}.",
                    invoice_ids=inv_id_list,
                    event_ids=evt_id_list,
                )
            elif first_deliv_dt:
                later_active = [
                    e for e in evts
                    if e["status"] != "Delivered" and (_parse_iso(e["event_timestamp"]) or first_deliv_dt) > first_deliv_dt
                ]
                if later_active:
                    bad_evt = later_active[-1]
                    add_exc(
                        exc_id=f"CONF-SEQ-{oid}",
                        order_id=oid,
                        exc_type=EXC_ORPHAN_CONFLICT,
                        sub_type="Post-Delivery Event Conflict",
                        carrier=carrier,
                        tier=tier,
                        severity="Low",
                        dollar_impact=0.0,
                        impact_basis="Data integrity conflict (no direct invoice overcharge)",
                        contracted_usd=contracted,
                        invoiced_usd=total_invoiced if invs else None,
                        promised_date=ord_row["promised_date"],
                        latest_event_ts=bad_evt["event_timestamp"],
                        summary=f"Conflict: {oid} marked Delivered then received {bad_evt['status']} 18h later.",
                        root_cause=(
                            f"Order {oid} ({carrier}) was marked Delivered at {first_delivered['event_timestamp']} "
                            f"({first_delivered['event_id']}), but a later event {bad_evt['event_id']} reported "
                            f"'{bad_evt['status']}' at {bad_evt['event_timestamp']} — likely a delayed hub scan or bad replay."
                        ),
                        recommended_action="Lock order state after Delivered and flag late carrier webhooks for review instead of overwriting status.",
                        invoice_ids=inv_id_list,
                        event_ids=[first_delivered["event_id"], bad_evt["event_id"]],
                    )

        # --- Rule 4b: Orphan Invoices (no matching ERP order) ---
        for oid, invs in invoices_by_order.items():
            if oid not in orders:
                total_orphan = round(sum(float(i["invoiced_amount_usd"]) for i in invs), 2)
                carr = invs[0]["carrier"]
                inv_ids = [i["invoice_id"] for i in invs]
                add_exc(
                    exc_id=f"ORPH-INV-{oid}",
                    order_id=oid,
                    exc_type=EXC_ORPHAN_CONFLICT,
                    sub_type="Orphan Invoice",
                    carrier=carr,
                    tier="Unknown",
                    severity="High",
                    dollar_impact=total_orphan,
                    impact_basis="Full unmatched invoice spend with no valid ERP order",
                    contracted_usd=None,
                    invoiced_usd=total_orphan,
                    promised_date=None,
                    latest_event_ts=invs[-1]["invoice_date"],
                    summary=f"Orphan invoice {', '.join(inv_ids)} ({_fmt_usd(total_orphan)}) has no ERP order {oid}.",
                    root_cause=(
                        f"{carr} billed invoice(s) {', '.join(inv_ids)} totaling {_fmt_usd(total_orphan)} USD "
                        f"referencing order ID {oid}, which does not exist in SwiftShip's ERP export."
                    ),
                    recommended_action=f"Place invoice {', '.join(inv_ids)} on payment hold until {carr} supplies proof of shipment and valid PO.",
                    invoice_ids=inv_ids,
                    event_ids=[],
                )

        # --- Rule 4c: Orphan Tracking Events (no matching ERP order) ---
        for oid, evts in tracking_by_order.items():
            if oid not in orders:
                carr = evts[0]["carrier"]
                latest_evt = evts[-1]
                evt_ids = [e["event_id"] for e in evts]
                add_exc(
                    exc_id=f"ORPH-TRK-{oid}",
                    order_id=oid,
                    exc_type=EXC_ORPHAN_CONFLICT,
                    sub_type="Orphan Tracking Events",
                    carrier=carr,
                    tier="Unknown",
                    severity="Medium",
                    dollar_impact=0.0,
                    impact_basis="Unmatched tracking feed (no ERP order or invoice found)",
                    contracted_usd=None,
                    invoiced_usd=None,
                    promised_date=None,
                    latest_event_ts=latest_evt["event_timestamp"],
                    summary=f"{len(evts)} tracking webhook(s) from {carr} reference unknown order {oid}.",
                    root_cause=(
                        f"Received {len(evts)} webhook event(s) ({', '.join(evt_ids)}) from {carr} for order {oid}, "
                        f"last status '{latest_evt['status']}' at {latest_evt['event_timestamp']}, with no matching ERP record."
                    ),
                    recommended_action=f"Verify with {carr} whether {oid} belongs to another tenant account or a renamed ERP reference.",
                    invoice_ids=[],
                    event_ids=evt_ids,
                )

        # Atomically replace exceptions table with fresh deterministic computation
        conn.execute("DELETE FROM exceptions")
        conn.executemany(
            """
            INSERT INTO exceptions (
                exception_id, order_id, exception_type, sub_type, carrier,
                customer_tier, severity, dollar_impact_usd, impact_basis,
                contracted_usd, invoiced_usd, promised_date, latest_event_ts,
                summary, root_cause, recommended_action, invoice_ids, event_ids,
                resolution_status, detected_at
            ) VALUES (
                :exception_id, :order_id, :exception_type, :sub_type, :carrier,
                :customer_tier, :severity, :dollar_impact_usd, :impact_basis,
                :contracted_usd, :invoiced_usd, :promised_date, :latest_event_ts,
                :summary, :root_cause, :recommended_action, :invoice_ids, :event_ids,
                :resolution_status, :detected_at
            )
            """,
            new_exceptions,
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('last_reconciled_at', ?)",
            (now_iso,),
        )
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('reference_now', ?)",
            (now_iso,),
        )
        conn.commit()
    finally:
        conn.close()

    return get_metrics(db_path=db_path)


def get_metrics(db_path=None) -> dict[str, Any]:
    """Compute exact SQL aggregations for KPIs, breakdowns, and top 3 fixes."""
    conn = get_connection(db_path) if db_path else get_connection()
    try:
        total_orders = conn.execute("SELECT COUNT(*) FROM erp_orders").fetchone()[0]
        active_orders = conn.execute(
            "SELECT COUNT(*) FROM erp_orders WHERE order_status != 'Cancelled'"
        ).fetchone()[0]
        total_events = conn.execute("SELECT COUNT(*) FROM tracking_events").fetchone()[0]
        total_invoices = conn.execute("SELECT COUNT(*) FROM billing_invoices").fetchone()[0]
        quarantined_open = conn.execute(
            "SELECT COUNT(*) FROM quarantine WHERE status = 'quarantined'"
        ).fetchone()[0]
        quarantined_total = conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]

        total_at_risk = conn.execute(
            "SELECT COALESCE(SUM(dollar_impact_usd), 0) FROM exceptions"
        ).fetchone()[0]

        overcharge_total = conn.execute(
            "SELECT COALESCE(SUM(dollar_impact_usd), 0) FROM exceptions WHERE exception_type = ?",
            (EXC_OVERCHARGE,),
        ).fetchone()[0]
        overcharge_count = conn.execute(
            "SELECT COUNT(*) FROM exceptions WHERE exception_type = ?",
            (EXC_OVERCHARGE,),
        ).fetchone()[0]

        sla_count = conn.execute(
            "SELECT COUNT(*) FROM exceptions WHERE exception_type = ?",
            (EXC_SLA,),
        ).fetchone()[0]
        sla_ent_count = conn.execute(
            "SELECT COUNT(*) FROM exceptions WHERE exception_type = ? AND customer_tier = 'Enterprise'",
            (EXC_SLA,),
        ).fetchone()[0]
        sla_std_count = conn.execute(
            "SELECT COUNT(*) FROM exceptions WHERE exception_type = ? AND customer_tier = 'Standard'",
            (EXC_SLA,),
        ).fetchone()[0]
        sla_breach_rate = round((sla_count / active_orders) * 100, 1) if active_orders else 0.0

        affected_orders = conn.execute(
            "SELECT COUNT(DISTINCT order_id) FROM exceptions WHERE dollar_impact_usd > 0"
        ).fetchone()[0]

        by_type = [
            dict(r)
            for r in conn.execute(
                """
                SELECT exception_type, COUNT(*) AS count, ROUND(SUM(dollar_impact_usd), 2) AS total_usd
                FROM exceptions
                GROUP BY exception_type
                ORDER BY total_usd DESC
                """
            ).fetchall()
        ]

        by_carrier = [
            dict(r)
            for r in conn.execute(
                """
                SELECT carrier, COUNT(*) AS count, ROUND(SUM(dollar_impact_usd), 2) AS total_usd
                FROM exceptions
                GROUP BY carrier
                ORDER BY total_usd DESC
                """
            ).fetchall()
        ]

        by_subtype = [
            dict(r)
            for r in conn.execute(
                """
                SELECT exception_type, sub_type, COUNT(*) AS count, ROUND(SUM(dollar_impact_usd), 2) AS total_usd
                FROM exceptions
                GROUP BY exception_type, sub_type
                ORDER BY total_usd DESC
                """
            ).fetchall()
        ]

        # Build Top 3 Fixes ranked strictly by recoverable / avoidable USD value
        top_fixes = _build_top_3_fixes(conn)

        return {
            "reference_now": REFERENCE_NOW_ISO,
            "total_orders": total_orders,
            "active_orders": active_orders,
            "total_events": total_events,
            "total_invoices": total_invoices,
            "quarantined_open": quarantined_open,
            "quarantined_total": quarantined_total,
            "total_at_risk_usd": round(float(total_at_risk), 2),
            "overcharge_total_usd": round(float(overcharge_total), 2),
            "overcharge_count": overcharge_count,
            "sla_count": sla_count,
            "sla_ent_count": sla_ent_count,
            "sla_std_count": sla_std_count,
            "sla_breach_rate_pct": sla_breach_rate,
            "affected_orders": affected_orders,
            "by_type": by_type,
            "by_carrier": by_carrier,
            "by_subtype": by_subtype,
            "top_3_fixes": top_fixes,
        }
    finally:
        conn.close()


def _build_top_3_fixes(conn) -> list[dict[str, Any]]:
    """Rank the 3 highest-value operational fixes directly from DB totals."""
    overcharge = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(dollar_impact_usd), 0) AS total FROM exceptions WHERE exception_type = ?",
        (EXC_OVERCHARGE,),
    ).fetchone()
    sla_ent = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(dollar_impact_usd), 0) AS total FROM exceptions WHERE exception_type = ? AND customer_tier = 'Enterprise'",
        (EXC_SLA,),
    ).fetchone()
    sla_std = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(dollar_impact_usd), 0) AS total FROM exceptions WHERE exception_type = ? AND customer_tier = 'Standard'",
        (EXC_SLA,),
    ).fetchone()
    orphan_cancel = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(dollar_impact_usd), 0) AS total FROM exceptions WHERE exception_type = ? AND dollar_impact_usd > 0",
        (EXC_ORPHAN_CONFLICT,),
    ).fetchone()
    stalled = conn.execute(
        "SELECT COUNT(*) AS cnt, COALESCE(SUM(dollar_impact_usd), 0) AS total FROM exceptions WHERE exception_type = ?",
        (EXC_STALLED,),
    ).fetchone()

    top_billing_carrier = conn.execute(
        """
        SELECT carrier, ROUND(SUM(dollar_impact_usd), 2) AS total
        FROM exceptions WHERE exception_type = ?
        GROUP BY carrier ORDER BY total DESC LIMIT 1
        """,
        (EXC_OVERCHARGE,),
    ).fetchone()
    top_sla_carrier = conn.execute(
        """
        SELECT carrier, ROUND(SUM(dollar_impact_usd), 2) AS total
        FROM exceptions WHERE exception_type = ? AND customer_tier = 'Enterprise'
        GROUP BY carrier ORDER BY total DESC LIMIT 1
        """,
        (EXC_SLA,),
    ).fetchone()

    candidates = [
        {
            "fix_title": "Block Unapproved Billing Overcharges & Duplicate Invoices Before AP Payment",
            "category": EXC_OVERCHARGE,
            "count": int(overcharge["cnt"]),
            "dollar_value_usd": round(float(overcharge["total"]), 2),
            "why": (
                f"Automated 3-way match against contracted rates & FX blocks duplicate bills, cancelled-order charges, and rate variances "
                f"(largest source: {top_billing_carrier['carrier']} at {_fmt_usd(top_billing_carrier['total'])})."
                if top_billing_carrier
                else "Automated 3-way match prevents paying overcharges and duplicates."
            ),
            "action_owner": "Finance / AP + Carrier Account Lead",
        },
        {
            "fix_title": "Enforce Enterprise SLA Alerting & Carrier Penalty Credits",
            "category": "Enterprise SLA Breach",
            "count": int(sla_ent["cnt"]),
            "dollar_value_usd": round(float(sla_ent["total"]), 2),
            "why": (
                f"Early warning 24h before promised delivery saves Enterprise credits "
                f"(highest SLA exposure: {top_sla_carrier['carrier']} at {_fmt_usd(top_sla_carrier['total'])})."
                if top_sla_carrier
                else "Early warning reduces Enterprise SLA credits."
            ),
            "action_owner": "Operations Control Tower",
        },
        {
            "fix_title": "Hold Unmatched Orphan Invoices & Stop Cancelled Orders from Shipping",
            "category": EXC_ORPHAN_CONFLICT,
            "count": int(orphan_cancel["cnt"]),
            "dollar_value_usd": round(float(orphan_cancel["total"]), 2),
            "why": "Requiring a valid ERP order ID before payment & syncing cancellation webhooks immediately eliminates unverified spend and accidental deliveries.",
            "action_owner": "ERP / IT Integration + AP",
        },
        {
            "fix_title": "Automate 48-Hour Stalled Shipment Trace Tickets",
            "category": EXC_STALLED,
            "count": int(stalled["cnt"]),
            "dollar_value_usd": round(float(stalled["total"]), 2),
            "why": "Auto-escalating shipments silent for >48h catches stuck hub scans before they turn into full SLA breaches.",
            "action_owner": "Dispatch Ops Team",
        },
        {
            "fix_title": "Standard Tier Late-Delivery Recovery",
            "category": "Standard SLA Breach",
            "count": int(sla_std["cnt"]),
            "dollar_value_usd": round(float(sla_std["total"]), 2),
            "why": "Re-route chronically late Standard lanes to higher on-time carriers.",
            "action_owner": "Carrier Procurement",
        },
    ]

    candidates.sort(key=lambda x: x["dollar_value_usd"], reverse=True)
    ranked = []
    for rank, item in enumerate(candidates[:3], start=1):
        item["rank"] = rank
        ranked.append(item)
    return ranked
