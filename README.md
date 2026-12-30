# SwiftShip Logistics - Reconciliation Pipeline & Dashboard

Take-home project for the AntBox Forward Deployed Engineer Intern role (KIIT 2028 batch).

It connects three messy logistics data sources (**ERP orders**, **carrier tracking webhooks**, and **billing invoices**), puts bad records into a quarantine table instead of dropping them, calculates dollar impact directly in Python/SQL, verifies generated emails against the database, and displays everything in a Streamlit dashboard.

## Links
- Live dashboard (no login or API key needed): https://swiftship-reconciler.streamlit.app
- Walkthrough video (2-3 min): https://drive.google.com/file/d/1oh4VRuFEybLg8TSroHJBbgK-HlfgWFEG/view?usp=sharing
- Operations handover doc: [`CUSTOMER_HANDOVER.md`](./CUSTOMER_HANDOVER.md)
- Sample emails: [`outputs/carrier_dispute_email.txt`](./outputs/carrier_dispute_email.txt), [`outputs/customer_update_email.txt`](./outputs/customer_update_email.txt)

## Snapshot Results (`2026-12-30T18:00:00Z`)

- Input seed data: 69 ERP rows, 242 tracking events, 69 invoice rows
- Loaded cleanly: 60 orders, 224 tracking events, 62 invoices
- Duplicates skipped on first run: 5 ERP, 14 tracking webhooks, 4 invoice retries
- Duplicates inserted on second run: **0 across all three systems**
- Quarantined (not dropped): 11 bad rows with error code and reason
- Total flagged exposure: **$26,343.18** ($10,748.07 direct cash leakage + $15,595.11 SLA/stalled/conflict risk)
- Billing overcharges: **$8,160.47** (11 exceptions; ApexFreight accounts for $5,790.47)
- SLA breach rate: **17.2%** (10 of 58 active orders: 6 Enterprise, 4 Standard)

### Top 3 fixes by dollar value
1. **$8,160.47** - Block rate overcharges, duplicate invoices, and bills on cancelled orders before payment (11 exceptions)
2. **$7,257.85** - Add Enterprise SLA alerts and claim carrier credits (6 exceptions)
3. **$5,787.60** - Hold unmatched orphan invoices and stop cancelled orders from shipping (4 exceptions with dollar impact)

## Project Structure

```text
app.py                  Streamlit UI (filters, charts, side-by-side view, stretch tools)
config.py               FX rates, SLA penalty rules, tolerances, column aliases, snapshot clock
db.py                   SQLite schema and connection helpers
generate_seed_data.py   Builds messy CSV/JSON seed files in data/
ingest.py               Idempotent loader, date/currency parsers, quarantine writer, replay logic
reconcile.py            4 exception rules + SQL summaries + top 3 fixes
diagnose.py             Root-cause text, 2 emails, grounding check, optional LLM hook with fallback
dirty_feed.py           Injects a live messy batch with renamed ERP columns
run_pipeline.py         CLI runner (supports --reset)
tests/test_pipeline.py  pytest suite
CUSTOMER_HANDOVER.md    1-2 page plain-English handover for SwiftShip's VP of Operations
```

## Features Covered

**Must-haves**
- Messy seed dataset with duplicate webhooks, out-of-order timestamps, mixed date formats, 4 currencies (USD, EUR, GBP, INR), orphan records, and invalid rows
- Safe to run twice (primary keys + `INSERT OR IGNORE`)
- Quarantine table with exact reason instead of dropping bad rows
- All 4 exception types (SLA breach, billing overcharge, stalled shipment >48h, orphan/conflict) with dollar impact calculated strictly in code
- Plain-English root causes for top 3 exceptions + 2 ready-to-send emails checked against SQLite
- Plain-English `CUSTOMER_HANDOVER.md`
- Public Streamlit dashboard (no login, no API key)

**Stretch items added**
- Edit a quarantined record's JSON in the UI and replay it into the pipeline
- "Simulate Dirty Feed" button that loads a new messy batch with renamed ERP columns (`order_ref`, `promised_delivery`, `client_name`, `freight_rate`)
- Optional LLM diagnosis toggle with grounding check and deterministic template fallback when no API key is set
- Approve Dispute, Mark Resolved, and Escalate buttons saved to a persistent `audit_log` table
- 2-3 minute customer walkthrough video linked above

## Run Locally

```bash
pip install -r requirements.txt

# Build fresh seed data, run ingestion + reconciliation + emails
python run_pipeline.py --reset

# Re-run to check idempotency (should show 0 inserted)
python run_pipeline.py

# Run tests
pytest -v

# Start dashboard
streamlit run app.py
```

## Where to Look When Debugging
- Rule values / FX rates / column aliases -> `config.py`
- Why a record was quarantined -> `quarantine` table + validation checks in `ingest.py`
- Why an order was flagged or how a dollar figure was calculated -> `reconcile.py`
- Why an email figure failed verification -> `verify_grounding()` in `diagnose.py`
