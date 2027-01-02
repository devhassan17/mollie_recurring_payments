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
| 1* | Normal renewal, SEPA `pending` (ON & OFF) | `test_mollie_step2.py::test_normal_renewal_sepa_pending`, `test_mollie_step1.py::test_switch_off_daily_run_charges_like_7_6_0`, `test_mollie_subscription.py::test_sepa_pending_stays_open_until_paid` |
| 2* | Card `paid` at once (ON & OFF) | `test_mollie_step2.py::test_normal_renewal_card_paid_immediately`, `test_mollie_subscription.py::test_paid_card_ideal_renewal_posts_on_mollie_journal` |
| 3 | One-time product in order | `test_mollie_step5.py::test_one_time_product_in_order_charges_recurring_invoice_only` |
| 4 | Discount missing on invoice | `test_mollie_step2.py::test_higher_invoice_amount_holds_amount` |
| 5 | Discount with negative quantity | `test_mollie_step2.py::test_credit_note_zero_total_and_negative_qty_hold_credit` |
| 6 | Credit note or zero total | `test_mollie_step2.py::test_credit_note_zero_total_and_negative_qty_hold_credit` |
| 7 | HTTP 422 refusal | `test_mollie_step2.py::test_http_422_and_201_failed_hold_refused` |
| 8 | HTTP 201 with status `failed` | `test_mollie_step2.py::test_http_422_and_201_failed_hold_refused` |
| 9 | Second refusal | `test_mollie_step4.py::test_two_refusals_across_two_invoices_and_auto_pause_setting` |
| 10 | Retry after 3 days | `test_mollie_step4.py::test_retry_deletes_old_draft_creates_new_invoice_charges_once_and_moves_date` |
| 11 | No mandate | `test_mollie_step2.py::test_no_mandate_syncs_once_and_holds_or_succeeds`, `test_mollie_step4.py::test_no_mandate_five_days_then_good_mandate_released_and_charged_once` |
| 12 | Order exempt | `test_mollie_step2.py::test_exempt_order_and_other_company_post_without_charge` |
| 13 | Order of another company | `test_mollie_step2.py::test_exempt_order_and_other_company_post_without_charge` |
| 14 | No API key & HTTP 401 | `test_mollie_step2.py::test_missing_api_key_and_http_401_hold_settings_one_activity_per_day`, `test_mollie_step4.py::test_http_401_for_five_days_then_good_key_charged_once` |
| 15 | Timeout, payment exists at Mollie | `test_mollie_step3.py::test_changed_partner_customer_id_still_found_via_saved_charge_customer_id` |
| 16 | Timeout, payment does not exist | `test_mollie_step3.py::test_not_found_left_behind_charges_attempt_plus_1_and_caps_at_3` |
| 17 | Error while posting after accepted charge | `test_mollie_step2.py::test_action_post_failure_after_accepted_charge_blocks_second_charge`, `test_mollie_step3.py::test_accepted_posting_fails_twice_one_activity_and_does_not_stop_other` |
| 18 | Two batches / two runs on one day | `test_mollie_step2.py::test_already_charged_today_unlinked_unknown_and_second_renewal_blocked`, `test_mollie_step4.py::test_release_three_times_same_day_and_switch_off_releases_nothing` |
| 19 | Renewal date in the past | `test_mollie_step5.py::test_past_renewal_date_charged_and_invoiced_once` |
| 20 | Two orders on one invoice | `test_mollie_step2.py::test_consolidated_invoice_two_orders_and_different_customers_blocked`, `test_mollie_step5.py::test_consolidated_invoice_propagates_status_and_pause_to_all_orders` |
| 21 | Newest mandate only `customer-present` | `test_mollie_step1.py::test_mandate_newest_customer_present_uses_older_customer_not_present` |
| 22 | SEPA fails later & full chargeback | `test_mollie_subscription.py::test_full_chargeback_reopens_invoice_and_pauses`, `test_mollie_step5.py::test_pre_switch_pending_sepa_books_and_reverses_with_switch_on` |
| 23 | Webhook before commit & twice | `test_mollie_step5.py::test_webhook_lock_error_returns_500_without_note_or_activity`, `test_mollie_step5.py::test_two_parallel_webhooks_create_only_one_payment` |
| 24 | Held draft posted by hand | `test_mollie_step4.py::test_manual_invoice_actions_block_open_charge_and_clear_hold_on_empty_state` |
| 25 | Paused order is resumed | `test_mollie_step4.py::test_subscription_transitions_while_on_hold` |
| 26* | All existing 7.6.0 tests | `tests/test_mollie_subscription.py` |

