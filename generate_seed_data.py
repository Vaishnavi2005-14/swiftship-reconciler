"""Deterministic generator for SwiftShip Logistics messy seed dataset.

Generates:
  - data/erp_orders.csv        (69 rows: 60 unique + 5 duplicate rows + 4 invalid -> quarantine)
  - data/tracking_events.json  (210+ webhooks: shuffled out of order, duplicates, orphans, invalid)
  - data/billing_invoices.csv  (72 rows: mixed currencies/formats, duplicates, cancelled bills, orphans, invalid)
"""

from __future__ import annotations

import csv
import json
import random
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config import DATA_DIR, FX_TO_USD, REFERENCE_NOW

RNG = random.Random(42)

CUSTOMERS = [
    ("Meridian MedTech", "Enterprise"),
    ("Northstar Retail Group", "Enterprise"),
    ("Helios Semiconductors", "Enterprise"),
    ("Vanguard Industrial", "Enterprise"),
    ("Cobalt Foods Corp", "Enterprise"),
    ("Summit Auto Parts", "Enterprise"),
    ("Redwood Apparel Co", "Standard"),
    ("Harbor Home Goods", "Standard"),
    ("Pinecrest Office", "Standard"),
    ("Beacon Electronics", "Standard"),
    ("Cascade Packaging", "Standard"),
    ("Oakridge Pharma", "Standard"),
    ("Silverline Tools", "Standard"),
    ("Clearview Optics", "Standard"),
]

CARRIERS = [
    "SwiftAir Express",
    "ApexFreight",
    "CrestLine Freight",
    "VeloCargo",
]

HUBS = [
    "Chicago Hub",
    "Newark Sort Center",
    "Dallas Freight Terminal",
    "Atlanta Distribution",
    "Memphis Air Gate",
    "Seattle West Hub",
    "Los Angeles Port",
    "Denver Cross-Dock",
]


def _fmt_date_mixed(dt: datetime, style: int) -> str:
    """Emit intentionally mixed but unambiguous date formats."""
    m = style % 5
    if m == 0:
        return dt.strftime("%Y-%m-%d")
    if m == 1:
        return dt.strftime("%d/%m/%Y")
    if m == 2:
        return dt.strftime("%m-%d-%Y")
    if m == 3:
        return dt.strftime("%b %d, %Y")
    return dt.strftime("%Y/%m/%d")


def _fmt_money_mixed(amount_usd: float, currency: str, style: int) -> str:
    """Convert USD amount to target currency and format messily."""
    rate = FX_TO_USD[currency]
    local_amt = round(amount_usd / rate, 2)
    m = style % 4
    if currency == "USD":
        if m == 0:
            return f"${local_amt:,.2f}"
        if m == 1:
            return f"{local_amt:.2f}"
        if m == 2:
            return f"USD {local_amt:,.2f}"
        return f"$ {local_amt:.2f}"
    if currency == "EUR":
        if m % 2 == 0:
            return f"€{local_amt:,.2f}"
        return f"EUR {local_amt:.2f}"
    if currency == "GBP":
        if m % 2 == 0:
            return f"£{local_amt:,.2f}"
        return f"GBP {local_amt:.2f}"
    # INR
    return f"INR {local_amt:,.0f}" if m % 2 == 0 else f"₹{local_amt:,.2f}"


def generate_seed(output_dir: Path = DATA_DIR) -> dict[str, int]:
    output_dir.mkdir(parents=True, exist_ok=True)
    erp_rows: list[dict[str, str]] = []
    tracking_events: list[dict[str, str]] = []
    invoice_rows: list[dict[str, str]] = []

    evt_counter = 10001
    inv_counter = 5001

    def next_evt_id() -> str:
        nonlocal evt_counter
        eid = f"EVT-{evt_counter}"
        evt_counter += 1
        return eid

    def next_inv_id() -> str:
        nonlocal inv_counter
        iid = f"INV-{inv_counter}"
        inv_counter += 1
        return iid

    # Assign 60 clean order scenarios deterministically
    # Scenarios:
    #  1..30  : Healthy delivered on-time orders
    # 31..36  : Enterprise SLA breaches (4 delivered late, 2 past promised & still in transit)
    # 37..40  : Standard SLA breaches (3 delivered late, 1 past promised & still in transit)
    # 41..47  : Billing rate overcharges (heavy on ApexFreight, includes EUR/GBP/INR invoices)
    # 48..49  : Duplicate invoices (two different invoice_ids billing same order_id)
    # 50..51  : Cancelled orders billed by carrier (one also shipped = status conflict!)
    # 52..57  : Stalled shipments (>48h stale while still in transit)
    # 58..60  : Clean active in-transit orders (updated recently <24h, not yet due)

    for idx in range(1, 61):
        order_id = f"SS-{1000 + idx}"

        # Pick customer & tier deliberately to match scenario
        if 31 <= idx <= 36 or idx in (41, 42, 43, 48, 52, 53, 54):
            cust_name, tier = RNG.choice([c for c in CUSTOMERS if c[1] == "Enterprise"])
        elif 37 <= idx <= 40:
            cust_name, tier = RNG.choice([c for c in CUSTOMERS if c[1] == "Standard"])
        else:
            cust_name, tier = RNG.choice(CUSTOMERS)

        # Skew carriers realistically so ApexFreight clearly drives billing disputes
        # and SwiftAir Express drives Enterprise SLA breaches.
        if idx in (41, 42, 43, 44, 48, 49):
            carrier = "ApexFreight"
        elif idx in (31, 32, 33, 34, 52):
            carrier = "SwiftAir Express"
        elif idx in (35, 36, 45, 50, 53, 54):
            carrier = "CrestLine Freight"
        elif idx in (37, 38, 46, 47, 51, 55, 56, 57):
            carrier = "VeloCargo"
        else:
            carrier = CARRIERS[idx % len(CARRIERS)]

        # Currencies for ERP order & billing
        if idx in (41, 44, 15, 22):
            erp_curr = "EUR"
        elif idx in (42, 45, 19):
            erp_curr = "GBP"
        elif idx in (43, 46, 25, 28):
            erp_curr = "INR"
        else:
            erp_curr = "USD"

        if tier == "Enterprise":
            order_value_usd = round(RNG.uniform(4200, 9800), 2)
            contracted_rate_usd = round(RNG.uniform(620, 1450), 2)
        else:
            order_value_usd = round(RNG.uniform(1100, 3800), 2)
            contracted_rate_usd = round(RNG.uniform(240, 680), 2)

        # Set specific clean anchor values for headline Top-3 stories
        if idx == 31:
            order_value_usd = 8400.00
            contracted_rate_usd = 1120.00
            cust_name, tier, carrier = "Meridian MedTech", "Enterprise", "SwiftAir Express"
        elif idx == 41:
            order_value_usd = 7900.00
            contracted_rate_usd = 980.00
            cust_name, tier, carrier = "Helios Semiconductors", "Enterprise", "ApexFreight"
            erp_curr = "EUR"
        elif idx == 42:
            order_value_usd = 6850.00
            contracted_rate_usd = 860.00
            cust_name, tier, carrier = "Northstar Retail Group", "Enterprise", "ApexFreight"
            erp_curr = "GBP"
        elif idx == 50:
            order_value_usd = 3200.00
            contracted_rate_usd = 640.00
            cust_name, tier, carrier = "Vanguard Industrial", "Enterprise", "CrestLine Freight"

        # Dates anchored relative to REFERENCE_NOW (2026-12-30 18:00 UTC)
        order_dt = REFERENCE_NOW - timedelta(days=RNG.randint(12, 24))
        promised_dt = order_dt + timedelta(days=RNG.randint(4, 6))
        order_status = "Delivered"

        if 31 <= idx <= 34:
            # Delivered late (Enterprise SLA breach)
            promised_dt = datetime(2026, 12, 21 + (idx - 31), 23, 59, 0, tzinfo=timezone.utc)
            order_dt = promised_dt - timedelta(days=5)
            deliv_dt = promised_dt + timedelta(hours=RNG.randint(28, 76))
            if idx == 31:
                deliv_dt = datetime(2026, 12, 24, 14, 30, 0, tzinfo=timezone.utc)
            order_status = "Delivered"
            tracking_seq = [
                ("PickedUp", order_dt + timedelta(hours=6)),
                ("InTransit", order_dt + timedelta(days=2)),
                ("Delayed", promised_dt - timedelta(hours=8)),
                ("OutForDelivery", deliv_dt - timedelta(hours=6)),
                ("Delivered", deliv_dt),
            ]
        elif idx in (35, 36):
            # Past promised date and STILL NOT delivered (Enterprise SLA breach + likely stalled)
            promised_dt = datetime(2026, 12, 26 + (idx - 35), 23, 59, 0, tzinfo=timezone.utc)
            order_dt = promised_dt - timedelta(days=5)
            order_status = "Shipped"
            tracking_seq = [
                ("PickedUp", order_dt + timedelta(hours=5)),
                ("InTransit", promised_dt - timedelta(days=2)),
                ("Delayed", REFERENCE_NOW - timedelta(hours=58 + (idx - 35) * 14)),
            ]
        elif 37 <= idx <= 39:
            # Delivered late (Standard SLA breach)
            promised_dt = datetime(2026, 12, 22 + (idx - 37), 23, 59, 0, tzinfo=timezone.utc)
            order_dt = promised_dt - timedelta(days=4)
            deliv_dt = promised_dt + timedelta(hours=RNG.randint(20, 52))
            order_status = "Delivered"
            tracking_seq = [
                ("PickedUp", order_dt + timedelta(hours=8)),
                ("InTransit", order_dt + timedelta(days=2)),
                ("OutForDelivery", deliv_dt - timedelta(hours=5)),
                ("Delivered", deliv_dt),
            ]
        elif idx == 40:
            # Standard past promised still undelivered
            promised_dt = datetime(2026, 12, 27, 23, 59, 0, tzinfo=timezone.utc)
            order_dt = promised_dt - timedelta(days=5)
            order_status = "Shipped"
            tracking_seq = [
                ("PickedUp", order_dt + timedelta(hours=6)),
                ("InTransit", REFERENCE_NOW - timedelta(hours=62)),
            ]
        elif 50 <= idx <= 51:
            # Cancelled orders in ERP
            order_dt = datetime(2026, 12, 16 + (idx - 50), 10, 0, 0, tzinfo=timezone.utc)
            promised_dt = order_dt + timedelta(days=5)
            order_status = "Cancelled"
            if idx == 50:
                # Contradictory conflict: ERP says Cancelled, carrier actually picked up & delivered!
                tracking_seq = [
                    ("PickedUp", order_dt + timedelta(hours=12)),
                    ("InTransit", order_dt + timedelta(days=2)),
                    ("Delivered", order_dt + timedelta(days=4, hours=3)),
                ]
            else:
                tracking_seq = []
        elif 52 <= idx <= 57:
            # Stalled shipments (>48h silent while still in transit, promised date still upcoming or near)
            order_dt = REFERENCE_NOW - timedelta(days=6)
            promised_dt = REFERENCE_NOW + timedelta(days=2)
            order_status = "Shipped"
            silent_hours = 54 + (idx - 52) * 12  # 54h to 114h
            tracking_seq = [
                ("PickedUp", order_dt + timedelta(hours=4)),
                ("InTransit", REFERENCE_NOW - timedelta(hours=silent_hours)),
            ]
        elif 58 <= idx <= 60:
            # Active healthy in-transit orders (updated recently <20h ago)
            order_dt = REFERENCE_NOW - timedelta(days=2)
            promised_dt = REFERENCE_NOW + timedelta(days=3)
            order_status = "Shipped"
            tracking_seq = [
                ("PickedUp", order_dt + timedelta(hours=4)),
                ("InTransit", REFERENCE_NOW - timedelta(hours=6 + idx - 58)),
            ]
        else:
            # Healthy delivered on-time orders (including billing overcharge orders 41..49)
            promised_dt = datetime(2026, 12, 18 + (idx % 10), 23, 59, 0, tzinfo=timezone.utc)
            order_dt = promised_dt - timedelta(days=5)
            deliv_dt = promised_dt - timedelta(hours=RNG.randint(4, 30))
            order_status = "Delivered"
            tracking_seq = [
                ("PickedUp", order_dt + timedelta(hours=6)),
                ("InTransit", order_dt + timedelta(days=2)),
                ("OutForDelivery", deliv_dt - timedelta(hours=5)),
                ("Delivered", deliv_dt),
            ]
            # Inject 1 contradictory post-delivery event on SS-1012
            if idx == 12:
                tracking_seq.append(("InTransit", deliv_dt + timedelta(hours=18)))

        # Emit ERP row (mixed formats!)
        erp_rows.append(
            {
                "order_id": order_id,
                "customer_name": cust_name,
                "customer_tier": tier,
                "carrier": carrier,
                "order_date": _fmt_date_mixed(order_dt, idx),
                "promised_date": _fmt_date_mixed(promised_dt, idx + 1),
                "order_value": f"{round(order_value_usd / FX_TO_USD[erp_curr], 2):.2f}",
                "contracted_rate": f"{round(contracted_rate_usd / FX_TO_USD[erp_curr], 2):.2f}",
                "currency": erp_curr,
                "order_status": order_status,
            }
        )

        # Emit tracking events
        for step_i, (st, ts) in enumerate(tracking_seq):
            hub = HUBS[(idx + step_i) % len(HUBS)]
            evt_id = next_evt_id()
            # Vary timestamp format slightly
            if step_i % 3 == 0:
                ts_str = ts.strftime("%Y-%m-%dT%H:%M:%SZ")
            elif step_i % 3 == 1:
                ts_str = ts.strftime("%Y-%m-%d %H:%M:%S")
            else:
                ts_str = ts.strftime("%d/%m/%Y %H:%M")
            tracking_events.append(
                {
                    "event_id": evt_id,
                    "order_id": order_id,
                    "carrier": carrier,
                    "status": st,
                    "event_timestamp": ts_str,
                    "location": hub,
                    "note": (
                        "Carrier webhook delayed after hub scan"
                        if st == "Delayed"
                        else f"Automated scan at {hub}"
                    ),
                }
            )
            # Duplicate webhook injection (same event_id repeated)
            if idx in (3, 9, 14, 21, 31, 37, 41, 48, 52) and step_i == 1:
                tracking_events.append(dict(tracking_events[-1]))
            if idx in (5, 18, 33, 44, 55) and step_i == 0:
                tracking_events.append(dict(tracking_events[-1]))

        # Emit billing invoice(s) — skip 58..60 (still unbilled active orders)
        if idx <= 57:
            inv_id = next_inv_id()
            inv_dt = order_dt + timedelta(days=3)
            bill_curr = erp_curr
            invoiced_usd = contracted_rate_usd
            charge_type = "freight"
            notes = "Standard freight charge"

            if idx == 41:
                invoiced_usd = contracted_rate_usd + 1480.00  # Headline ApexFreight EUR overcharge!
                notes = "Fuel + detention + peak surcharge (unapproved)"
                bill_curr = "EUR"
            elif idx == 42:
                invoiced_usd = contracted_rate_usd + 1240.00  # Headline ApexFreight GBP overcharge!
                notes = "Re-weigh adjustment & priority fee"
                bill_curr = "GBP"
            elif idx == 43:
                invoiced_usd = contracted_rate_usd + 890.00
                notes = "Zone reclassification surcharge"
                bill_curr = "INR"
            elif idx == 44:
                invoiced_usd = contracted_rate_usd + 675.00
                notes = "Manual handling surcharge"
                bill_curr = "EUR"
            elif idx == 45:
                invoiced_usd = contracted_rate_usd + 540.00
                notes = "Residential liftgate fee"
                bill_curr = "GBP"
            elif idx == 46:
                invoiced_usd = contracted_rate_usd + 410.00
                notes = "After-hours delivery surcharge"
                bill_curr = "INR"
            elif idx == 47:
                invoiced_usd = contracted_rate_usd + 295.00
                notes = "Fuel index variance"
                bill_curr = "USD"
            elif idx == 50:
                invoiced_usd = 640.00
                notes = "Freight billed despite ERP cancellation"
            elif idx == 51:
                invoiced_usd = 485.00
                notes = "Carrier billed cancelled booking"
            elif idx in (2, 7, 16):
                # Tiny harmless rounding variance (< $5 / < 2% tolerance) -> should NOT flag!
                invoiced_usd = round(contracted_rate_usd + 2.40, 2)
                notes = "Minor currency rounding within tolerance"

            invoice_rows.append(
                {
                    "invoice_id": inv_id,
                    "order_id": order_id,
                    "carrier": carrier,
                    "invoice_date": _fmt_date_mixed(inv_dt, idx + 2),
                    "invoiced_amount": _fmt_money_mixed(invoiced_usd, bill_curr, idx),
                    "currency": bill_curr,
                    "charge_type": charge_type,
                    "notes": notes,
                }
            )

            # Duplicate invoice (DIFFERENT invoice_id billing the same order_id!)
            if idx in (48, 49):
                dup_bill_id = next_inv_id()
                invoice_rows.append(
                    {
                        "invoice_id": dup_bill_id,
                        "order_id": order_id,
                        "carrier": carrier,
                        "invoice_date": _fmt_date_mixed(inv_dt + timedelta(days=2), idx + 3),
                        "invoiced_amount": _fmt_money_mixed(contracted_rate_usd, "USD", idx + 1),
                        "currency": "USD",
                        "charge_type": "freight_duplicate",
                        "notes": "Re-billed shipment without voiding original invoice",
                    }
                )

            # Exact duplicate ledger row (SAME invoice_id retry -> deduped at ingestion!)
            if idx in (4, 11, 23, 41):
                invoice_rows.append(dict(invoice_rows[-1]))

    # Duplicate ERP rows (5 exact retries -> must dedupe on ingestion)
    for dup_idx in (0, 6, 12, 30, 40):
        erp_rows.append(dict(erp_rows[dup_idx]))

    # Malformed ERP rows (4 -> must go to QUARANTINE with exact reason)
    erp_rows.extend(
        [
            {
                "order_id": "SS-9001",
                "customer_name": "Delta Logistics Buyer",
                "customer_tier": "Enterprise",
                "carrier": "",  # Missing carrier code!
                "order_date": "2026-12-18",
                "promised_date": "2026-12-24",
                "order_value": "5100.00",
                "contracted_rate": "780.00",
                "currency": "USD",
                "order_status": "Shipped",
            },
            {
                "order_id": "SS-9002",
                "customer_name": "Orion Supply",
                "customer_tier": "Standard",
                "carrier": "VeloCargo",
                "order_date": "2026-12-19",
                "promised_date": "32/13/2026",  # Invalid date!
                "order_value": "2400.00",
                "contracted_rate": "410.00",
                "currency": "USD",
                "order_status": "Active",
            },
            {
                "order_id": "SS-9003",
                "customer_name": "Vertex Retail",
                "customer_tier": "Standard",
                "carrier": "SwiftAir Express",
                "order_date": "2026-12-20",
                "promised_date": "2026-12-26",
                "order_value": "-450.00",  # Invalid negative value!
                "contracted_rate": "300.00",
                "currency": "USD",
                "order_status": "Active",
            },
            {
                "order_id": "SS-9004",
                "customer_name": "Nimbus Corp",
                "customer_tier": "Platinum+",  # Invalid tier!
                "carrier": "CrestLine Freight",
                "order_date": "2026-12-21",
                "promised_date": "2026-12-27",
                "order_value": "3900.00",
                "contracted_rate": "520.00",
                "currency": "USD",
                "order_status": "Shipped",
            },
        ]
    )

    # Orphan tracking events (6 webhooks pointing to non-existent ERP orders)
    orphan_tracking = [
        ("SS-7701", "SwiftAir Express", "PickedUp", "2026-12-22T09:15:00Z"),
        ("SS-7701", "SwiftAir Express", "InTransit", "2026-12-23T14:40:00Z"),
        ("SS-7702", "ApexFreight", "Delivered", "2026-12-24T17:10:00Z"),
        ("SS-7703", "CrestLine Freight", "Delayed", "2026-12-25T11:30:00Z"),
        ("SS-7704", "VeloCargo", "OutForDelivery", "2026-12-26T08:00:00Z"),
        ("SS-7704", "VeloCargo", "Delivered", "2026-12-26T16:20:00Z"),
    ]
    for oid, carr, st, ts in orphan_tracking:
        tracking_events.append(
            {
                "event_id": next_evt_id(),
                "order_id": oid,
                "carrier": carr,
                "status": st,
                "event_timestamp": ts,
                "location": "Unmapped Hub",
                "note": "Webhook received with no matching ERP order",
            }
        )

    # Malformed tracking events (4 -> QUARANTINE)
    tracking_events.extend(
        [
            {
                "event_id": "",
                "order_id": "SS-1010",
                "carrier": "ApexFreight",
                "status": "InTransit",
                "event_timestamp": "2026-12-22T12:00:00Z",
                "location": "Chicago Hub",
                "note": "Missing event_id",
            },
            {
                "event_id": "EVT-BAD-01",
                "order_id": "SS-1011",
                "carrier": "VeloCargo",
                "status": "Teleported",
                "event_timestamp": "2026-12-23T12:00:00Z",
                "location": "Denver Cross-Dock",
                "note": "Invalid status value",
            },
            {
                "event_id": "EVT-BAD-02",
                "order_id": "SS-1012",
                "carrier": "SwiftAir Express",
                "status": "InTransit",
                "event_timestamp": "not-a-timestamp",
                "location": "Memphis Air Gate",
                "note": "Corrupt timestamp string",
            },
            {
                "event_id": "EVT-BAD-03",
                "order_id": "",
                "carrier": "CrestLine Freight",
                "status": "PickedUp",
                "event_timestamp": "2026-12-24T10:00:00Z",
                "location": "Atlanta Distribution",
                "note": "Missing order_id",
            },
        ]
    )

    # Shuffle tracking events deterministically so they arrive OUT OF ORDER
    RNG.shuffle(tracking_events)

    # Orphan invoices (3 invoices pointing to non-existent ERP orders)
    orphan_invoices = [
        ("INV-8801", "SS-8801", "ApexFreight", "2026-12-20", "$1,120.00", "USD", "freight", "Unmatched shipment charge"),
        ("INV-8802", "SS-8802", "CrestLine Freight", "2026-12-22", "€720.00", "EUR", "freight", "No corresponding ERP booking"),
        ("INV-8803", "SS-8803", "VeloCargo", "2026-12-24", "$690.00", "USD", "detention", "Standalone carrier detention fee"),
    ]
    for iid, oid, carr, idt, amt, cur, ctype, note in orphan_invoices:
        invoice_rows.append(
            {
                "invoice_id": iid,
                "order_id": oid,
                "carrier": carr,
                "invoice_date": idt,
                "invoiced_amount": amt,
                "currency": cur,
                "charge_type": ctype,
                "notes": note,
            }
        )

    # Malformed invoice rows (3 -> QUARANTINE)
    invoice_rows.extend(
        [
            {
                "invoice_id": "INV-9901",
                "order_id": "SS-1020",
                "carrier": "ApexFreight",
                "invoice_date": "2026-12-23",
                "invoiced_amount": "TBD",
                "currency": "USD",
                "charge_type": "freight",
                "notes": "Pending rate sheet",
            },
            {
                "invoice_id": "INV-9902",
                "order_id": "SS-1021",
                "carrier": "SwiftAir Express",
                "invoice_date": "2026-12-24",
                "invoiced_amount": "450.00",
                "currency": "XYZ",
                "charge_type": "freight",
                "notes": "Unsupported currency code",
            },
            {
                "invoice_id": "INV-9903",
                "order_id": "",
                "carrier": "VeloCargo",
                "invoice_date": "2026-12-25",
                "invoiced_amount": "$310.00",
                "currency": "USD",
                "charge_type": "surcharge",
                "notes": "Missing order reference",
            },
        ]
    )

    # Write CSV / JSON files
    erp_path = output_dir / "erp_orders.csv"
    with erp_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "order_id",
                "customer_name",
                "customer_tier",
                "carrier",
                "order_date",
                "promised_date",
                "order_value",
                "contracted_rate",
                "currency",
                "order_status",
            ],
        )
        writer.writeheader()
        writer.writerows(erp_rows)

    trk_path = output_dir / "tracking_events.json"
    with trk_path.open("w", encoding="utf-8") as f:
        json.dump(tracking_events, f, indent=2)

    inv_path = output_dir / "billing_invoices.csv"
    with inv_path.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(
            f,
            fieldnames=[
                "invoice_id",
                "order_id",
                "carrier",
                "invoice_date",
                "invoiced_amount",
                "currency",
                "charge_type",
                "notes",
            ],
        )
        writer.writeheader()
        writer.writerows(invoice_rows)

    return {
        "erp_rows": len(erp_rows),
        "tracking_events": len(tracking_events),
        "invoice_rows": len(invoice_rows),
    }


if __name__ == "__main__":
    counts = generate_seed()
    print(f"Generated seed data: {counts}")
