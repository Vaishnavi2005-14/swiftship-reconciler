"""Automated test suite for SwiftShip Logistics reconciliation pipeline."""

from __future__ import annotations

import json
from pathlib import Path

from config import DATA_DIR, EXC_ORPHAN_CONFLICT, EXC_OVERCHARGE, EXC_SLA, EXC_STALLED
from db import get_connection, init_db
from diagnose import build_allowed_facts, generate_diagnosis_pack, verify_grounding
from dirty_feed import simulate_dirty_feed
from generate_seed_data import generate_seed
from ingest import ingest_erp_rows, ingest_files, parse_money, replay_quarantined_record
from reconcile import reconcile_all


def _setup_temp_db(tmp_path: Path) -> Path:
    db_path = tmp_path / "test_swiftship.db"
    if not (DATA_DIR / "erp_orders.csv").exists():
        generate_seed(DATA_DIR)
    init_db(db_path, reset=True)
    return db_path


def test_seed_volume_and_idempotency(tmp_path: Path) -> None:
    db_path = _setup_temp_db(tmp_path)
    first = ingest_files(
        DATA_DIR / "erp_orders.csv",
        DATA_DIR / "tracking_events.json",
        DATA_DIR / "billing_invoices.csv",
        db_path=db_path,
    )
    assert first[0]["total"] >= 50
    assert first[1]["total"] >= 150
    assert first[2]["total"] >= 50
    assert first[0]["quarantined"] >= 1
    assert first[1]["quarantined"] >= 1
    assert first[2]["quarantined"] >= 1
    assert first[1]["duplicates"] >= 1  # Duplicate webhook event_ids skipped

    # Second run MUST insert 0 new rows and 0 new quarantined records
    second = ingest_files(
        DATA_DIR / "erp_orders.csv",
        DATA_DIR / "tracking_events.json",
        DATA_DIR / "billing_invoices.csv",
        db_path=db_path,
    )
    for res in second:
        assert res["inserted"] == 0
        assert res["quarantined"] == 0


def test_all_four_exception_types_and_exact_totals(tmp_path: Path) -> None:
    db_path = _setup_temp_db(tmp_path)
    ingest_files(
        DATA_DIR / "erp_orders.csv",
        DATA_DIR / "tracking_events.json",
        DATA_DIR / "billing_invoices.csv",
        db_path=db_path,
    )
    metrics = reconcile_all(db_path=db_path)
    types_present = {r["exception_type"] for r in metrics["by_type"]}
    assert {EXC_SLA, EXC_OVERCHARGE, EXC_STALLED, EXC_ORPHAN_CONFLICT}.issubset(types_present)
    assert metrics["total_at_risk_usd"] > 0
    assert len(metrics["top_3_fixes"]) == 3

    # Sum of carrier totals MUST equal sum of exception type totals (exact SQL consistency)
    sum_by_type = round(sum(r["total_usd"] for r in metrics["by_type"]), 2)
    sum_by_carrier = round(sum(r["total_usd"] for r in metrics["by_carrier"]), 2)
    assert abs(sum_by_type - metrics["total_at_risk_usd"]) <= 0.02
    assert abs(sum_by_carrier - metrics["total_at_risk_usd"]) <= 0.02


def test_currency_parsing_variants() -> None:
    amt, curr, err = parse_money("€2,277.78", "EUR")
    assert err is None and curr == "EUR" and amt == 2277.78

    amt, curr, err = parse_money("€950,00", "EUR")
    assert err is None and curr == "EUR" and amt == 950.00

    amt, curr, err = parse_money("INR 48,500", "INR")
    assert err is None and curr == "INR" and amt == 48500.0

    amt, curr, err = parse_money("TBD", "USD")
    assert amt is None and err is not None


def test_diagnosis_and_emails_pass_grounding(tmp_path: Path) -> None:
    db_path = _setup_temp_db(tmp_path)
    ingest_files(
        DATA_DIR / "erp_orders.csv",
        DATA_DIR / "tracking_events.json",
        DATA_DIR / "billing_invoices.csv",
        db_path=db_path,
    )
    reconcile_all(db_path=db_path)
    pack = generate_diagnosis_pack(db_path=db_path, use_llm=False, write_outputs=False)

    assert len(pack["top_3_diagnoses"]) == 3
    for d in pack["top_3_diagnoses"]:
        assert d["grounding"]["passed"], f"Failed grounding on {d['exception_id']}: {d['grounding']['mismatches']}"

    assert pack["carrier_dispute_email"]["grounding"]["passed"]
    assert pack["customer_update_email"]["grounding"]["passed"]

    # Negative test: verifier MUST catch a hallucinated order ID or dollar amount
    facts = build_allowed_facts(db_path=db_path)
    bad = verify_grounding("Order SS-99999 was overcharged by $12,345.67.", facts)
    assert not bad["passed"]
    assert len(bad["mismatches"]) == 2


def test_renamed_columns_and_quarantine_replay(tmp_path: Path) -> None:
    db_path = _setup_temp_db(tmp_path)
    res = ingest_erp_rows(
        [
            {
                "order_ref": "SS-RENAMED-1",
                "client_name": "Acme Labs",
                "service_tier": "Enterprise",
                "shipping_carrier": "",  # missing -> quarantine
                "promised_delivery": "2026-12-25",
                "order_amount": "$5,000.00",
                "freight_rate": "$700.00",
                "curr": "USD",
                "erp_status": "Shipped",
            }
        ],
        batch_name="renamed_test",
        db_path=db_path,
    )
    assert res["quarantined"] == 1
    assert res["schema_mapping"]["order_ref"] == "order_id"

    conn = get_connection(db_path)
    qrow = conn.execute("SELECT * FROM quarantine WHERE record_key = 'SS-RENAMED-1'").fetchone()
    conn.close()
    assert qrow is not None

    fixed = json.loads(qrow["raw_payload"])
    fixed["shipping_carrier"] = "ApexFreight"
    replay = replay_quarantined_record(int(qrow["id"]), fixed, db_path=db_path)
    assert replay["ok"] is True

    conn = get_connection(db_path)
    inserted = conn.execute("SELECT * FROM erp_orders WHERE order_id = 'SS-RENAMED-1'").fetchone()
    q_after = conn.execute("SELECT status FROM quarantine WHERE id = ?", (qrow["id"],)).fetchone()
    conn.close()
    assert inserted is not None and inserted["carrier"] == "ApexFreight"
    assert q_after["status"] == "replayed"


def test_dirty_feed_simulation_updates_db(tmp_path: Path) -> None:
    db_path = _setup_temp_db(tmp_path)
    ingest_files(
        DATA_DIR / "erp_orders.csv",
        DATA_DIR / "tracking_events.json",
        DATA_DIR / "billing_invoices.csv",
        db_path=db_path,
    )
    before = reconcile_all(db_path=db_path)
    feed = simulate_dirty_feed(db_path=db_path)
    after = feed["metrics"]

    assert after["total_orders"] == before["total_orders"] + 1
    assert after["quarantined_open"] == before["quarantined_open"] + 1
    assert after["total_at_risk_usd"] > before["total_at_risk_usd"]
    assert "order_ref" in feed["schema_mapping_detected"]
