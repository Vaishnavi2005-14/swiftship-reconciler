"""Idempotent, fault-tolerant ingestion for ERP, Tracking, and Billing feeds.

Key guarantees:
  1. Safe to run twice: deterministic primary keys prevent duplicate inserts.
  2. Quarantine, never drop: malformed records are stored with exact error codes & reasons.
  3. Schema alias mapping: accepts renamed columns (e.g. `order_ref` -> `order_id`).
  4. Strict format parsing: explicit date formats (no silent DD/MM vs MM/DD swaps)
     and multi-currency normalization in code (never by an LLM).
"""

from __future__ import annotations

import csv
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from config import (
    BILLING_COLUMN_ALIASES,
    ERP_COLUMN_ALIASES,
    FX_TO_USD,
    REFERENCE_NOW_ISO,
    STATUS_ALIASES,
    TRACKING_KEY_ALIASES,
    VALID_ERP_STATUSES,
    VALID_TIERS,
)
from db import get_connection


def _hash_payload(obj: Any) -> str:
    raw = json.dumps(obj, sort_keys=True, default=str).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()[:16]


def _normalize_row_keys(
    raw_row: dict[str, Any], aliases: dict[str, list[str]]
) -> tuple[dict[str, Any], dict[str, str]]:
    """Map incoming columns/keys to canonical names; return (normalized, mapping_used)."""
    lower_lookup = {str(k).strip().lower(): k for k in raw_row.keys()}
    normalized: dict[str, Any] = {}
    mapping_used: dict[str, str] = {}

    for canonical, candidates in aliases.items():
        for cand in candidates:
            if cand.lower() in lower_lookup:
                orig_key = lower_lookup[cand.lower()]
                normalized[canonical] = raw_row[orig_key]
                if orig_key != canonical:
                    mapping_used[orig_key] = canonical
                break
    return normalized, mapping_used


def parse_date_strict(raw: Any, end_of_day: bool = False) -> tuple[str | None, str | None]:
    """Parse supported date/timestamp formats cleanly into UTC ISO-8601 string."""
    if raw is None:
        return None, "missing date value"
    s = str(raw).strip()
    if not s:
        return None, "empty date value"

    # Explicit unambiguous format list
    formats_with_time = [
        "%Y-%m-%dT%H:%M:%SZ",
        "%Y-%m-%dT%H:%M:%S%z",
        "%Y-%m-%dT%H:%M:%S",
        "%Y-%m-%d %H:%M:%S",
        "%d/%m/%Y %H:%M",
        "%d/%m/%Y %H:%M:%S",
        "%m-%d-%Y %H:%M",
    ]
    for fmt in formats_with_time:
        try:
            dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            else:
                dt = dt.astimezone(timezone.utc)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), None
        except ValueError:
            continue

    formats_date_only = [
        "%Y-%m-%d",
        "%d/%m/%Y",
        "%m-%d-%Y",
        "%Y/%m/%d",
        "%b %d, %Y",
        "%d %b %Y",
    ]
    for fmt in formats_date_only:
        try:
            dt = datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
            if end_of_day:
                dt = dt.replace(hour=23, minute=59, second=59)
            return dt.strftime("%Y-%m-%dT%H:%M:%SZ"), None
        except ValueError:
            continue

    return None, f"unparseable date format: '{s}'"


def parse_money(raw: Any, fallback_currency: str = "USD") -> tuple[float | None, str | None, str | None]:
    """Extract numeric amount and detected currency code from messy money strings."""
    if raw is None:
        return None, None, "missing amount"
    s = str(raw).strip()
    if not s:
        return None, None, "empty amount"

    # Detect currency symbols / codes embedded in string
    detected = None
    upper = s.upper()
    if "€" in s or "EUR" in upper:
        detected = "EUR"
    elif "£" in s or "GBP" in upper:
        detected = "GBP"
    elif "₹" in s or "INR" in upper or "RS." in upper:
        detected = "INR"
    elif "$" in s or "USD" in upper:
        detected = "USD"

    curr = (fallback_currency or "").strip().upper() or detected or "USD"
    if detected and fallback_currency and curr != detected:
        # Prefer explicit currency column if valid, else detected symbol
        if curr not in FX_TO_USD:
            curr = detected

    if curr not in FX_TO_USD:
        return None, None, f"unsupported currency: '{curr}'"

    # Strip currency tokens & symbols, preserve digits, minus, dot, comma
    cleaned = re.sub(r"[^0-9,.\-]", "", s)
    if not cleaned or cleaned in {"-", ".", ","}:
        return None, None, f"non-numeric amount: '{s}'"

    # Handle European decimal comma (e.g. "950,00" vs "1,240.50")
    if "," in cleaned and "." in cleaned:
        if cleaned.rfind(",") > cleaned.rfind("."):
            cleaned = cleaned.replace(".", "").replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")
    elif "," in cleaned:
        parts = cleaned.split(",")
        if len(parts) == 2 and len(parts[1]) == 2:
            cleaned = cleaned.replace(",", ".")
        else:
            cleaned = cleaned.replace(",", "")

    try:
        amt = float(cleaned)
    except ValueError:
        return None, None, f"could not convert amount: '{s}'"

    if amt < 0:
        return None, None, f"negative amount not allowed: {amt}"

    return round(amt, 2), curr, None


def _quarantine_record(
    conn,
    record_key: str,
    source_system: str,
    error_code: str,
    reason: str,
    raw_payload: dict[str, Any],
    batch_name: str,
    now_iso: str,
) -> bool:
    """Insert malformed record into quarantine idempotently. Returns True if newly added."""
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO quarantine
            (record_key, source_system, error_code, reason, raw_payload, status, source_batch, ingested_at)
        VALUES (?, ?, ?, ?, ?, 'quarantined', ?, ?)
        """,
        (
            record_key,
            source_system,
            error_code,
            reason,
            json.dumps(raw_payload, default=str),
            batch_name,
            now_iso,
        ),
    )
    return cur.rowcount > 0


def ingest_erp_rows(
    rows: list[dict[str, Any]],
    batch_name: str = "erp_orders.csv",
    db_path=None,
    now_iso: str = REFERENCE_NOW_ISO,
) -> dict[str, Any]:
    """Ingest a list of raw ERP order dicts safely & idempotently."""
    conn = get_connection(db_path) if db_path else get_connection()
    inserted = duplicates = quarantined = 0
    schema_mapping: dict[str, str] = {}

    try:
        for idx, raw in enumerate(rows):
            row, mapping = _normalize_row_keys(raw, ERP_COLUMN_ALIASES)
            schema_mapping.update(mapping)
            rec_key = str(row.get("order_id") or "").strip() or f"ERP-ROW-{idx + 1}-{_hash_payload(raw)}"

            def q(code: str, msg: str) -> None:
                nonlocal quarantined
                if _quarantine_record(conn, rec_key, "erp", code, msg, raw, batch_name, now_iso):
                    quarantined += 1

            order_id = str(row.get("order_id") or "").strip()
            customer_name = str(row.get("customer_name") or "").strip()
            tier_raw = str(row.get("customer_tier") or "").strip()
            carrier = str(row.get("carrier") or "").strip()
            curr_raw = str(row.get("currency") or "USD").strip().upper()
            status_raw = str(row.get("order_status") or "Active").strip().title()

            if not order_id:
                q("MISSING_ORDER_ID", "ERP row is missing required order_id")
                continue
            if not carrier:
                q("MISSING_CARRIER", f"Order {order_id} is missing carrier code")
                continue
            if not customer_name:
                q("MISSING_CUSTOMER", f"Order {order_id} is missing customer_name")
                continue
            if tier_raw not in VALID_TIERS:
                q("INVALID_TIER", f"Order {order_id} has invalid customer_tier '{tier_raw}' (expected Enterprise or Standard)")
                continue
            if status_raw not in VALID_ERP_STATUSES:
                q("INVALID_ERP_STATUS", f"Order {order_id} has unknown order_status '{status_raw}'")
                continue

            promised_iso, err = parse_date_strict(row.get("promised_date"), end_of_day=True)
            if err or not promised_iso:
                q("INVALID_PROMISED_DATE", f"Order {order_id}: {err}")
                continue

            order_date_iso, _ = parse_date_strict(row.get("order_date"), end_of_day=False)

            val_amt, val_curr, err = parse_money(row.get("order_value"), curr_raw)
            if err or val_amt is None or val_curr is None:
                q("INVALID_ORDER_VALUE", f"Order {order_id} order_value error: {err}")
                continue

            ctr_amt, ctr_curr, err = parse_money(row.get("contracted_rate"), curr_raw)
            if err or ctr_amt is None or ctr_curr is None:
                q("INVALID_CONTRACTED_RATE", f"Order {order_id} contracted_rate error: {err}")
                continue

            val_usd = round(val_amt * FX_TO_USD[val_curr], 2)
            ctr_usd = round(ctr_amt * FX_TO_USD[ctr_curr], 2)

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO erp_orders (
                    order_id, customer_name, customer_tier, carrier, order_date,
                    promised_date, order_value_usd, contracted_rate_usd,
                    original_currency, original_value, original_contract,
                    order_status, source_batch, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    order_id,
                    customer_name,
                    tier_raw,
                    carrier,
                    order_date_iso,
                    promised_iso,
                    val_usd,
                    ctr_usd,
                    val_curr,
                    val_amt,
                    ctr_amt,
                    status_raw,
                    batch_name,
                    now_iso,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                duplicates += 1

        conn.execute(
            """
            INSERT INTO ingestion_runs
                (source_system, batch_name, batch_hash, total_rows, inserted_rows, duplicate_rows, quarantined_rows, schema_mapping_json, ran_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "erp",
                batch_name,
                _hash_payload(rows),
                len(rows),
                inserted,
                duplicates,
                quarantined,
                json.dumps(schema_mapping),
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "source": "erp",
        "batch_name": batch_name,
        "total": len(rows),
        "inserted": inserted,
        "duplicates": duplicates,
        "quarantined": quarantined,
        "schema_mapping": schema_mapping,
    }


def ingest_tracking_events(
    events: list[dict[str, Any]],
    batch_name: str = "tracking_events.json",
    db_path=None,
    now_iso: str = REFERENCE_NOW_ISO,
) -> dict[str, Any]:
    """Ingest carrier tracking webhook events safely & idempotently."""
    conn = get_connection(db_path) if db_path else get_connection()
    inserted = duplicates = quarantined = 0
    schema_mapping: dict[str, str] = {}

    try:
        for idx, raw in enumerate(events):
            row, mapping = _normalize_row_keys(raw, TRACKING_KEY_ALIASES)
            schema_mapping.update(mapping)
            rec_key = str(row.get("event_id") or "").strip() or f"TRK-ROW-{idx + 1}-{_hash_payload(raw)}"

            def q(code: str, msg: str) -> None:
                nonlocal quarantined
                if _quarantine_record(conn, rec_key, "tracking", code, msg, raw, batch_name, now_iso):
                    quarantined += 1

            event_id = str(row.get("event_id") or "").strip()
            order_id = str(row.get("order_id") or "").strip()
            carrier = str(row.get("carrier") or "").strip()
            status_raw = str(row.get("status") or "").strip()
            location = str(row.get("location") or "").strip()
            note = str(row.get("note") or "").strip()

            if not event_id:
                q("MISSING_EVENT_ID", f"Tracking event for order '{order_id or 'UNKNOWN'}' is missing event_id")
                continue
            if not order_id:
                q("MISSING_ORDER_ID", f"Event {event_id} is missing order_id")
                continue
            if not carrier:
                q("MISSING_CARRIER", f"Event {event_id} is missing carrier code")
                continue

            status_norm = STATUS_ALIASES.get(status_raw.lower())
            if not status_norm:
                q("INVALID_STATUS", f"Event {event_id} has invalid tracking status '{status_raw}'")
                continue

            ts_iso, err = parse_date_strict(row.get("event_timestamp"), end_of_day=False)
            if err or not ts_iso:
                q("INVALID_TIMESTAMP", f"Event {event_id}: {err}")
                continue

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO tracking_events (
                    event_id, order_id, carrier, status, event_timestamp,
                    location, note, source_batch, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    event_id,
                    order_id,
                    carrier,
                    status_norm,
                    ts_iso,
                    location,
                    note,
                    batch_name,
                    now_iso,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                duplicates += 1

        conn.execute(
            """
            INSERT INTO ingestion_runs
                (source_system, batch_name, batch_hash, total_rows, inserted_rows, duplicate_rows, quarantined_rows, schema_mapping_json, ran_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "tracking",
                batch_name,
                _hash_payload(events),
                len(events),
                inserted,
                duplicates,
                quarantined,
                json.dumps(schema_mapping),
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "source": "tracking",
        "batch_name": batch_name,
        "total": len(events),
        "inserted": inserted,
        "duplicates": duplicates,
        "quarantined": quarantined,
        "schema_mapping": schema_mapping,
    }


def ingest_billing_rows(
    rows: list[dict[str, Any]],
    batch_name: str = "billing_invoices.csv",
    db_path=None,
    now_iso: str = REFERENCE_NOW_ISO,
) -> dict[str, Any]:
    """Ingest billing/invoice ledger rows with FX normalization & idempotency."""
    conn = get_connection(db_path) if db_path else get_connection()
    inserted = duplicates = quarantined = 0
    schema_mapping: dict[str, str] = {}

    try:
        for idx, raw in enumerate(rows):
            row, mapping = _normalize_row_keys(raw, BILLING_COLUMN_ALIASES)
            schema_mapping.update(mapping)
            rec_key = str(row.get("invoice_id") or "").strip() or f"INV-ROW-{idx + 1}-{_hash_payload(raw)}"

            def q(code: str, msg: str) -> None:
                nonlocal quarantined
                if _quarantine_record(conn, rec_key, "billing", code, msg, raw, batch_name, now_iso):
                    quarantined += 1

            invoice_id = str(row.get("invoice_id") or "").strip()
            order_id = str(row.get("order_id") or "").strip()
            carrier = str(row.get("carrier") or "").strip()
            curr_raw = str(row.get("currency") or "").strip().upper()
            charge_type = str(row.get("charge_type") or "freight").strip()
            notes = str(row.get("notes") or "").strip()

            if not invoice_id:
                q("MISSING_INVOICE_ID", f"Billing row for order '{order_id or 'UNKNOWN'}' is missing invoice_id")
                continue
            if not order_id:
                q("MISSING_ORDER_ID", f"Invoice {invoice_id} is missing order_id")
                continue
            if not carrier:
                q("MISSING_CARRIER", f"Invoice {invoice_id} is missing carrier code")
                continue

            amt, curr, err = parse_money(row.get("invoiced_amount"), curr_raw)
            if err or amt is None or curr is None:
                q("INVALID_AMOUNT_OR_CURRENCY", f"Invoice {invoice_id}: {err}")
                continue

            inv_date_iso, _ = parse_date_strict(row.get("invoice_date"), end_of_day=False)
            fx_rate = FX_TO_USD[curr]
            amt_usd = round(amt * fx_rate, 2)

            cur = conn.execute(
                """
                INSERT OR IGNORE INTO billing_invoices (
                    invoice_id, order_id, carrier, invoice_date,
                    invoiced_amount_usd, original_amount, original_currency,
                    fx_rate_used, charge_type, notes, source_batch, ingested_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    invoice_id,
                    order_id,
                    carrier,
                    inv_date_iso,
                    amt_usd,
                    amt,
                    curr,
                    fx_rate,
                    charge_type,
                    notes,
                    batch_name,
                    now_iso,
                ),
            )
            if cur.rowcount > 0:
                inserted += 1
            else:
                duplicates += 1

        conn.execute(
            """
            INSERT INTO ingestion_runs
                (source_system, batch_name, batch_hash, total_rows, inserted_rows, duplicate_rows, quarantined_rows, schema_mapping_json, ran_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                "billing",
                batch_name,
                _hash_payload(rows),
                len(rows),
                inserted,
                duplicates,
                quarantined,
                json.dumps(schema_mapping),
                now_iso,
            ),
        )
        conn.commit()
    finally:
        conn.close()

    return {
        "source": "billing",
        "batch_name": batch_name,
        "total": len(rows),
        "inserted": inserted,
        "duplicates": duplicates,
        "quarantined": quarantined,
        "schema_mapping": schema_mapping,
    }


def ingest_files(
    erp_csv: Path,
    tracking_json: Path,
    billing_csv: Path,
    db_path=None,
) -> list[dict[str, Any]]:
    with erp_csv.open("r", encoding="utf-8") as f:
        erp_rows = list(csv.DictReader(f))
    with tracking_json.open("r", encoding="utf-8") as f:
        trk_events = json.load(f)
    with billing_csv.open("r", encoding="utf-8") as f:
        inv_rows = list(csv.DictReader(f))

    return [
        ingest_erp_rows(erp_rows, batch_name=erp_csv.name, db_path=db_path),
        ingest_tracking_events(trk_events, batch_name=tracking_json.name, db_path=db_path),
        ingest_billing_rows(inv_rows, batch_name=billing_csv.name, db_path=db_path),
    ]


def replay_quarantined_record(
    quarantine_id: int,
    edited_payload: dict[str, Any],
    db_path=None,
) -> dict[str, Any]:
    """Replay an edited quarantined record back into its target table and mark resolved."""
    conn = get_connection(db_path) if db_path else get_connection()
    try:
        qrow = conn.execute(
            "SELECT * FROM quarantine WHERE id = ?", (quarantine_id,)
        ).fetchone()
        if not qrow:
            return {"ok": False, "error": f"Quarantine record #{quarantine_id} not found"}
        source = qrow["source_system"]
        batch_name = f"replay:{qrow['record_key']}"
        prev_q_count = conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]
    finally:
        conn.close()

    if source == "erp":
        res = ingest_erp_rows([edited_payload], batch_name=batch_name, db_path=db_path)
    elif source == "tracking":
        res = ingest_tracking_events([edited_payload], batch_name=batch_name, db_path=db_path)
    elif source == "billing":
        res = ingest_billing_rows([edited_payload], batch_name=batch_name, db_path=db_path)
    else:
        return {"ok": False, "error": f"Unknown source_system: {source}"}

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    if res["inserted"] > 0 or res["duplicates"] > 0:
        conn = get_connection(db_path) if db_path else get_connection()
        try:
            conn.execute(
                "UPDATE quarantine SET status = 'replayed', resolved_at = ?, raw_payload = ? WHERE id = ?",
                (now_iso, json.dumps(edited_payload, default=str), quarantine_id),
            )
            conn.commit()
        finally:
            conn.close()
        return {"ok": True, "result": res, "message": f"Replayed #{quarantine_id} into {source} (inserted={res['inserted']}, duplicate={res['duplicates']})."}

    # Check if a new quarantine row was inserted with a different error
    conn = get_connection(db_path) if db_path else get_connection()
    try:
        new_q_count = conn.execute("SELECT COUNT(*) FROM quarantine").fetchone()[0]
        latest = conn.execute("SELECT reason FROM quarantine ORDER BY id DESC LIMIT 1").fetchone()
    finally:
        conn.close()
    detail = latest["reason"] if (new_q_count > prev_q_count and latest) else "Still invalid — check fields and try again."
    return {"ok": False, "error": detail, "result": res}
