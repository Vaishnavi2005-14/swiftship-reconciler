"""SQLite database schema and connection helpers for SwiftShip Reconciler."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from config import DB_PATH

SCHEMA_SQL = """
PRAGMA foreign_keys = OFF;

CREATE TABLE IF NOT EXISTS erp_orders (
    order_id            TEXT PRIMARY KEY,
    customer_name       TEXT NOT NULL,
    customer_tier       TEXT NOT NULL,
    carrier             TEXT NOT NULL,
    order_date          TEXT,
    promised_date       TEXT NOT NULL,
    order_value_usd     REAL NOT NULL,
    contracted_rate_usd REAL NOT NULL,
    original_currency   TEXT NOT NULL,
    original_value      REAL NOT NULL,
    original_contract   REAL NOT NULL,
    order_status        TEXT NOT NULL,
    source_batch        TEXT NOT NULL,
    ingested_at         TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS tracking_events (
    event_id            TEXT PRIMARY KEY,
    order_id            TEXT NOT NULL,
    carrier             TEXT NOT NULL,
    status              TEXT NOT NULL,
    event_timestamp     TEXT NOT NULL,
    location            TEXT,
    note                TEXT,
    source_batch        TEXT NOT NULL,
    ingested_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_tracking_order ON tracking_events(order_id);
CREATE INDEX IF NOT EXISTS idx_tracking_ts ON tracking_events(event_timestamp);

CREATE TABLE IF NOT EXISTS billing_invoices (
    invoice_id          TEXT PRIMARY KEY,
    order_id            TEXT NOT NULL,
    carrier             TEXT NOT NULL,
    invoice_date        TEXT,
    invoiced_amount_usd REAL NOT NULL,
    original_amount     REAL NOT NULL,
    original_currency   TEXT NOT NULL,
    fx_rate_used        REAL NOT NULL,
    charge_type         TEXT NOT NULL,
    notes               TEXT,
    source_batch        TEXT NOT NULL,
    ingested_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_billing_order ON billing_invoices(order_id);

CREATE TABLE IF NOT EXISTS quarantine (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    record_key          TEXT NOT NULL,
    source_system       TEXT NOT NULL,
    error_code          TEXT NOT NULL,
    reason              TEXT NOT NULL,
    raw_payload         TEXT NOT NULL,
    status              TEXT NOT NULL DEFAULT 'quarantined',
    source_batch        TEXT NOT NULL,
    ingested_at         TEXT NOT NULL,
    resolved_at         TEXT,
    UNIQUE(source_system, record_key)
);

CREATE TABLE IF NOT EXISTS exceptions (
    exception_id        TEXT PRIMARY KEY,
    order_id            TEXT NOT NULL,
    exception_type      TEXT NOT NULL,
    sub_type            TEXT NOT NULL,
    carrier             TEXT NOT NULL,
    customer_tier       TEXT NOT NULL,
    severity            TEXT NOT NULL,
    dollar_impact_usd   REAL NOT NULL,
    impact_basis        TEXT NOT NULL,
    contracted_usd      REAL,
    invoiced_usd        REAL,
    promised_date       TEXT,
    latest_event_ts     TEXT,
    summary             TEXT NOT NULL,
    root_cause          TEXT NOT NULL,
    recommended_action  TEXT NOT NULL,
    invoice_ids         TEXT,
    event_ids           TEXT,
    resolution_status   TEXT NOT NULL DEFAULT 'Open',
    detected_at         TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_exc_type ON exceptions(exception_type);
CREATE INDEX IF NOT EXISTS idx_exc_carrier ON exceptions(carrier);
CREATE INDEX IF NOT EXISTS idx_exc_order ON exceptions(order_id);

CREATE TABLE IF NOT EXISTS ingestion_runs (
    run_id              INTEGER PRIMARY KEY AUTOINCREMENT,
    source_system       TEXT NOT NULL,
    batch_name          TEXT NOT NULL,
    batch_hash          TEXT NOT NULL,
    total_rows          INTEGER NOT NULL,
    inserted_rows       INTEGER NOT NULL,
    duplicate_rows      INTEGER NOT NULL,
    quarantined_rows    INTEGER NOT NULL,
    schema_mapping_json TEXT,
    ran_at              TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    exception_id        TEXT NOT NULL,
    order_id            TEXT NOT NULL,
    action              TEXT NOT NULL,
    previous_status     TEXT NOT NULL,
    new_status          TEXT NOT NULL,
    actor               TEXT NOT NULL,
    note                TEXT,
    created_at          TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS meta (
    key                 TEXT PRIMARY KEY,
    value               TEXT NOT NULL
);
"""


def get_connection(db_path: Path | str = DB_PATH) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    return conn


def init_db(db_path: Path | str = DB_PATH, reset: bool = False) -> None:
    path = Path(db_path)
    if reset and path.exists():
        path.unlink()
    conn = get_connection(path)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.commit()
    finally:
        conn.close()
