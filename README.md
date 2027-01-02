# Mollie Subscription Renewals & Recurring Payments (Odoo 18)

[![Odoo Version](https://img.shields.io/badge/Odoo-18.0--Enterprise%2FCommunity-7C7BAD.svg?style=flat-square&logo=odoo)](https://www.odoo.com/)
[![License](https://img.shields.io/badge/License-LGPL--3-blue.svg?style=flat-square)](https://www.gnu.org/licenses/lgpl-3.0.html)
[![Mollie API](https://img.shields.io/badge/Mollie%20API-v2-FF5C2B.svg?style=flat-square)](https://docs.mollie.com/)

An enterprise-grade, highly automated Odoo 18 module that handles recurring subscription billing via the **Mollie Gateway**. 

This module intercepts Odoo's native subscription schedules, charges customers using stored payment mandates, and uses a savepoint-protected native payment registry to reconcile accounting ledgers automatically.

---

## 🌟 Key Features

* **🧾 Invoice-First Renewal Flow (`18.0.8.0.0`, behind feature switch)**: Creates the draft renewal invoice first, validates amount/mandate/settings, charges Mollie for the exact invoice total, and posts the invoice only when Mollie accepts. Includes 5-minute crash/unknown recovery, hold management (**Renewals on Hold** & **No Usable Mandate**), automatic retries, and manager actions. See [FINANCE_MANUAL.md](FINANCE_MANUAL.md) and [RELEASE_NOTES_8.0.0.md](RELEASE_NOTES_8.0.0.md).
* **🔄 Automatic Subscription Interception**: Connects directly with Odoo's native invoice cron job to process payments automatically for subscriptions that are due.
* **💳 Seamless Mandate Management**: Storing and validating Mollie customer (`cst_XXXX`) and direct debit mandate (`mdt_XXXX`) IDs directly on customer contact profiles.
* **🛡️ Strict Idempotency Controls**: Generates unique idempotency keys (`mollie-charge-{order_id}-{date}`) for all API transactions to prevent duplicate charges.
* **⚡ Intelligent Accounting & Auto-Reconcile**: Generates and posts draft invoices upon payment success, reconciling them using Odoo's native payment register wizard.
* **🚨 Automated Payment Reversals**: Monitors asynchronous transactions (like SEPA Direct Debit) and automatically reverses registered payments and resets invoices to unpaid if the payment subsequently fails on Mollie.
* **🎁 Smart B2B Voucher Support**: Maps product categories to Mollie voucher types (Eco, Meal, Gift, Sport, Holiday) with precision adjustments to avoid tax rounding discrepancies.
* **📊 Live Subscriptions Dashboard**: A visual overview of upcoming renewals, active mandates, and transaction status codes.

---

## 📖 Table of Contents

1. [System Dependencies](#-system-dependencies)
2. [Installation Guide](#%EF%B8%8F-installation-guide)
3. [Configuration](#%EF%B8%8F-configuration)
   * [1. Mollie Provider Configuration](#1-mollie-provider-configuration)
   * [2. Subscription Configuration](#2-subscription-configuration)
   * [3. Company-Level Isolation](#3-company-level-isolation)
   * [4. B2B Voucher & Gift Card Mapping](#4-b2b-voucher--gift-card-mapping)
4. [How It Works (Cron & Scheduled Actions)](#-how-it-works-cron--scheduled-actions)
5. [Technical Blueprint & Deep-Dive](#%EF%B8%8F-technical-blueprint--deep-dive)
6. [Running Unit Tests](#-running-unit-tests)
7. [License](#-license)

---

## 🔌 System Dependencies

This module is designed for Odoo 18 (Enterprise or Community) and requires the following modules:
* `base`
* `contacts`
* `sale`
* `sale_management`
* `website_sale`
* `payment_mollie` (Odoo's official Mollie provider extension)
* `sale_subscription` (Odoo Subscriptions core)
* `account` (Odoo Accounting/Invoicing engine)
* `marketing_automation`

---

## 🛠️ Installation Guide

1. **Deploy Module Files**: Copy the `mollie_recurring_payments` directory into your Odoo custom addons directory.
2. **Restart Odoo**: Restart your Odoo server instance to register the custom path.
3. **Update Apps List**: Log in as Administrator, activate Developer Mode, navigate to **Apps**, and click **Update Apps List**.
4. **Install Module**: Search for `Mollie Subscription Renewals Dashboard & Recurring Payments` and click **Install**.

---

## ⚙️ Configuration

### 1. Mollie Provider & Journal Account Setup
To link your Odoo instance with Mollie so invoices reach `paid` (instead of stopping at `in_payment`):
1. Go to **Accounting / Invoicing** ➔ **Configuration** ➔ **Payment Providers**.
2. Select **Mollie**, set the state to **Test Mode** or **Enabled**, enter your Mollie **API Key** under **Credentials**, and link the **Mollie Payments** journal under **Configuration**.
3. On the **Mollie Payments** journal, ensure the journal's **Default Account** matches the **Outstanding Receipts Account** (`payment_account_id`, e.g. `103001 Mollie Payments`) on the inbound **Mollie** payment method line.
   * When both point to the same account, Odoo 18 sets `account.payment.is_matched = True` (`state = 'paid'`) and moves reconciled invoices directly to `payment_state = 'paid'`.
   * The module includes a **read-only setup check** (`payment.provider._mollie_check_journal_account_setup`) that displays a warning banner on **Mollie ➔ Configuration** and logs a warning if either account is empty or they differ. It never modifies journals/accounts or blocks payment processing.
4. Enable **SEPA Direct Debit** and **iDEAL** payment methods in your Mollie Dashboard (SEPA is required for subsequent automated recurring charges).

### 2. Subscription Configuration
1. Go to **Subscriptions** (or Sales) and create subscription products.
2. Ensure **Recurring Invoice** is enabled on the product template.
3. Set up your recurring plans (e.g. Monthly, Bi-monthly).

### 3. Company-Level Isolation
If you operate in a multi-company Odoo environment, you can isolate recurring charges to a single company:
1. Go to **Mollie** (root menu) ➔ **Configuration**.
2. Set the **Active Company** field.
3. Once configured, the recurring charge crons and status fetches will only process subscriptions belonging to the selected company, preventing cross-company interference.

### 4. B2B Voucher & Gift Card Mapping
If you accept meal vouchers, eco-cheques, or gift cards:
1. Go to **Accounting / Invoicing** ➔ **Configuration** ➔ **Payment Providers** ➔ **Mollie**.
2. Under the **Voucher Configuration** tab, check **Mollie: Use Vouchers**.
3. Add lines to map your Odoo **Product Categories** to corresponding **Mollie Voucher Types** (Eco, Meal, Gift, Sport Culture, Holiday).

---

## ⏱️ How It Works (Cron & Scheduled Actions)

The module automates recurring billing and monitoring using Odoo's scheduled actions:

1. **Native Subscription Cron (`_cron_recurring_create_invoice`)**:
   * Runs daily to locate subscription sales orders that are due for billing today.
   * If a valid customer mandate is found, it charges the customer via Mollie (`sequenceType=recurring`, idempotency key, and `webhookUrl`) and creates a `payment.transaction` on the Mollie journal.
   * Only confirmed `paid` responses post an `account.payment`; `pending`/`open`/`authorized` SEPA debits stay open until settled.
2. **Mollie Status Refresh Cron (`cron_refresh_mollie_last_payment_status`)**:
   * Runs every **5 minutes** for non-terminal renewal payments, and checks paid renewals at most once per **24 hours for 60 days** to detect late chargebacks.
3. **Daily Customer Mandate Sync (`cron_sync_mollie_customer_mandates`)**:
   * Runs daily to sync customer IDs and mandate details onto `res.partner`.
4. **Webshop Payments 60-Day Check (`cron_check_mollie_webshop_payments`) — *shipped `active = False`***:
   * Runs **hourly** (once enabled) in batches of `100` across non-subscription Mollie transactions in state `done` within 60 days after payment, checking each at most once per 24 hours with HTTP 429 handling and per-transaction savepoints.
   * Failed API calls do not update `mollie_last_checked_at` and rotate to the back of the retry queue so they never block other transactions.
   * On any refund, chargeback, or status other than `paid`, creates one Finance `mail.activity` per distinct `(status, refunded amount, charged-back amount)` signature — never reverses automatically and never duplicates activities for unchanged anomalies (while still alerting if a chargeback later occurs after a refund).
5. **Backlog Dry-Run Report & Optional Resume Cron (`mollie.backlog.report` / `cron_resume_mollie_backlog_reports`)**:
   * Accessible **only to Accounting Managers** (`account.group_account_manager`) under **Mollie ➔ Backlog Dry-Run Report**.
   * Strictly **dry-run / read-only**: never changes any payment, invoice, or journal entry, and has no "apply" step.
   * Supports selecting company and multiple bank journals (both the Mollie journal and older renewals on a Rabobank journal) for open inbound payments (`state = 'in_process'`).
   * **Check ID Coverage (No API)** inspects all matching payments with zero Mollie calls and shows per-journal ID coverage by source (`payment.mollie_payment_id` → `transaction.provider_reference` → `payment.memo` → single reconciled invoice `mollie_payment_id`, never when >1 invoice is reconciled and never guessing by amount/customer/date).
   * Runs GET-only Mollie checks in resumable batches (with an optional **inactive** resume cron that advances only explicitly started `in_progress` reports and stops once `done`).
   * Stops cleanly if `_mollie_get_safe_api_key` blocks the key (never marks payments `MANUAL_REVIEW` due to a blocked key).
   * Detects duplicate Mollie IDs across all active payments in the entire database (any journal) and flags all duplicates as `MANUAL_REVIEW` (`duplicate Mollie ID`).
   * Allows retrying API errors in-place via **Retry API Errors** without rerunning the full report.
   * Exports a strict 12-column detail CSV (`payment, date, journal, invoice, amount, currency, Mollie ID, Mollie status, refunded amount, charged-back amount, proposed action, reason`) and a separate currency-split summary CSV (totals by proposed action and by journal).
   * **Important:** A `MARK_PAID` result means **only "Mollie confirms it was paid"** — Finance must review the report before taking any accounting action.

---

## 🏗️ Technical Blueprint & Deep-Dive

For a complete look at the underlying architecture, data models, workflows, and technical design decisions (including idempotency controls, rate limiting, and voucher tax rounding corrections), please refer to our detailed technical guide:

👉 **[TECHNICAL_DOCUMENTATION.md](TECHNICAL_DOCUMENTATION.md)**

---

## 🧪 Running Unit Tests

The module includes unit tests in [`tests/test_mollie_subscription.py`](tests/test_mollie_subscription.py) covering renewal accounting (`paid` vs `in_payment`), setup warnings, SEPA pending/paid/failed transitions, chargebacks, legacy Rabobank protection, live-key guards, webshop monitoring, and the dry-run backlog report.

To run the full module test suite on Odoo.sh staging:
```bash
odoo-bin -c /home/odoo/.config/odoo/odoo.conf --test-tags=/mollie_recurring_payments --stop-after-init
```

---

## 📄 License

This module is licensed under the **LGPL-3** license. 

Developed and maintained by **[Managemyweb.co](https://managemyweb.co)** (Maintainer: `ali@moyeecoffee.com`).
