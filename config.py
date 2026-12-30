"""Central configuration for SwiftShip Logistics reconciliation pipeline.

All business rules, exchange rates, tolerances, SLA penalties, and schema
aliases live in one place so every dollar calculation is deterministic,
auditable, and easy to explain during live debugging.
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
OUTPUTS_DIR = BASE_DIR / "outputs"
DB_PATH = BASE_DIR / "swiftship.db"

# Deterministic reference clock so dashboard numbers remain reproducible
# for reviewers regardless of when they open the deployed link.
REFERENCE_NOW_ISO = "2026-12-30T18:00:00Z"
REFERENCE_NOW = datetime(2026, 12, 30, 18, 0, 0, tzinfo=timezone.utc)

# Fixed FX table (converted strictly in code, never by an LLM).
FX_TO_USD: dict[str, float] = {
    "USD": 1.00,
    "EUR": 1.08,
    "GBP": 1.26,
    "INR": 0.012,
}

# Billing variance tolerance: invoice is flagged if overcharge exceeds
# max(BILLING_TOLERANCE_USD, BILLING_TOLERANCE_PCT * contracted_rate_usd).
BILLING_TOLERANCE_USD = 5.00
BILLING_TOLERANCE_PCT = 0.02

# Stalled shipment threshold while still in transit.
STALLED_HOURS_THRESHOLD = 48.0

# SLA breach contractual credit rules (percentage of order value, bounded).
SLA_PENALTY_RULES: dict[str, dict[str, float]] = {
    "Enterprise": {"pct": 0.15, "min": 250.0, "max": 1500.0},
    "Standard": {"pct": 0.05, "min": 75.0, "max": 400.0},
}

# Stalled shipment exposure estimate (clearly labeled as potential SLA risk).
STALLED_RISK_RULES: dict[str, dict[str, float]] = {
    "Enterprise": {"pct": 0.10, "min": 150.0, "max": 800.0},
    "Standard": {"pct": 0.05, "min": 50.0, "max": 250.0},
}

VALID_TIERS = {"Enterprise", "Standard"}
VALID_ERP_STATUSES = {"Active", "Shipped", "Delivered", "Cancelled"}
VALID_TRACKING_STATUSES = {
    "PickedUp",
    "InTransit",
    "Delayed",
    "OutForDelivery",
    "Delivered",
}
VALID_CARRIERS = {
    "SwiftAir Express",
    "ApexFreight",
    "CrestLine Freight",
    "VeloCargo",
}

# Carrier status aliases sometimes seen in dirty exports.
STATUS_ALIASES: dict[str, str] = {
    "pickedup": "PickedUp",
    "picked_up": "PickedUp",
    "picked up": "PickedUp",
    "intransit": "InTransit",
    "in_transit": "InTransit",
    "in transit": "InTransit",
    "delayed": "Delayed",
    "outfordelivery": "OutForDelivery",
    "out_for_delivery": "OutForDelivery",
    "out for delivery": "OutForDelivery",
    "delivered": "Delivered",
}

# Schema mapping: allows dirty ERP/tracking/billing batches with renamed columns.
ERP_COLUMN_ALIASES: dict[str, list[str]] = {
    "order_id": ["order_id", "order_ref", "ord_id", "order_number", "shipment_id"],
    "customer_name": ["customer_name", "client_name", "account_name", "customer"],
    "customer_tier": ["customer_tier", "tier", "account_tier", "service_tier"],
    "carrier": ["carrier", "carrier_code", "carrier_name", "shipping_carrier"],
    "promised_date": ["promised_date", "promised_delivery", "eta_promised", "sla_due_date", "due_date"],
    "order_value": ["order_value", "order_amt", "order_amount", "value", "order_value_usd"],
    "contracted_rate": ["contracted_rate", "contract_rate", "agreed_rate", "freight_rate", "contracted_rate_usd"],
    "currency": ["currency", "curr", "ccy"],
    "order_status": ["order_status", "status", "erp_status"],
    "order_date": ["order_date", "created_at", "created_date"],
}

TRACKING_KEY_ALIASES: dict[str, list[str]] = {
    "event_id": ["event_id", "webhook_id", "evt_id", "id"],
    "order_id": ["order_id", "order_ref", "shipment_id"],
    "carrier": ["carrier", "carrier_code", "carrier_name"],
    "status": ["status", "event_status", "milestone"],
    "event_timestamp": ["event_timestamp", "timestamp", "event_time", "occurred_at"],
    "location": ["location", "hub", "city", "facility"],
    "note": ["note", "message", "details", "description"],
}

BILLING_COLUMN_ALIASES: dict[str, list[str]] = {
    "invoice_id": ["invoice_id", "inv_id", "bill_id", "invoice_number"],
    "order_id": ["order_id", "order_ref", "shipment_id"],
    "carrier": ["carrier", "carrier_code", "carrier_name"],
    "invoice_date": ["invoice_date", "bill_date", "issued_at"],
    "invoiced_amount": ["invoiced_amount", "amount", "billed_amount", "charge_amount", "total"],
    "currency": ["currency", "curr", "ccy"],
    "charge_type": ["charge_type", "line_type", "type"],
    "notes": ["notes", "memo", "description"],
}

# Exact exception type labels used across backend and dashboard.
EXC_SLA = "SLA Breach"
EXC_OVERCHARGE = "Billing Overcharge"
EXC_STALLED = "Stalled Shipment"
EXC_ORPHAN_CONFLICT = "Orphan or Conflict"

# Carrier support contacts (fictional scenario emails for ready-to-send notices).
CARRIER_CONTACTS: dict[str, str] = {
    "SwiftAir Express": "billing-disputes@swiftair-example.com",
    "ApexFreight": "claims@apexfreight-example.com",
    "CrestLine Freight": "ar-reconciliation@crestline-example.com",
    "VeloCargo": "disputes@velocargo-example.com",
}
