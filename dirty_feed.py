"""Stretch Feature: Simulate a live dirty feed across all 3 systems.

Injects a fresh batch containing:
  - Renamed ERP columns (`order_ref`, `promised_delivery`, `client_name`, `freight_rate`)
  - A duplicate webhook event_id
  - An orphan invoice referencing a non-existent ERP order
  - One malformed ERP row (missing carrier) destined for quarantine
  - One new high-value rate overcharge order so dashboard KPIs visibly update live
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Any

from ingest import ingest_billing_rows, ingest_erp_rows, ingest_tracking_events
from reconcile import reconcile_all


def simulate_dirty_feed(db_path=None) -> dict[str, Any]:
    tag = uuid.uuid4().hex[:4].upper()
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    # Renamed columns intentionally test schema alias mapper!
    dirty_erp_batch = [
        {
            "order_ref": f"SS-L{tag}-1",
            "client_name": "Kestrel Biotech",
            "service_tier": "Enterprise",
            "shipping_carrier": "ApexFreight",
            "created_date": "12-18-2026",
            "promised_delivery": "2026-12-24",
            "order_amount": "$6,200.00",
            "freight_rate": "$820.00",
            "curr": "USD",
            "erp_status": "Delivered",
        },
        {
            # Missing carrier -> must go to quarantine, never crash!
            "order_ref": f"SS-L{tag}-BAD",
            "client_name": "Missing Carrier Inc",
            "service_tier": "Standard",
            "shipping_carrier": "",
            "created_date": "2026-12-20",
            "promised_delivery": "2026-12-26",
            "order_amount": "$1,500.00",
            "freight_rate": "$300.00",
            "curr": "USD",
            "erp_status": "Shipped",
        },
    ]

    dirty_tracking_batch = [
        {
            "event_id": f"EVT-L{tag}-1",
            "order_ref": f"SS-L{tag}-1",
            "carrier_name": "ApexFreight",
            "event_status": "Delivered",
            "event_time": "2026-12-26T15:30:00Z",  # 2 days late -> SLA breach!
            "hub": "Chicago Hub",
            "message": "Live dirty feed late delivery",
        },
        {
            # Duplicate webhook right inside the same batch
            "event_id": f"EVT-L{tag}-1",
            "order_ref": f"SS-L{tag}-1",
            "carrier_name": "ApexFreight",
            "event_status": "Delivered",
            "event_time": "2026-12-26T15:30:00Z",
            "hub": "Chicago Hub",
            "message": "Duplicate webhook retry",
        },
    ]

    dirty_billing_batch = [
        {
            # Mixed currency EUR overcharge!
            "inv_id": f"INV-L{tag}-1",
            "order_ref": f"SS-L{tag}-1",
            "carrier_name": "ApexFreight",
            "bill_date": "27/12/2026",
            "billed_amount": "€1,250.00",  # $1,350 USD vs $820 contracted -> $530 overcharge!
            "ccy": "EUR",
            "line_type": "freight",
            "memo": "Live feed unapproved surcharge",
        },
        {
            # Orphan invoice with no matching ERP order
            "inv_id": f"INV-L{tag}-ORP",
            "order_ref": f"SS-ORPH-{tag}",
            "carrier_name": "VeloCargo",
            "bill_date": "2026-12-28",
            "billed_amount": "$475.00",
            "ccy": "USD",
            "line_type": "freight",
            "memo": "Live orphan invoice",
        },
    ]

    batch_id = f"live_dirty_feed_{tag}"
    erp_res = ingest_erp_rows(dirty_erp_batch, batch_name=batch_id, db_path=db_path, now_iso=now_iso)
    trk_res = ingest_tracking_events(dirty_tracking_batch, batch_name=batch_id, db_path=db_path, now_iso=now_iso)
    inv_res = ingest_billing_rows(dirty_billing_batch, batch_name=batch_id, db_path=db_path, now_iso=now_iso)
    metrics = reconcile_all(db_path=db_path)

    return {
        "batch_id": batch_id,
        "erp": erp_res,
        "tracking": trk_res,
        "billing": inv_res,
        "schema_mapping_detected": erp_res["schema_mapping"],
        "metrics": metrics,
    }
