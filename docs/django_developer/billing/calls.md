# Billing calls and events

> The calls under [Built](#built) exist. Everything after it is a design contract. The number is the maestro task that adds it. See [README.md](README.md).

## Built

Import the module you need from `mojo.apps.billing.services`.

| `accounts` | What it does |
|---|---|
| `get_account(group=None, user=None, issuer=None, currency=None, mode="live", create=False, **fields)` | The payer's account, or `None`. Send a group or a user, not both. `issuer` is an `IssuerProfile` or its `slug`, and may be left out when only one is active. `currency` defaults to the issuer's. With `create=True` a missing account is created from `fields`, which must include `name`. An existing one comes back unchanged. |
| `recipients(account)` | Every address billing email goes to, main one first, without repeats |

| `invoices` | What it does |
|---|---|
| `create_invoice(account, lines, reference="", po_number=None, due_on=None, customer_note="", internal_notes="", payment_instructions="", key=None, request=None)` | A draft. Each line has `description`, `quantity`, `unit_amount` and `detail`. Without `po_number` it takes the account's. |
| `issue(invoice, due_on=None, key=None, expected_revision=None, request=None)` | Freeze both parties, date it and number it |
| `void(invoice, reason, key=None, expected_revision=None, request=None)` | Cancel a draft or an issued invoice. Refused while payment money is on it. Credit used on it goes back. |
| `write_off(invoice, reason, key=None, expected_revision=None, request=None)` | Stop expecting the rest of the balance |
| `status(invoice)` | Whether it is paid and its money has cleared. See [below](#has-it-been-paid). |

| `payments` | What it does |
|---|---|
| `record_payment(account, amount, method_kind, received_on, key, invoices=(), reference="", hold_until=None, expected_revision=None, request=None)` | Record money received. `invoices` is a list of `{"invoice": id, "amount": n}`, paid in that order. Without `amount` an invoice takes what it still owes, or what the payment has left. The rest of the payment becomes credit. `expected_revision` is the account's. |
| `use_credit(invoice, amount=None, key=None, expected_revision=None, request=None)` | Pay an invoice from the account's credit. Without `amount` it uses as much as it can. |
| `return_payment(payment, reason, key=None, expected_revision=None, request=None)` | Take back a payment that bounced or was a mistake. Every invoice it paid opens again. |

- **These are trusted calls.** They check state and money rules, not who is asking. The REST layer checks access first. A project that calls them for a user must do the same.
- `key` is the request ID, a UUID. Repeating a call with the same key and the same input returns the same record and does nothing more. The same key with other input is refused. Only `record_payment` insists on one. Use one wherever a job can run twice.
- `expected_revision` refuses the call when the record has moved on. Leave it out when nobody was looking at a page.
- `request` records who did it. Without one the event says `system`.
- A call returns the record as stored after it. The object you passed in is not updated.
- A refusal is a `BillingError` with an `error_code`. Nothing has been saved, so the same key can be used again after a fix. The codes are in the [REST API](../../web_developer/billing/README.md#basics).
- Change other fields, such as an account's address, with an ordinary REST edit or `atomic_save()` after `set_expected_revision(row.revision)`. Do not `save()` a loaded row. That writes every column back, including balances that may have moved.

### Has it been paid?

`invoices.status(invoice)` returns `state`, `status`, `mode`, `currency`, `total_amount`, `balance_amount`, `is_paid`, `funds_cleared` and `hold_until`.

- `is_paid`: issued, no balance and nothing written off.
- `funds_cleared`: paid, and no payment on it is still inside its `hold_until`. **Ship goods on this one.** Check `mode` too, so a test invoice never ships anything.
- It is one query. It takes no lock and never commits, so it is safe inside your own transaction. It reads the primary database.

### Locks

- Every call that changes an invoice or a payment locks the `BillingAccount` row, and that is the only lock apart from the number sequence, which `issue` takes last. So two requests for one account wait for each other, and requests for different accounts do not.
- Work on one account per transaction, and keep it short. Issuing for several accounts in one outer transaction can deadlock on the number sequence. PostgreSQL then cancels one of them.

## Later calls

| Pricing and invoices | What it does |
|---|---|
| `preview(account, lines, discounts=None, shipping_option=None, ship_to=None)` | Full priced result. Saves nothing. (#14830) |
| `create_invoice(..., discounts=None, shipping_option=None, ship_to=None)` | The same math as `preview` (#14830) |
| `add_line(invoice, line, expected_revision)`, `remove_line(invoice, line, expected_revision)` | Edit a draft (#14830) |
| `add_discount(target, name, percent_bps=None, fixed_amount=None, covers=None, starts_on=None, ends_on=None, reason="", key=None)` | Discount an account, subscription or draft (#14830) |
| `end_discount(discount, ends_on, reason)` | Stop a discount. Issued invoices do not change. (#14830) |
| `credit(invoice, lines, reason, key)` | Issue a credit note (#14830) |
| `add_pending(account, line, key)`, `remove_pending(item, reason)` | Put a charge on the next invoice, or take it off before billing (#14834) |
| `rebill(invoice)` | Let the period of a voided invoice be billed again, at once or later (#14834) |
| `send(invoice, key)` | Email the invoice or receipt (#14836) |

| Money | What it does |
|---|---|
| `start_payment(invoice, source, method_kind=None, payment_method=None, amount=None, key=None)` | Open the one attempt and return what the browser needs (#14831) |
| `grant_credit(account, amount, reason, key)` | Goodwill credit (#14830) |
| `refund(payment, amount, reason, key, credit_note=None)` | Return unused money (#14833) |
| `approve(approval, request)`, `reject(approval, reason, request)` | Decide an `ApprovalRequest`. `request` is required, because it says who decided. (#14830) |
| `save_method(account, key)`, `remove_method(method)`, `set_default_method(account, method)` | Saved payment methods (#14831) |
| `set_autopay(account, enabled, method=None, max_amount=None, consent_version=None)` | Customers turn it on or off. Staff can only turn it off. (#14831) |
| `approve_autopay(invoice)` | The customer allows a charge that was held (#14831) |

| Plans, accounts and links | What it does |
|---|---|
| `subscribe(account, plan, quantity=1, starts_on=None, custom_unit_amount=None, beneficiary_group=None, reference="", detail=None, key=None)` | Start a plan (#14834) |
| `change(subscription, plan=None, quantity=None, custom_unit_amount=None, force=False, preview=False, expected_revision=None, key=None)` | Change a plan. `preview=True` returns the cost and date and saves nothing. (#14834) |
| `cancel_change(subscription, expected_revision)` | Drop a waiting change (#14834) |
| `cancel(subscription, at_period_end=True, reason="", expected_revision=None, key=None)` | End a plan (#14834) |
| `add_price(plan, currency, unit_amount, starts_on)` | A price is added, never edited (#14834) |
| `hold(account, reason)`, `release_hold(account)`, `close(account)` | Account state. Closing needs a zero balance and no active plans. (#14834) |
| `change_approval_limit(issuer, amount, expected_revision, key)` | A higher limit, or none, returns an `ApprovalRequest` (#14830) |
| `submit_exemption(account, region, reason, certificate_number, certificate_file, starts_on, expires_on)`, `review_exemption(exemption, approved, reason)` | Tax certificates (#14832) |
| `create_link(invoice, recipient)`, `revoke_links(invoice)` | Pay-by-link (#14836) |
| `disconnect_accounting(connection, expected_revision)` | Accounting (#14838) |
| `set_parent_access(account, parent, enabled)` | Allow one named parent group to see this account (no task yet) |

- Later calls follow the built ones: `key`, `expected_revision` and `request` mean the same, and each locks the account first.
- Plain records, such as plans, shipping options, providers and accounting connections, are saved with ordinary REST edits and have no call. Secrets can be set, never read.
- A call that needs a second person returns the `ApprovalRequest` instead of the money record. See [access.md](access.md#second-approval).
- Lines later also take `kind`, `tax_category`, `accounting_code`, `period_start`, `period_end` and `reference`. A negative `unit_amount` stays refused. Use `add_discount`.

### Issue with tax (#14832)

1. Outside any transaction, get the tax calculation for a fingerprint of the draft.
2. In one transaction, lock the account, confirm the draft's revision and fingerprint still match, freeze everything, take the number, and write the `invoice.issued` event.
3. Record the tax transaction with the provider using the invoice's `uuid` as the idempotency key. Confirm first that the invoice is not void. If the call fails, the invoice stays issued with `tax_status = "pending"` and the daily run retries.

If tax cannot be calculated, the invoice stays a draft and staff see why. It is never issued with a guessed or zero tax.

### Calls to a provider

- No database transaction or row lock is held during a provider call. Save the intent, call, then save the answer.
- A timeout becomes `unknown`. Ask the provider by our idempotency key before doing anything else.

## Provider interface

Later, #14831.

A provider subclasses `BillingProviderBase` and declares `capabilities`. Unsupported work raises `NotSupported` and the UI hides it.

`ensure_customer`, `start_payment`, `charge_saved_method`, `get_payment`, `find_payment`, `cancel_payment`, `start_save_method`, `get_method`, `remove_method`, `refund`, `get_refund`, `get_dispute`, `list_payouts`, `get_payout_items`, `verify_webhook`, `list_changes_since`, `check_connection`.

Tax is a separate interface, so a payment provider can be used with another tax service: `calculate`, `commit`, `reverse`, `validate_tax_id`.

The `fake` provider works only in `test` mode and only when `BILLING_ALLOW_FAKE_PROVIDER` is on. It is off by default.

### Webhooks

1. Check the signature on the raw body with that provider row's secret. Refuse old timestamps.
2. Save `ProviderEvent` and queue the job. A repeat queues it again unless it is already `done` or `ignored`.
3. A job reads the object fresh from the provider and matches it by type. A mismatch changes no payment and raises an incident.

   | Object | Must match |
   |---|---|
   | Payment | Provider, mode, provider account, customer, amount, currency and our reference on a saved attempt |
   | Refund or dispute | A saved payment, through the provider's payment reference, in the same currency |
   | Payout | Provider, mode and provider account |

   Every refund we send carries our `Refund` `uuid`. A refund with our `uuid` updates that row, even when our own call timed out. Only a refund without one is imported.

   A refund made in the provider's own dashboard is saved as a `Refund` with `source = "provider"`. It takes unused money from that payment. Anything missing is recorded as a shortfall. It always raises an incident, because it skipped our approval rules.
4. Apply the state move. Out-of-order events are harmless because the fresh read decides.

A daily check compares recent provider payments, refunds, disputes and payouts with ours and catches missed webhooks.

## Events for projects

Later, #14831. Billing writes a `BillingEvent` row for every change today, but does not send it anywhere yet. Until then a project calls `invoices.status()`.

A project registers `billing.on(kind, handler)`. Handlers run in a job after commit, at least once, and receive the `BillingEvent`. They must be safe to repeat.

| Area | Events |
|---|---|
| Invoice | `invoice.issued`, `invoice.paid`, `invoice.overdue`, `invoice.final_notice`, `invoice.reopened`, `invoice.voided`, `credit_note.issued` |
| Payment | `payment.pending`, `payment.cleared`, `payment.failed`, `payment.returned`, `payment.hold_ended`, `payment.action_required`, `refund.succeeded`, `refund.failed`, `dispute.opened`, `dispute.closed` |
| Subscription | `subscription.started`, `subscription.changed`, `subscription.change_scheduled`, `subscription.renewal_notice`, `subscription.past_due`, `subscription.ended` |

Every event carries `event`, `kind`, `created`, `account`, `mode`, the related record `uuid` values, `reference`, `amount` and `currency`. It never carries a name, email, address, internal note or provider secret.

## Daily run

Later, #14834.

It runs in each issuer's time zone, catches up missed days, and is safe to run twice:

1. Apply changes and endings that are due.
2. Send annual renewal notices 30 days ahead.
3. Bill due periods, adding waiting charges and starting discounts.
4. Charge autopay invoices that are due. Retry a failed card after 3, 5 and 7 days. Retry a failed bank debit once, after 3 days, and only for insufficient funds. An expired card or refused consent is not retried.
5. Send reminders 3 days before, on the due date, then 7, 14 and 30 days after. One email per account per day covers all its invoices. Day 30 sends `invoice.final_notice`.
6. Check provider records, payout totals and money rules.

A separate hourly run ends upgrade offers, payment attempts and approval requests that have expired.

Autopay does not charge when the account is on hold, the invoice is disputed, the amount is over the customer's ceiling, the annual notice was not sent in time, or the amount is more than twice the last invoice for the same subscription. The customer must then approve that one charge, or staff collect it another way.

A lost dispute or an unauthorized bank return turns autopay off and ends the consent. That invoice is never charged automatically again. The customer has to turn autopay back on.

## Settings

Billing reads no settings of its own today. These come later:

| Setting | Default | Purpose |
|---|---|---|
| `BILLING_ALLOW_FAKE_PROVIDER` | `False` | Allow the test provider |
| `BILLING_LIVE_ENABLED` | `False` | Allow live provider calls |
| `BILLING_EMAIL_ENABLED` | `False` | Send customer email |
| `BILLING_GUEST_LINK_DAYS` | `30` | Life of a pay-by-link |
| `BILLING_AUTORUN_ENABLED` | `False` | Turn on the daily run |

These are read from file settings only, not from database settings. Business choices live on `IssuerProfile`.
