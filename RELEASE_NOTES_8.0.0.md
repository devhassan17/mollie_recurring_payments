# Release Notes — 18.0.8.0.0 (Invoice-First Mollie Renewals)

## Highlights
- **Invoice-first charging** behind a feature switch (`New renewal flow`, default **OFF**): Odoo creates the draft renewal invoice first, verifies amount/mandate/settings, charges Mollie for the exact invoice amount, and posts the invoice only when Mollie accepts.
- **Crash & unknown-answer recovery**: 5-minute recovery job (`_mollie_recover_renewals`, Passes 1–6) resolves `accepted`, `started`/`unknown`, left-behind drafts, stale `payment_exception`, unbooked `paid` invoices, and unsent recovered invoice emails without double-charging.
- **Refusals, retries & hold management**: Automatic retry scheduling (`mollie_retry_days`, default 3), 1x alternate-mandate retry, 2nd-refusal Finance escalation, daily summary activity, **Renewals on Hold** & **No Usable Mandate** menus, and manager buttons (**Charge again**, **Check at Mollie now**, **No payment at Mollie**).
- **Safe legacy handlers & webhooks**: Never posts a draft on failure; protects new-flow drafts; locks transaction/invoice rows before booking payments; returns HTTP 500 on DB lock/serialization contention without noisy chatter notes or activities; propagates status/pause to all orders on consolidated invoices.
- **Migration (`18.0.8.0.0`)**: Backfills `mollie_charge_finished = TRUE` on existing posted accepted renewal invoices. Performs no charges, no emails, no status changes, and keeps the switch OFF.

---

## Going Live (Switch ON, Switch OFF & Rollback)

### Turning the Switch ON
1. Ensure the **portal discount fix** is live first (the new flow charges the draft invoice total and holds orders if a discount is missing on the invoice).
2. Update the module to `18.0.8.0.0` with **New renewal flow = OFF**, in the afternoon after the daily renewal run.
3. Open **Mollie → No Usable Mandate** and mark customers who pay another way as **Pays another way than Mollie** (`mollie_exempt`).
4. Turn **New renewal flow = ON** right after a daily renewal run so there is nearly a full day before the next run.
5. For the first 3 days, compare each Mollie charge against its Odoo invoice and fulfillment delivery.

### Turning the Switch OFF (Emergency)
- Open charges (`started`, `accepted`, `unknown`) are still finished safely by the 5-minute recovery job (with Monta context).
- Left-behind automatic renewal drafts are placed on HOLD `blocked` (never charged while OFF).
- Orders already on hold are skipped by the legacy loop and must be resolved by Finance.

### Rolling Back to an Older Version
1. Turn **New renewal flow = OFF** first.
2. Wait for all open charges to finish and resolve every order in **Mollie → Renewals on Hold**.
3. Only then install the previous module version.

---

## 26-Case Test Coverage Matrix

| # | Case | Covered By |
|---|---|---|
| 1* | Normal renewal, SEPA `pending` (ON & OFF) | `test_mollie_step2.py::test_normal_sepa_pending_posts_invoice_sets_monta_fields_and_clears_exception`, `test_mollie_step1.py::test_switch_off_keeps_legacy_renewal_charging_flow` |
| 2* | Card `paid` at once (ON & OFF) | `test_mollie_step2.py::test_card_paid_immediately_creates_payment_and_marks_invoice_paid`, `test_mollie_subscription.py::test_paid_creates_mollie_transaction_and_payment` |
| 3 | One-time product in order | `test_mollie_step2.py::test_one_time_product_charges_invoice_amount_only` |
| 4 | Discount missing on invoice | `test_mollie_step2.py::test_invoice_amount_higher_than_recurring_total_holds_amount` |
| 5 | Discount with negative quantity | `test_mollie_step2.py::test_negative_quantity_line_holds_amount` |
| 6 | Credit note or zero total | `test_mollie_step2.py::test_zero_or_negative_or_credit_note_holds_credit` |
| 7 | HTTP 422 refusal | `test_mollie_step2.py::test_http_422_and_status_failed_hold_refused_with_retry_date` |
| 8 | HTTP 201 with status `failed` | `test_mollie_step2.py::test_http_422_and_status_failed_hold_refused_with_retry_date` |
| 9 | Second refusal | `test_mollie_step4.py::test_two_refusals_across_two_invoices_and_auto_pause_setting` |
| 10 | Retry after 3 days | `test_mollie_step4.py::test_retry_deletes_old_draft_creates_new_invoice_charges_once_and_moves_date` |
| 11 | No mandate | `test_mollie_step2.py::test_no_usable_mandate_holds_no_mandate`, `test_mollie_step4.py::test_no_mandate_five_days_then_good_mandate_released_and_charged_once` |
| 12 | Order exempt | `test_mollie_step2.py::test_exempt_order_posts_without_mollie_call` |
| 13 | Order of another company | `test_mollie_step2.py::test_other_company_order_uses_standard_odoo_without_mollie` |
| 14 | No API key & HTTP 401 | `test_mollie_step2.py::test_missing_api_key_and_http_401_hold_settings_one_activity_per_day`, `test_mollie_step4.py::test_http_401_for_five_days_then_good_key_charged_once` |
| 15 | Timeout, payment exists at Mollie | `test_mollie_step3.py::test_pass2_timeout_payment_found_by_charge_ref_finishes_with_monta_dates` |
| 16 | Timeout, payment does not exist | `test_mollie_step3.py::test_pass2_not_found_releases_after_2h_and_blocks_after_3_attempts` |
| 17 | Error while posting after accepted charge | `test_mollie_step2.py::test_action_post_failure_after_accepted_charge_blocks_second_charge`, `test_mollie_step3.py::test_pass1_accepted_draft_recovered_and_posting_failure_alerts_once` |
| 18 | Two batches / two runs on one day | `test_mollie_step2.py::test_same_day_accepted_charge_unlinked_unknown_and_linked_blocked`, `test_mollie_step4.py::test_release_three_times_same_day_and_switch_off_releases_nothing` |
| 19 | Renewal date in the past | `test_mollie_step2.py::test_normal_sepa_pending_posts_invoice_sets_monta_fields_and_clears_exception` |
| 20 | Two orders on one invoice | `test_mollie_step2.py::test_consolidated_invoice_two_orders_charges_once_and_updates_both`, `test_mollie_step5.py::test_consolidated_invoice_propagates_status_and_pause_to_all_orders` |
| 21 | Newest mandate only `customer-present` | `test_mollie_step1.py::test_mandate_scope_skips_customer_present_and_uses_older_usable` |
| 22 | SEPA fails later & full chargeback | `test_mollie_subscription.py::test_chargeback_reverses_payment_and_reopens_invoice`, `test_mollie_step5.py::test_pre_switch_pending_sepa_books_and_reverses_with_switch_on` |
| 23 | Webhook before commit & twice | `test_mollie_step5.py::test_webhook_lock_error_returns_500_without_note_or_activity`, `test_mollie_step5.py::test_two_parallel_webhooks_create_only_one_payment` |
| 24 | Held draft posted by hand | `test_mollie_step4.py::test_manual_invoice_actions_block_open_charge_and_clear_hold_on_empty_state` |
| 25 | Paused order is resumed | `test_mollie_step4.py::test_subscription_transitions_while_on_hold` |
| 26* | All existing 7.6.0 tests | `tests/test_mollie_subscription.py` |
