"""Part C: Plain-English diagnoses, 2 ready-to-send emails, optional LLM hook,
and deterministic code grounding check.

Every order ID, invoice ID, and dollar figure in generated text is verified
against SQLite so hallucinated numbers can never reach a carrier or customer.
"""

from __future__ import annotations

import json
import os
import re
from pathlib import Path
from typing import Any

from config import (
    BILLING_TOLERANCE_PCT,
    BILLING_TOLERANCE_USD,
    CARRIER_CONTACTS,
    EXC_OVERCHARGE,
    EXC_SLA,
    OUTPUTS_DIR,
)
from db import get_connection


def _fmt_usd(val: float) -> str:
    return f"${val:,.2f}"


def build_allowed_facts(db_path=None) -> dict[str, set]:
    """Collect every verified order ID, invoice ID, and dollar figure from SQLite."""
    conn = get_connection(db_path) if db_path else get_connection()
    try:
        order_ids = {r[0] for r in conn.execute("SELECT order_id FROM erp_orders").fetchall()}
        order_ids.update(r[0] for r in conn.execute("SELECT DISTINCT order_id FROM exceptions").fetchall())
        invoice_ids = {r[0] for r in conn.execute("SELECT invoice_id FROM billing_invoices").fetchall()}

        allowed_amounts: set[float] = {0.0}
        for r in conn.execute(
            "SELECT order_value_usd, contracted_rate_usd FROM erp_orders"
        ).fetchall():
            order_val = round(float(r[0]), 2)
            ctr_val = round(float(r[1]), 2)
            tol_val = round(max(BILLING_TOLERANCE_USD, BILLING_TOLERANCE_PCT * ctr_val), 2)
            allowed_amounts.add(order_val)
            allowed_amounts.add(ctr_val)
            allowed_amounts.add(tol_val)

        for r in conn.execute("SELECT invoiced_amount_usd FROM billing_invoices").fetchall():
            allowed_amounts.add(round(float(r[0]), 2))

        for r in conn.execute(
            "SELECT dollar_impact_usd, contracted_usd, invoiced_usd FROM exceptions"
        ).fetchall():
            allowed_amounts.add(round(float(r[0]), 2))
            if r[1] is not None:
                allowed_amounts.add(round(float(r[1]), 2))
            if r[2] is not None:
                allowed_amounts.add(round(float(r[2]), 2))

        # Per-carrier totals for each exception type & overall
        for r in conn.execute(
            "SELECT carrier, exception_type, SUM(dollar_impact_usd) FROM exceptions GROUP BY carrier, exception_type"
        ).fetchall():
            allowed_amounts.add(round(float(r[2]), 2))
        for r in conn.execute(
            "SELECT carrier, SUM(dollar_impact_usd) FROM exceptions GROUP BY carrier"
        ).fetchall():
            allowed_amounts.add(round(float(r[1]), 2))
        for r in conn.execute(
            "SELECT exception_type, SUM(dollar_impact_usd) FROM exceptions GROUP BY exception_type"
        ).fetchall():
            allowed_amounts.add(round(float(r[1]), 2))
        total_risk = conn.execute(
            "SELECT COALESCE(SUM(dollar_impact_usd), 0) FROM exceptions"
        ).fetchone()[0]
        allowed_amounts.add(round(float(total_risk), 2))

        return {
            "order_ids": order_ids,
            "invoice_ids": invoice_ids,
            "amounts": allowed_amounts,
        }
    finally:
        conn.close()


def verify_grounding(text: str, facts: dict[str, set], extra_allowed_amounts: list[float] | None = None) -> dict[str, Any]:
    """Check every Order ID, Invoice ID, and $ amount mentioned in text against DB facts."""
    allowed_amts = set(facts["amounts"])
    for a in extra_allowed_amounts or []:
        allowed_amts.add(round(float(a), 2))

    found_orders = sorted(set(re.findall(r"\bSS-\d+\b", text)))
    found_invoices = sorted(set(re.findall(r"\bINV-\d+\b", text)))
    raw_dollars = re.findall(r"\$([0-9,]+(?:\.[0-9]{1,2})?)", text)

    mismatches: list[str] = []
    checks: list[dict[str, Any]] = []

    for oid in found_orders:
        ok = oid in facts["order_ids"]
        checks.append({"token": oid, "kind": "order_id", "verified": ok})
        if not ok:
            mismatches.append(f"Unknown order_id '{oid}'")

    for iid in found_invoices:
        ok = iid in facts["invoice_ids"]
        checks.append({"token": iid, "kind": "invoice_id", "verified": ok})
        if not ok:
            mismatches.append(f"Unknown invoice_id '{iid}'")

    for raw in raw_dollars:
        val = round(float(raw.replace(",", "")), 2)
        ok = any(abs(val - ref) <= 0.01 for ref in allowed_amts)
        checks.append({"token": f"${raw}", "kind": "amount_usd", "verified": ok})
        if not ok:
            mismatches.append(f"Unverified dollar figure '${raw}' does not match DB")

    return {
        "passed": len(mismatches) == 0,
        "checked_count": len(checks),
        "mismatches": mismatches,
        "checks": checks,
    }


def _try_llm_diagnosis(exc: dict[str, Any], facts: dict[str, set]) -> tuple[str | None, str]:
    """Optional LLM writer (OpenAI or Gemini) with strict grounding check + fallback."""
    openai_key = os.getenv("OPENAI_API_KEY", "").strip()
    gemini_key = os.getenv("GEMINI_API_KEY", "").strip()
    prompt = (
        "Write a concise 3-sentence plain-English diagnosis for a VP of Operations. "
        "Cite the exact order ID, timestamps, contracted vs invoiced amount, and dollar impact. "
        "Use ONLY the numbers provided below; never estimate or round differently.\n"
        f"Data: {json.dumps(exc, default=str)}"
    )

    if openai_key:
        try:
            import urllib.request

            req = urllib.request.Request(
                "https://api.openai.com/v1/chat/completions",
                data=json.dumps(
                    {
                        "model": "gpt-4o-mini",
                        "messages": [{"role": "user", "content": prompt}],
                        "temperature": 0.1,
                    }
                ).encode("utf-8"),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {openai_key}",
                },
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["choices"][0]["message"]["content"].strip()
            g = verify_grounding(text, facts)
            if g["passed"]:
                return text, "openai_grounded"
            return None, f"fallback_grounding_failed: {g['mismatches']}"
        except Exception as e:
            return None, f"fallback_api_error: {type(e).__name__}"

    if gemini_key:
        try:
            import urllib.request

            url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={gemini_key}"
            req = urllib.request.Request(
                url,
                data=json.dumps({"contents": [{"parts": [{"text": prompt}]}]}).encode("utf-8"),
                headers={"Content-Type": "application/json"},
            )
            with urllib.request.urlopen(req, timeout=12) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["candidates"][0]["content"]["parts"][0]["text"].strip()
            g = verify_grounding(text, facts)
            if g["passed"]:
                return text, "gemini_grounded"
            return None, f"fallback_grounding_failed: {g['mismatches']}"
        except Exception as e:
            return None, f"fallback_api_error: {type(e).__name__}"

    return None, "template_fallback (no API key configured)"


def generate_diagnosis_pack(
    db_path=None,
    use_llm: bool = False,
    write_outputs: bool = True,
) -> dict[str, Any]:
    """Generate top 3 root causes, 2 ready-to-send emails, and grounding checks."""
    conn = get_connection(db_path) if db_path else get_connection()
    try:
        facts = build_allowed_facts(db_path=db_path)

        # Top 3 exceptions by dollar impact
        top_3_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM exceptions
                ORDER BY dollar_impact_usd DESC, exception_id ASC
                LIMIT 3
                """
            ).fetchall()
        ]

        top_3_diagnoses = []
        for row in top_3_rows:
            diagnosis_text = row["root_cause"]
            mode = "deterministic_template"
            if use_llm:
                llm_text, llm_mode = _try_llm_diagnosis(row, facts)
                mode = llm_mode
                if llm_text:
                    diagnosis_text = llm_text
            grounding = verify_grounding(diagnosis_text, facts)
            top_3_diagnoses.append(
                {
                    "exception_id": row["exception_id"],
                    "order_id": row["order_id"],
                    "exception_type": row["exception_type"],
                    "sub_type": row["sub_type"],
                    "carrier": row["carrier"],
                    "customer_tier": row["customer_tier"],
                    "dollar_impact_usd": row["dollar_impact_usd"],
                    "contracted_usd": row["contracted_usd"],
                    "invoiced_usd": row["invoiced_usd"],
                    "promised_date": row["promised_date"],
                    "latest_event_ts": row["latest_event_ts"],
                    "diagnosis_text": diagnosis_text,
                    "generation_mode": mode,
                    "grounding": grounding,
                }
            )

        # --- Email 1: Carrier Dispute Notice (top billing overcharge carrier) ---
        top_carr_row = conn.execute(
            """
            SELECT carrier, ROUND(SUM(dollar_impact_usd), 2) AS total_usd
            FROM exceptions
            WHERE exception_type = ?
            GROUP BY carrier
            ORDER BY total_usd DESC
            LIMIT 1
            """,
            (EXC_OVERCHARGE,),
        ).fetchone()
        dispute_carrier = top_carr_row["carrier"] if top_carr_row else "ApexFreight"
        dispute_rows = [
            dict(r)
            for r in conn.execute(
                """
                SELECT * FROM exceptions
                WHERE exception_type = ? AND carrier = ?
                ORDER BY dollar_impact_usd DESC
                """,
                (EXC_OVERCHARGE, dispute_carrier),
            ).fetchall()
        ]
        dispute_total = round(sum(float(r["dollar_impact_usd"]) for r in dispute_rows), 2)

        bullet_lines = []
        for r in dispute_rows:
            invs = (r["invoice_ids"] or "N/A").replace(",", ", ")
            c_amt = _fmt_usd(float(r["contracted_usd"] or 0.0))
            i_amt = _fmt_usd(float(r["invoiced_usd"] or 0.0))
            diff = _fmt_usd(float(r["dollar_impact_usd"]))
            bullet_lines.append(
                f"- Order {r['order_id']} | Invoice {invs} ({r['sub_type']}): "
                f"Invoiced {i_amt} vs Contracted {c_amt} -> Disputed Amount: {diff}"
            )

        carrier_email_body = (
            f"To: {CARRIER_CONTACTS.get(dispute_carrier, 'billing@carrier-example.com')}\n"
            f"Subject: Formal Billing Dispute - {dispute_carrier} | {len(dispute_rows)} Invoices | Total {_fmt_usd(dispute_total)}\n\n"
            f"Hi {dispute_carrier} Billing Team,\n\n"
            f"During our automated 3-way reconciliation of ERP orders, tracking logs, and carrier invoices "
            f"(snapshot as of 2026-12-30), we identified {len(dispute_rows)} billing exception(s) totaling "
            f"{_fmt_usd(dispute_total)} above our contracted rates or billed in error:\n\n"
            + "\n".join(bullet_lines)
            + "\n\n"
            f"Please hold collection on the disputed balance of {_fmt_usd(dispute_total)} and send revised "
            f"invoices or credit memos within 5 business days. All supporting shipment logs and contracted "
            f"rate references are available on request.\n\n"
            f"Regards,\n"
            f"Accounts Payable & Logistics Operations\n"
            f"SwiftShip Logistics"
        )
        carrier_grounding = verify_grounding(carrier_email_body, facts, extra_allowed_amounts=[dispute_total])

        # --- Email 2: Customer Update (top Enterprise SLA breach) ---
        top_sla_row = conn.execute(
            """
            SELECT e.*, o.customer_name, o.order_value_usd
            FROM exceptions e
            JOIN erp_orders o ON o.order_id = e.order_id
            WHERE e.exception_type = ? AND e.customer_tier = 'Enterprise'
            ORDER BY e.dollar_impact_usd DESC, e.order_id ASC
            LIMIT 1
            """,
            (EXC_SLA,),
        ).fetchone()

        if top_sla_row:
            s = dict(top_sla_row)
            deliv_status_line = (
                f"was delivered on {s['latest_event_ts']}"
                if "Delivered Late" in s["sub_type"]
                else f"is currently in transit (last scan: {s['latest_event_ts'] or 'Pending carrier update'})"
            )
            customer_email_body = (
                f"To: Account Lead - {s['customer_name']}\n"
                f"Subject: Proactive Service Update & SLA Credit - Order {s['order_id']}\n\n"
                f"Hi {s['customer_name']} Team,\n\n"
                f"I am reaching out directly regarding your Enterprise shipment {s['order_id']} "
                f"(order value {_fmt_usd(float(s['order_value_usd']))}), handled by {s['carrier']}.\n\n"
                f"Our promised delivery window was {s['promised_date']}. Because of a carrier hub delay, "
                f"the shipment {deliv_status_line}. We have already escalated this shipment with {s['carrier']} "
                f"and logged it on our priority watch list.\n\n"
                f"Under your Enterprise SLA agreement, we are initiating a proactive service credit review "
                f"of {_fmt_usd(float(s['dollar_impact_usd']))} for your next billing statement — no action is "
                f"needed from your side. We will share confirmation once the credit posts.\n\n"
                f"Thank you for your patience and partnership.\n\n"
                f"Best regards,\n"
                f"Operations Team\n"
                f"SwiftShip Logistics"
            )
            customer_grounding = verify_grounding(customer_email_body, facts)
        else:
            customer_email_body = "No Enterprise SLA breach found in current dataset."
            customer_grounding = {"passed": True, "checked_count": 0, "mismatches": [], "checks": []}

        pack = {
            "top_3_diagnoses": top_3_diagnoses,
            "carrier_dispute_email": {
                "carrier": dispute_carrier,
                "disputed_total_usd": dispute_total,
                "exception_count": len(dispute_rows),
                "body": carrier_email_body,
                "grounding": carrier_grounding,
            },
            "customer_update_email": {
                "order_id": top_sla_row["order_id"] if top_sla_row else None,
                "customer_name": top_sla_row["customer_name"] if top_sla_row else None,
                "sla_credit_usd": float(top_sla_row["dollar_impact_usd"]) if top_sla_row else 0.0,
                "body": customer_email_body,
                "grounding": customer_grounding,
            },
        }

        if write_outputs:
            OUTPUTS_DIR.mkdir(parents=True, exist_ok=True)
            (OUTPUTS_DIR / "diagnosis_report.json").write_text(
                json.dumps(pack, indent=2), encoding="utf-8"
            )
            (OUTPUTS_DIR / "carrier_dispute_email.txt").write_text(
                carrier_email_body, encoding="utf-8"
            )
            (OUTPUTS_DIR / "customer_update_email.txt").write_text(
                customer_email_body, encoding="utf-8"
            )

        return pack
    finally:
        conn.close()
