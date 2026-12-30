"""End-to-end CLI pipeline runner (supports idempotency verification!).

Usage:
    python run_pipeline.py --reset
    python run_pipeline.py          # Re-run to verify 0 duplicate inserts
"""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from config import DATA_DIR, DB_PATH
from db import init_db
from diagnose import generate_diagnosis_pack
from generate_seed_data import generate_seed
from ingest import ingest_files
from reconcile import reconcile_all


def run_full_pipeline(reset: bool = False, db_path: Path = DB_PATH) -> dict:
    if reset or not (DATA_DIR / "erp_orders.csv").exists():
        seed_counts = generate_seed(DATA_DIR)
        print(f"[SEED] Generated: {seed_counts}")

    init_db(db_path=db_path, reset=reset)

    ingest_results = ingest_files(
        DATA_DIR / "erp_orders.csv",
        DATA_DIR / "tracking_events.json",
        DATA_DIR / "billing_invoices.csv",
        db_path=db_path,
    )
    print("\n[INGEST]")
    for r in ingest_results:
        print(
            f"  {r['source']:8s} | total={r['total']:3d} | inserted={r['inserted']:3d} "
            f"| duplicates={r['duplicates']:2d} | quarantined={r['quarantined']:2d}"
        )

    metrics = reconcile_all(db_path=db_path)
    print("\n[RECONCILE SUMMARY]")
    print(f"  Orders: {metrics['total_orders']} ({metrics['active_orders']} active) | Events: {metrics['total_events']} | Invoices: {metrics['total_invoices']}")
    print(f"  Quarantined (open): {metrics['quarantined_open']} | SLA Breach Rate: {metrics['sla_breach_rate_pct']}% ({metrics['sla_count']} orders)")
    print(f"  Total $ at Risk: ${metrics['total_at_risk_usd']:,.2f} | Billing Overcharges: ${metrics['overcharge_total_usd']:,.2f}")

    print("\n[BY EXCEPTION TYPE]")
    for row in metrics["by_type"]:
        print(f"  {row['exception_type']:20s} | count={row['count']:2d} | ${row['total_usd']:,.2f}")

    print("\n[BY CARRIER]")
    for row in metrics["by_carrier"]:
        print(f"  {row['carrier']:20s} | count={row['count']:2d} | ${row['total_usd']:,.2f}")

    print("\n[TOP 3 FIXES]")
    for f in metrics["top_3_fixes"]:
        print(f"  #{f['rank']} ${f['dollar_value_usd']:,.2f} — {f['fix_title']} ({f['count']} exceptions)")

    pack = generate_diagnosis_pack(db_path=db_path, use_llm=False, write_outputs=True)
    print("\n[GROUNDING CHECKS]")
    for d in pack["top_3_diagnoses"]:
        print(f"  Top Exc {d['exception_id']}: passed={d['grounding']['passed']} ({d['grounding']['checked_count']} tokens)")
    print(f"  Carrier Dispute Email: passed={pack['carrier_dispute_email']['grounding']['passed']} ({pack['carrier_dispute_email']['grounding']['checked_count']} tokens)")
    print(f"  Customer Update Email: passed={pack['customer_update_email']['grounding']['passed']} ({pack['customer_update_email']['grounding']['checked_count']} tokens)")

    return {"ingest": ingest_results, "metrics": metrics, "diagnosis": pack}


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--reset", action="store_true", help="Regenerate seed data and reset SQLite DB")
    args = parser.parse_args()
    run_full_pipeline(reset=args.reset)
