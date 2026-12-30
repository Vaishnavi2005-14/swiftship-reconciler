# SwiftShip Logistics - Handover Doc for Operations

**To:** VP of Operations, SwiftShip Logistics  
**From:** Vaishnavi Rai  
**Date:** December 30, 2026 (snapshot at 18:00 UTC)

---

## 1. Where the Money Is Going

Right now SwiftShip has 3 systems (ERP orders, carrier tracking updates, and billing invoices) that do not talk to each other. Because nobody checks them together automatically, overcharges, duplicate bills, late deliveries, and cancelled orders keep slipping through.

I connected all 3 systems for this batch (60 valid orders, 224 tracking events, 62 invoices). In total, **$26,343.18** is flagged at risk:
- **$10,748.07 is direct cash leakage** (money you can hold or dispute right now).
- **$15,595.11 is SLA credit, conflict, and stalled-order risk.**

Here is the exact breakdown:

| Problem | What happened | Count | Amount |
| :--- | :--- | :---: | ---: |
| **Billing Overcharges** | Carrier charged above contracted rate ($5,530.00), sent a duplicate bill ($1,505.47), or billed a cancelled order ($1,125.00) | 11 | **$8,160.47** |
| **SLA Breaches** | Delivered late or already past the promised date (**17.2%** breach rate out of 58 active orders) | 10 | **$7,792.62** |
| **Orphans & Conflicts** | 3 invoices with no ERP order ($2,587.60) + 1 cancelled order (`SS-1050`) that still got delivered ($3,200.00) | 9 (4 with $) | **$5,787.60** |
| **Stalled Shipments** | Active orders with no tracking scan for more than 48 hours | 9 | **$4,602.49** |
| **Total** | | **39** | **$26,343.18** |

Another **11 broken records** (missing carrier name, bad date like `32/13/2026`, unknown currency `XYZ`, missing order ID) were NOT deleted. They went straight into a **Quarantine Queue** with the exact reason so your team can fix them later.

### Top 3 Fixes Worth the Most Money
1. **Billing overcharges and duplicate invoices ($8,160.47):** Out of all carriers, **ApexFreight** alone caused **$5,790.47 (71%)** across 6 invoices (unapproved EUR/GBP/INR surcharges and 2 double-billed orders). Stop paying bills that do not match the contracted rate, and send the ready dispute notice today.
2. **Enterprise late deliveries ($7,257.85):** Only 6 Enterprise orders make up **93%** of all SLA penalty money, and most of that is **SwiftAir Express** ($4,958.18). If ops gets warned 24 hours before the promised date, you can escalate early instead of paying credits later.
3. **Orphan bills and cancelled orders shipping out ($5,787.60):** Hold invoices `INV-8801`, `INV-8802`, and `INV-8803` ($2,587.60) until carriers prove a real order ID. Also check `SS-1050` ($3,200.00) with Vanguard Industrial because ERP says Cancelled while CrestLine Freight marked it Delivered.

---

## 2. What Works Today vs. What Needs IT in Weeks 2 to 4

### What Works on Day 1 (No IT Access Needed)
- One live dashboard showing total money at risk, SLA breach rate, billing overcharges, and quarantined records.
- Safe to run twice: if someone uploads the same CSV or JSON file again, no duplicate records get created.
- Click any flagged order to see its ERP row, tracking timeline, and invoice bills side by side.
- Two ready-to-send emails (ApexFreight dispute notice and Vanguard Industrial update for `SS-1033`), checked automatically against the database so every ID and dollar amount matches.
- Fix broken records inside the dashboard and replay them back in, plus buttons to **Approve Dispute**, **Mark Resolved**, and **Escalate** (all saved in the audit log).

### What Needs SwiftShip IT / ERP Access (Weeks 2 to 4)
- **Week 2 (auto feeds):** Stop uploading files by hand. Pull ERP orders and carrier webhooks automatically on a schedule (needs read-only API keys from IT).
- **Week 2 (cancellation sync):** When an order is cancelled in ERP, send that update straight to the carrier so orders like `SS-1050` do not get picked up or billed.
- **Week 3 (payment hold):** Set a rule in Accounts Payable to hold any invoice that is more than 2% or $5 above contract, or has no matching ERP order ID.
- **Week 4 (alerts and weekly reviews):** Send automatic Slack or email alerts for shipments stuck over 48 hours or due within 24 hours, and review carrier scorecards every week.

---

## 3. Runbook for the Ops Team

### When a Carrier Tracking Feed Goes Down
1. Filter the dashboard by that carrier and open **Quarantine & Live Feed** -> **Ingestion Run History** to see when updates stopped.
2. Ask the carrier account rep for a manual CSV/Excel sheet of open orders older than 24 hours. Upload it later when the feed comes back; duplicates are skipped automatically.
3. Filter by **Enterprise** tier and call the carrier hub for any order due in the next 24 hours. Give those customers a quick ETA update first before they complain.
4. Do not mark an order Delivered by hand unless you have carrier proof of delivery.

### When Quarantined Records Pile Up (More Than 10 Open)
1. Go to **Quarantine & Live Feed** and look at `error_code` (like `MISSING_CARRIER`, `INVALID_PROMISED_DATE`, or `INVALID_AMOUNT_OR_CURRENCY`).
2. If it is just 1 to 3 random typos, check the true value in the original file, edit the JSON inside the dashboard, and click **Validate & Replay**.
3. If the same error hits 4 or more rows from one carrier or ERP file, stop fixing them one by one. Message IT or the carrier with the error code and one example ID (usually a column name or date format changed).
4. Try to end each day with under 5 open quarantined records.

---

## 4. 30-Day KPIs (How We Know Money Is Coming Back)

| Metric | Today | Target After 30 Days | Who Owns It |
| :--- | :---: | :---: | :--- |
| Billing overcharges paid | $8,160.47 flagged | Under **$1,000/month** | Finance / AP |
| Disputed money recovered | $0 yet | At least **75% ($6,100+)** credited | Carrier Lead |
| Enterprise SLA breach rate | 24.0% (6 of 25) | **10% or less** | Ops Team |
| Overall SLA breach rate | 17.2% (10 of 58) | **8% or less** | Ops Team |
| Orphan invoices paid | $2,587.60 unmatched | **$0** | AP + IT |
| Stalled shipments (>48h) | 9 open | **2 or less** at any time | Dispatch |
| Open quarantined records | 11 open | **Under 5**, fixed in 24h | Ops Analyst |

---

*Note: All dollar numbers are calculated in Python/SQL using fixed rules (`EUR = $1.08`, `GBP = $1.26`, `INR = $0.012`, billing tolerance `max($5, 2%)`, Enterprise SLA credit `15%` bounded $250 to $1,500, Standard `5%` bounded $75 to $400).*
