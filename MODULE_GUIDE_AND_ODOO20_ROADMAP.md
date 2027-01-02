Written for version 18.0.7. For the new renewal flow see RELEASE_NOTES_8.0.0.md and FINANCE_MANUAL.md

# Mollie Subscription Renewals & Recurring Payments
## Comprehensive Business Feature Guide & Odoo 20 Migration Roadmap

---

# Part 1: Non-Technical Business Feature Guide
*(Written for Non-Technical Stakeholders, Clients, Finance Managers, and Operations Teams)*

---

## 1. Executive Summary

Subscription-based business models rely on predictable recurring cash flow and friction-free customer renewals. However, standard Enterprise Resource Planning (ERP) systems frequently struggle to synchronize recurring subscription schedules with external payment gateway mandates—leading to delayed billing, manual invoicing bottlenecks, duplicate transactions, and disconnected accounting ledgers.

The **Mollie Subscription Renewals & Recurring Payments** module was engineered specifically to bridge Odoo 18 with the **Mollie Payment Gateway**. It automates the entire recurring revenue lifecycle: from capturing the customer's initial payment mandate during online checkout to executing background renewal charges, creating invoices, reconciling bank journals, and actively reversing accounting entries whenever asynchronous payments fail or charge back.

### Key Business Objectives Accomplished:
1. **Fully Automated Recurring Billing:** Eliminates manual invoicing by charging customer payment methods on file automatically on their scheduled renewal dates.
2. **Elimination of Human Invoicing & Accounting Errors:** Automatically posts customer invoices and reconciles them against incoming bank receipts without human intervention.
3. **Comprehensive Revenue & Churn Protection:** Built-in multi-layered safety guards guarantee that paused, cancelled, or expired subscriptions are never charged, and active subscribers are never double-billed.
4. **Real-Time Operational Transparency:** Finance and support teams have access to a live visual dashboard displaying payment statuses across all active subscriptions, highlighting overdue or failed transactions in real time.

---

## 2. Core Functionalities & User Experience

The module's capabilities are organized across three primary user experiences: **Customer Experience**, **Backend Administration & Management**, and **Financial & Operational Safeguards**.

```
┌────────────────────────────────────────────────────────────────────────┐
│             MOLLIE RECURRING PAYMENTS ARCHITECTURE OVERVIEW            │
├───────────────────────────────────┬────────────────────────────────────┤
│        CUSTOMER EXPERIENCE        │       BACKEND ADMINISTRATION       │
│  • 1-Click Mandate Registration   │  • Color-Coded Renewals Dashboard  │
│  • Frictionless Auto-Renewals     │  • 1-Click Mandate & Payment Sync  │
│  • Support for SEPA, Cards, etc.  │  • Multi-Company Isolation Tools   │
│  • Eco & Gift Voucher Checkouts   │  • Voucher Product Classification  │
├───────────────────────────────────┴────────────────────────────────────┤
│                 FINANCIAL & OPERATIONAL SAFETY GUARDS                  │
│  • Zero-Double-Billing Idempotency Guarantee (Daily Lock)             │
│  • Strict Safe-Charge Guards (Paused / Churned Customer Filter)        │
│  • Native Bank Journal Auto-Reconciliation (Clean Transit Accounts)   │
│  • Automated Reversal Engine for Failed or Charged-Back Payments      │
│  • Automatic API Rate-Limit Resilience (Zero Dropped Charges)          │
└────────────────────────────────────────────────────────────────────────┘
```

---

### 2.1. Customer & End-User Experience (E-Commerce Storefront)

* **Seamless Initial Checkout & Mandate Creation:**
  When a customer subscribes to a product on the website shop, their first payment (using SEPA Direct Debit, Credit Card, iDEAL, Bancontact, etc.) automatically establishes a recurring payment agreement ("mandate") with Mollie. The customer does not need to complete separate paperwork or navigate confusing banking portals.
* **Frictionless "Invisible" Renewals:**
  Subsequent subscription deliveries renew automatically without requiring the customer to revisit the website, re-enter credit card details, or authorize individual bank debits. 
* **Support for B2B Vouchers & Specialized Gift Cards:**
  Customers purchasing eligible goods can use eco-vouchers, meal vouchers, and gift vouchers seamlessly during checkout. The module ensures compliant categorization and tax breakdown for all line items.
* **Instant Confirmation & Transparent Status:**
  Customers receive instant order confirmations upon successful checkout, and their customer portal reflects their up-to-date subscription status and historical invoices.

---

### 2.2. Backend Administration & Operational Controls (Odoo Back-Office)

* **Real-Time Subscription Renewals Dashboard:**
  Located directly under the top-level **Mollie ▶ Subscription Renewals** menu, this centralized operational cockpit provides customer service and operations teams with instant visibility into all active subscriptions:
  * **Color-Coded Status Highlights:**
    * 🟢 **Green (Paid):** Payment captured and invoice fully reconciled.
    * 🟡 **Yellow / Orange (Pending / Authorized):** Payment processing (e.g., standard 2-5 day SEPA Direct Debit clearance).
    * 🔴 **Red (Failed / Canceled / Expired):** Transaction rejected due to insufficient funds, card expiration, or customer cancellation.
  * Displays essential renewal metadata at a glance: Subscription Order Number, Customer Name, Contact Email, Order Total, Next Renewal Date, Mollie Payment Identifier (`tr_XXXX`), and Exact Status Timestamp.
* **One-Click Manual Payment & Mandate Refresh:**
  Operations staff can instantly verify a customer's payment status or mandate directly from the Sale Order or Customer form by clicking **"Refresh Mollie Status"** or **"Sync Mandate"**. There is no need to log into the external Mollie portal to cross-reference transactions.
* **Multi-Company Operating Controls:**
  Businesses running multiple subsidiaries or brands within a single Odoo instance can configure Mollie Recurring Payments to execute strictly for a chosen operating company via **Mollie ▶ Configuration**. Other group companies with independent banking arrangements remain completely untouched.
* **Voucher Category Mapping:**
  Product managers can easily configure which product categories qualify for specialized vouchers (Eco, Meal, Gift, Sport/Culture, Holiday) directly inside the Mollie payment provider settings without developer support.

---

### 2.3. Financial, Accounting & Operational Safety Safeguards

* **Zero-Double-Billing Idempotency Guarantee:**
  A major fear in recurring billing is system duplication (e.g., a server interruption triggering two charges on the same day). The module generates a mathematically unique "idempotency key" for every order on its renewal date. Even if a background process runs multiple times, Mollie recognizes the key and blocks duplicate debits.
* **Strict "Safe-Charge" Churn & Pause Protection:**
  Before any renewal charge is sent to the bank, the system runs an automated pre-flight security check. If a subscription has been paused by the customer, cancelled by support, tagged as churned, or has passed its contracted end date, the charge is immediately blocked.
* **Intelligent Auto-Reconciliation:**
  When a renewal payment succeeds, the system posts the recurring invoice and generates an official Odoo bank payment entry using Odoo's native payment registration wizard. Outstanding receipts, bank accounts, and accounts receivable balance automatically to zero.
* **Automatic Payment Reversal Engine:**
  In recurring SEPA Direct Debits, a transaction may initially be marked as "pending" or "authorized," but fail days later due to insufficient bank funds or a customer reversal. When Mollie notifies Odoo of a failed transaction, the system automatically:
  1. Locates the previously created bank payment in Odoo.
  2. Cancels and reverses the payment journal entry.
  3. Reopens the customer's invoice back to **"Not Paid"** with the full balance due.
  4. Posts an alert message directly to the sales order chatter so customer support can take immediate action.
* **Self-Healing API Rate-Limit Engine:**
  Payment gateways enforce strict request limits per minute. During large morning billing batches, the module dynamically detects gateway pacing limits, pauses briefly, and automatically retries without crashing or dropping renewals.
* **Enterprise Multi-Record Renewal Bug Fix:**
  Addresses a known Odoo Enterprise bug where processing multiple free or zero-euro promotional subscriptions simultaneously crashes standard invoicing queues. The module applies an internal safety loop ensuring continuous batch processing.

---

## 3. Business Impact & Return on Investment (ROI)

| Business Challenge / Problem Solved | Tangible Business Benefit & Financial Impact |
| :--- | :--- |
| **Manual Billing Administration**<br>Staff previously spent hours manually tracking due dates, creating invoices, and charging customer cards. | **100% Automated Recurring Cycles:** Invoicing and charges execute automatically in the background, saving an estimated 15–20 administrative hours per week. |
| **Duplicate Billing & Payment Inaccuracies**<br>System restarts or human errors risked double-charging customer accounts, causing severe brand damage and chargeback fees. | **Guaranteed Idempotency:** Mathematically impossible to charge an order twice for the same billing date. Chargeback dispute costs drop to zero. |
| **Uncollected Direct Debit Failures**<br>SEPA rejections days after invoice creation often went unnoticed, leaving unpaid invoices erroneously marked as "settled." | **Automated Reversal & Alerting:** Reopened invoices ensure finance teams immediately detect failed revenue and follow up with dunning workflows. |
| **Revenue Lost to Paused/Cancelled Customers**<br>Customers who cancelled or paused their subscriptions were sometimes charged due to out-of-sync ERP databases. | **Safe-Charge Verification:** Runtime inspection stops billing on all churned, paused, or expired contracts, eliminating customer refunds and dispute friction. |
| **Multi-Company Accounting Cross-Contamination**<br>Shared databases risked executing payment calls for sibling entities with different banking setups. | **Strict Company Scoping:** Background jobs only touch subscriptions belonging to the designated company, preserving audit integrity. |
| **Silent Queue Crashes During Peak Renewal Days**<br>Rate limits from payment gateways caused morning cron jobs to fail mid-way, leaving subscriptions unprocessed. | **Self-Healing Retries:** Automatic back-off engine guarantees 100% of renewal charges complete successfully without IT intervention. |

---

# Part 2: Technical Odoo 20 Migration & Upgrade Roadmap
*(Technical Specification & Engineering Roadmap for Upgrading from Odoo 18 to Odoo 20)*

---

## 1. Migration Overview & Architectural Context

Upgrading `mollie_recurring_payments` from **Odoo 18** to **Odoo 20** spans two major release cycles (Odoo 18 ➔ Odoo 19 ➔ Odoo 20). 

Because the module is built upon a **loosely-coupled interceptor pattern** (intercepting `sale.order._cron_recurring_create_invoice` before delegating back to `super()`), the core business logic remains cleanly isolated from Odoo's internal subscription engine. However, several critical API evolutions in Odoo 19 and 20 must be addressed across the ORM, payment provider architecture, HTTP routing, and database schema.

---

## 2. Technical Checklist by Architectural Layer

### 2.1. Module Manifest & Dependencies Alignment

- [ ] **Manifest Version Bump:** Update `version` in `__manifest__.py` from `18.0.6.5.0` to `20.0.1.0.0`.
- [ ] **Dependency Audit:**
  - Verify continued availability and naming of dependencies in Odoo 20:
    * `base`, `contacts`, `sale`, `sale_management`
    * `website_sale`
    * `payment_mollie` *(ensure Odoo 20 core payment provider naming hasn't moved to an external repo)*
    * `sale_subscription` *(verify enterprise subscription module packaging)*
    * `account`
    * `marketing_automation` *(review if this dependency is strictly required or can be made optional)*
- [ ] **Manifest Data Files Sequence:**
  Confirm load order in `__manifest__.py`:
  1. `security/ir.model.access.csv`
  2. `views/mollie_dashboard_views.xml`
  3. `views/mollie_config_settings_views.xml` *(must load before menu definitions)*
  4. `views/mollie_menu.xml`
  5. `views/res_partner_views.xml`
  6. `views/sale_order_views.xml`
  7. `views/payment_provider_views.xml`
  8. `data/payment_method_data.xml`
  9. `data/cron_data.xml`
- [ ] **License & Metadata Standards:** Confirm `license: 'LGPL-3'` and author details conform to Odoo App Store 20 guidelines.

---

### 2.2. Core ORM & Model Architecture Changes

#### Model: `sale.order` (`models/sale_order.py`)
- [ ] **Subscription Invoicing Hook (`_cron_recurring_create_invoice`):**
  - Verify that `_cron_recurring_create_invoice` remains the primary cron entrypoint for recurring subscriptions in Odoo 20. If Odoo 20 refactors subscription generation into a dedicated queue or service (`sale.subscription.schedule` or similar), adjust the method override hook accordingly.
  - Verify that calling `super()._cron_recurring_create_invoice()` cleanly generates standard draft/posted invoices for both B2B and Mollie orders.
- [ ] **Subscription Field Names & Domain Evolution:**
  - Audit field references in `_mollie_subscription_base_domain()`:
    * `plan_id` vs `recurring_plan_id`
    * `next_invoice_date` vs `recurring_next_date`
    * `subscription_state` statuses (e.g., `3_progress`, `4_paused`, `churned`, `closed`)
    * `end_date` / `date_end` checks
- [ ] **Payment Registration Wizard (`account.payment.register`):**
  - In Odoo 19/20, verify wizard initialization context:
    ```python
    payment_register = self.env['account.payment.register'].with_company(invoice_company).with_context(
        active_model='account.move',
        active_ids=invoice.ids,
    ).sudo().create({
        'payment_date': fields.Date.context_today(self),
        'amount': pay_amount,
        'journal_id': journal.id,
        'payment_method_line_id': payment_method_line.id,
    })
    payments = payment_register._create_payments()
    ```
  - Verify that `_create_payments()` returns the `account.payment` recordset in Odoo 20, enabling downstream tagging of `payments.mollie_payment_id = payment_id`.
- [ ] **Payment Reversal Mechanics (`_process_mollie_payment_failure`):**
  - Verify that calling `existing_payment.sudo().action_cancel()` in Odoo 20 properly reverses the journal entry and resets the target invoice's `payment_state` back to `'not_paid'`.
  - If Odoo 20 enforces strict immutable posted moves, confirm whether `action_cancel()` or creating a matching credit/reversal move is required.
- [ ] **Transaction Savepoints:**
  - Confirm `with self.env.cr.savepoint():` inside `_cron_recurring_create_invoice()` remains fully supported and does not clash with any nested ORM transaction managers.
- [ ] **Enterprise Bug Patch (`_subscription_post_success_free_renewal`):**
  - Check whether Odoo upstream resolved the `ensure_one()` multi-record bug on free renewals in Odoo 20. If resolved, maintain the loop wrapper as a no-op safety guard.

#### Model: `payment.transaction` (`models/payment_transaction.py`)
- [ ] **Payload Preparation Method:**
  - Verify signature and inheritance of `_mollie_prepare_payment_request_payload()`.
  - In Odoo 19/20, verify relationship `self.sale_order_ids` on `payment.transaction` for locating linked orders during online checkout.
  - Check product recurring flag: `product_id.recurring_invoice` vs `product_tmpl_id.recurring_invoice`.

#### Model: `account.move` (`models/account_move.py`)
- [ ] **Invoice Payment Status Computation:**
  - Review `@api.depends('invoice_line_ids.sale_line_ids.order_id.mollie_last_payment_status')` to ensure invoice line to sale line relationship traversing remains performant on high-volume databases.

#### Model: `res.partner` (`models/res_partner.py`)
- [ ] **Mandate Retrieval (`action_fetch_mollie_mandate`):**
  - Verify synchronous API call timeout handling (default 10s).
  - Verify partner field flush: `self.env['res.partner'].flush_model()`.

---

### 2.3. HTTP Controllers & Routing Modernization

#### Controller: `MollieRecurringController` (`controllers/main.py`)
- [ ] **Webhook Endpoint Payloads & Dispatching:**
  - Route `/mollie/mandate/webhook` (`type='json'`, `auth='public'`, `csrf=False`):
    * In Odoo 19 and 20, verify compatibility of `request.jsonrequest`. Use `request.get_json_data()` as fallback or standard depending on Odoo 20 HTTP dispatcher updates.
  - Route `/mollie/subscription/webhook` (`type='http'`, `auth='public'`, `csrf=False`, `methods=['POST']`):
    * Verify handling of `application/x-www-form-urlencoded` payloads (`id=tr_XXXXXX`) via `kwargs` or `request.params`.
  - Route `/mollie/mandate/return` (`type='http'`, `auth='public'`, `website=True`):
    * Verify redirection to `/shop/confirmation`.
- [ ] **Mollie API Integration Security:**
  - Confirm API keys are always accessed with `sudo()` on `payment.provider`.
  - Verify outgoing timeout parameters (15 seconds) to prevent worker hanging.

---

### 2.4. QWeb Views, Menus, & OWL Compatibility

- [ ] **Odoo 18 `<list>` Syntax Preservation:**
  - In Odoo 18, `<tree>` was deprecated in favor of `<list>`. The module already uses `<list>` in `views/mollie_dashboard_views.xml` and `views/payment_provider_views.xml`.
  - Verify that Odoo 20 continues supporting `<list>` and that list view decorations remain valid:
    * `decoration-success="mollie_last_payment_paid"`
    * `decoration-danger="mollie_last_payment_status in ('failed','canceled','expired')"`
    * `decoration-warning="mollie_last_payment_status in ('open','pending','authorized')"`
- [ ] **Action View Mode:**
  - Confirm `<field name="view_mode">list,form</field>` on `action_mollie_subscription_renewals`.
- [ ] **XPath Target Verification:**
  - Form `views/sale_order_views.xml`:
    * Confirm XPath `//notebook` position `inside` correctly appends the "Mollie" tab on all sale order views.
  - Form `views/res_partner_views.xml`:
    * Confirm XPath `//field[@name='email']` position `after` correctly attaches the "Mollie Mandate Info" group.
  - Form `views/payment_provider_views.xml`:
    * Confirm XPath `//notebook` position `inside` attaches the "Voucher Configuration" tab.
    * Verify dynamic visibility syntax: `invisible="code != 'mollie'"` and `invisible="not mollie_use_vouchers"`.
  - Form `views/mollie_config_settings_views.xml`:
    * Verify settings block structure (`app_settings_block`, `o_setting_box`) matches Odoo 20 configuration page styling.
- [ ] **Menu Structure & Icons:**
  - Verify `web_icon="mollie_recurring_payments,static/description/icon.png"` displays properly on Odoo 20's app launcher.

---

### 2.5. Cron Jobs & Scheduled Actions

- [ ] **Cron Record: `cron_mollie_refresh_last_payment_status` (`data/cron_data.xml`):**
  - Verify `<field name="model_id" ref="sale.model_sale_order"/>` correctly resolves the model reference.
  - Confirm code execution `<field name="code">model.cron_refresh_mollie_last_payment_status()</field>` executes reliably under `base.user_root`.
  - Confirm interval frequency (runs every 5 minutes) does not cause concurrency lock contention with the daily invoice generation cron.

---

### 2.6. Database Schema Preservation & Migration Scripts

When upgrading a production database from Odoo 18 to Odoo 20, database schema integrity must be preserved without data loss:

```
┌────────────────────────────────────────────────────────────────────────┐
│               DATABASE MIGRATION & DATA PERSISTENCE MAP                │
├───────────────────┬────────────────────────────────┬───────────────────┤
│ TABLE NAME        │ FIELD NAME                     │ DATA TYPE         │
├───────────────────┼────────────────────────────────┼───────────────────┤
│ res_partner       │ mollie_customer_id             │ varchar           │
│                   │ mollie_mandate_id              │ varchar           │
│                   │ mollie_transaction_id          │ varchar           │
│                   │ mollie_mandate_status          │ varchar           │
├───────────────────┼────────────────────────────────┼───────────────────┤
│ sale_order        │ subscription_type              │ varchar           │
│                   │ next_payment_date              │ date              │
│                   │ last_payment_id                │ varchar (indexed) │
│                   │ mollie_last_payment_status     │ varchar (indexed) │
│                   │ mollie_last_payment_paid       │ boolean (indexed) │
│                   │ mollie_last_payment_amount     │ numeric           │
│                   │ mollie_last_payment_paid_at    │ timestamp         │
│                   │ mollie_last_payment_checked_at │ timestamp         │
│                   │ mollie_last_payment_unpaid_sin │ timestamp         │
│                   │ mollie_last_charged_date       │ date (indexed)    │
├───────────────────┼────────────────────────────────┼───────────────────┤
│ account_payment   │ mollie_payment_id              │ varchar (indexed) │
├───────────────────┼────────────────────────────────┼───────────────────┤
│ account_move      │ mollie_last_payment_status     │ varchar (indexed) │
├───────────────────┼────────────────────────────────┼───────────────────┤
│ mollie_voucher_   │ provider_id, category_id,      │ (custom table     │
│ config            │ mollie_voucher_type            │ fully preserved)  │
└───────────────────┴────────────────────────────────┴───────────────────┘
```

- [ ] **Pre-Migration Script (`migrations/20.0.1.0.0/pre-migrate.py`):**
  - Check for any column type changes in base Odoo 20 models.
  - Ensure indexes on `last_payment_id`, `mollie_last_charged_date`, and `mollie_payment_id` are preserved.
- [ ] **Post-Migration Script (`migrations/20.0.1.0.0/post-migrate.py`):**
  - Verify that the `ir.config_parameter` setting `mollie_recurring_payments.mollie_recurring_company_id` is intact.
  - Re-compute `account.move.mollie_last_payment_status` for any newly created historical moves if needed.

---

## 3. Step-by-Step Testing & Quality Assurance Plan

### 3.1. Phase 1: Local Environment Preparation
1. Deploy a clean Odoo 20 community/enterprise instance with Python 3.12 or 3.13.
2. Clone the `mollie_recurring_payments` repository into the custom addons directory.
3. Install all required dependencies (`sale_subscription`, `payment_mollie`, etc.).

### 3.2. Phase 2: Automated Testing Execution
Run the automated test suite to verify model integrity and payment reconciliation logic:
```bash
./odoo-bin -c /path/to/odoo.conf -d test_odoo20_mollie \
    -i mollie_recurring_payments \
    --test-tags=mollie_recurring_payments \
    --stop-after-init
```
Verify that `tests/test_mollie_subscription.py` executes cleanly:
- `test_process_mollie_payment_success`: Verifies invoice posting, payment registration, and `payment_state == 'paid'`.

### 3.3. Phase 3: End-to-End Functional Test Scenarios

#### Scenario A: First Checkout & Mandate Sync
1. Navigate to the website shop and add a recurring subscription product to the cart.
2. Complete checkout using Mollie (Test API key).
3. Confirm that the customer's `res.partner` record is populated with a valid `mollie_customer_id` and `mollie_mandate_id`.
4. Verify that the sale order displays the mandate details under the **Mollie** tab.

#### Scenario B: Automated Recurring Billing & Idempotency
1. Create a subscription order with `next_invoice_date` set to today's date.
2. Trigger the scheduled action `_cron_recurring_create_invoice()`.
3. Verify that:
   - Mollie API receives the charge request with `sequenceType: "recurring"`.
   - The idempotency header `Idempotency-Key: mollie-charge-<id>-<date>` is transmitted.
   - An Odoo invoice is generated and automatically reconciled.
   - `mollie_last_charged_date` is updated to today's date.
4. Trigger the cron a second time immediately.
5. **Verify that the second charge is skipped**, preventing double billing.

#### Scenario C: Safe-Charge Guard Verification
1. Set an active subscription's status to "Paused" or set its `end_date` to yesterday.
2. Set its `next_invoice_date` to today.
3. Run the recurring invoice cron.
4. **Confirm the charge is blocked** and a log entry records the skipped status.

#### Scenario D: Payment Reversal on Failed Direct Debit
1. Find a paid subscription order with a linked invoice and payment record.
2. Simulate a webhook call from Mollie indicating transaction status `'failed'` or `'canceled'`:
   ```bash
   curl -X POST http://localhost:8069/mollie/subscription/webhook \
        -d "id=tr_TEST_PAYMENT_ID"
   ```
3. Verify that:
   - The associated `account.payment` is cancelled/reversed.
   - The customer invoice returns to `'not_paid'` state.
   - An alert message is logged in the sales order chatter.

#### Scenario E: Voucher & Giftcard Calculation Test
1. Create an order containing a product linked to an Eco or Meal voucher category.
2. Inspect the generated payload in `_mollie_prepare_payment_request_payload()`.
3. Verify that the sum of line item totals exactly matches the total payment amount down to the cent, with no rounding errors.

---

## 4. Production Deployment & Rollout Playbook

```
┌────────────────────────────────────────────────────────────────────────┐
│                     PRODUCTION UPGRADE TIMELINE                        │
├────────────────────────────────────────────────────────────────────────┤
│ T-7 Days: Deploy module to Odoo 20 Staging with sanitized production DB │
│ T-3 Days: Execute simulated webhook callbacks and test renew crons     │
│ T-1 Day:  Verify Mollie API live keys and webhook endpoints in staging │
├────────────────────────────────────────────────────────────────────────┤
│ UPGRADE MAINTENANCE WINDOW (T-Zero):                                   │
│ 1. Pause background cron jobs (cron_mollie_refresh_last_payment_status)│
│ 2. Perform database backup                                             │
│ 3. Execute Odoo 20 migration script & update module:                   │
│    odoo-bin -c odoo.conf -d prod_db -u mollie_recurring_payments       │
│ 4. Verify table schema and configuration parameters                    │
│ 5. Re-enable background cron jobs and verify dashboard display         │
└────────────────────────────────────────────────────────────────────────┘
```

1. **Pre-Deployment:**
   - Test against Mollie's test environment before pointing to live production API keys.
   - Configure public DNS webhooks to route `/mollie/mandate/webhook` and `/mollie/subscription/webhook` to the new Odoo 20 production host.
2. **Post-Deployment Smoke Tests:**
   - Open **Mollie ▶ Configuration** and confirm the active company is properly selected.
   - Open **Mollie ▶ Subscription Renewals** and verify that all current subscriptions and status badges render accurately.
   - Perform a manual status refresh on a sample order to verify live API communication.
