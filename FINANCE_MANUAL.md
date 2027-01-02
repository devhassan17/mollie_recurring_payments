# Mollie Recurring Renewals — Finance Manual

This guide explains how the **Invoice-First Mollie Renewal Flow** works, what each hold reason and charge state means, and what Finance should do.

---

## 1. Hold Reasons (`Mollie → Renewals on Hold`)

| Hold Reason | What it means | Who acts | Automatic retry? | Button / Action |
|---|---|---|---|---|
| `amount` | Draft invoice total is higher than the subscription's recurring total (e.g. a discount did not carry over, or a negative-quantity line). | Finance / Sales | No | Check first if the discount is missing on the draft invoice; if so, correct the order first, then click **Charge again**. Do **not** post the draft by hand, because then the customer is not charged by Mollie. |
| `credit` | Draft is a credit note or has a zero/negative total. | Finance | No | Review and post/cancel by hand. |
| `no_mandate` | Customer has no usable recurring (`customer-not-present`) Mollie mandate. | Automatic + Customer/Sales | Yes (daily check) | Ask customer to set up a mandate, or tick **Pays another way than Mollie** if they pay by bank transfer/invoice. |
| `refused` | Mollie refused the charge (HTTP 422, or status `failed`/`canceled`/`expired`). | Automatic on 1st refusal; Finance on 2nd | Yes once (after retry days, default 3) | On 2nd refusal, retries stop and a Finance activity is created. Contact customer, then click **Charge again** or pause/close. |
| `unknown` | Network timeout, unexpected Mollie response, or payment mismatch. | Automatic (5-min recovery) + Accounting Manager | Yes (5-min recovery; 24h alert) | Click **Check at Mollie now**. If verified absent at Mollie, click **No payment at Mollie** (moves to `blocked`), then **Charge again**. |
| `settings` | Missing/unsafe Mollie API key, HTTP 401, or missing Mollie journal/payment method line. | Admin / Accounting Manager | Yes (daily probe via `GET /v2/methods`) | Fix Mollie provider settings / API key; next run releases automatically (or click **Charge again**). |
| `blocked` | Safety stop: duplicate renewal date, second charge same day, max 3 attempts reached, draft > 3 days old, mixed exempt orders, or error after manual release. Note: clicking **Charge again** twice quickly can also end in `blocked` without a charge (nobody is charged twice — simply click **Charge again** once more). | Finance / Sales Manager | No | Inspect chatter note and invoices. When safe, click **Charge again** or resolve manually. |

Use the **Needs a person** filter in **Mollie → Renewals on Hold** to see all orders that will not retry on their own.

---

## 2. Charge States on Draft Invoices

| Charge State | Meaning |
|---|---|
| *(empty)* | No Mollie charge has been started for this draft. |
| `started` | A Mollie charge was initiated and we are waiting for confirmation (or recovering after a crash). **Do not edit, post, cancel, or delete.** |
| `accepted` | Mollie accepted the charge (`open`, `pending`, `authorized`, or `paid`). Recovery will finish posting it automatically. **Do not edit, post, cancel, or delete** while draft. |
| `unknown` | The charge outcome could not be confirmed immediately (timeout or unexpected answer). Recovery checks Mollie every 5 minutes. |
| `refused` | Mollie definitively refused the charge. Safe to retry or handle manually. |

---

## 3. Resetting, Canceling, or Crediting a Renewal Invoice

- **Open charge (`started`, `accepted`, `unknown`) on an unfinished draft:** Editing amounts/lines, posting, canceling, resetting to draft, or deleting is blocked to prevent charging one amount and invoicing another.
- **After a renewal invoice is posted (`mollie_charge_finished = True`):** Finance can **Reset to Draft**, edit, credit, or re-post it normally for accounting corrections. Recovery will not touch it, re-posting will not charge Mollie again, and the same renewal date remains protected against duplicate billing.
- **Manual post of a held draft (empty or `refused` state):** Clears the hold and logs *"Posted by hand, no Mollie charge was made"*.
- **Manual cancel or delete of a held draft (empty or `refused` state):** Clears the hold and logs that the next renewal run will create a new invoice and charge the customer unless the subscription is paused or closed.

---

## 4. Customers Who Pay Another Way

- Open the subscription and tick **Pays another way than Mollie** (`mollie_exempt`). Only Sales Managers and Accounting Managers can change this field.
- Exempt subscriptions are invoiced and posted by Odoo's normal renewal flow without calling Mollie.
- Use **Mollie → No Usable Mandate** to review running subscriptions without a valid recurring mandate and mark exempt customers.

---

## 5. What to Do When the Switch Goes OFF

- Open charges (`started`, `accepted`, `unknown`) are still finished safely by the 5-minute recovery job.
- Left-behind renewal drafts are placed on HOLD `blocked` (never charged while OFF).
- Orders already on hold are **not** charged by the legacy flow and must be reviewed and resolved by Finance.

