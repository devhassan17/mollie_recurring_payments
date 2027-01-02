# Changelog

## 18.0.8.0.0
- Added invoice-first Mollie renewal flow behind the `New renewal flow` feature switch (default OFF).
- Added recurring mandate scope filtering (`customer-not-present`) with `no_recurring_scope` status and Finance activity alerting.
- Added `mollie_exempt` ("Pays another way than Mollie") protected to Sales/Accounting Managers.
- Added crash-safe charging inside `_process_auto_invoice` with row locking, zero-SQL POST window, serialization retries, and `mollie_renewal_date` duplicate protection.
- Added 5-minute recovery (`_mollie_recover_renewals`, Passes 1–6) for `accepted`, `started`/`unknown`, left-behind drafts, stale `payment_exception`, unbooked `paid` invoices, and unsent recovered invoice emails.
- Added hold management (`amount`, `credit`, `no_mandate`, `refused`, `unknown`, `settings`, `blocked`), automatic retries (`mollie_retry_days`, default 3), 2nd-refusal escalation, daily summary activity, **Renewals on Hold** & **No Usable Mandate** menus, and manager action buttons.
- Hardened legacy payment handlers and webhook controller (never posts a draft on failure, protects new-flow drafts, locks tx/invoice rows before booking, returns HTTP 500 on DB lock/serialization contention, propagates status/pause to all orders on consolidated invoices).
- Added `migrations/18.0.8.0.0/post-migrate.py`, `FINANCE_MANUAL.md`, and `RELEASE_NOTES_8.0.0.md`.

## 18.0.7.6.0
- Registered actual Mollie collected amount on `payment.transaction` with Finance mismatch alert.
