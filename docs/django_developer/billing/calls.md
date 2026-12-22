# Billing calls and events

> Design contract. Not built yet. See [README.md](README.md).

Import from `mojo.apps.billing.services`. The public functions live in one module, `billing`.

## Calls

Every call that saves something takes a required `actor`: a small object built by the server with the kind (`staff`, `customer`, `guest`, `system`), user id, API key id when a key made the request, and credential kind. It fills `created_by`, the audit trail and the idempotency scope. The tables leave it out. `key` means `idempotency_key`, `rev` means `expected_revision`.

| Pricing and invoices | What it does |
|---|---|
| `get_account(group=None, user=None, issuer=None, create=False)` | Find or create the payer |
| `preview(account, lines, discounts=None, shipping_option=None, ship_to=None)` | Full priced result. Saves nothing. |
| `create_invoice(account, lines, discounts=None, shipping_option=None, ship_to=None, reference="", po_number="", customer_note="", key=None)` | Same arguments and same math as `preview`. Returns a draft. |
| `add_line(invoice, line, rev)`, `remove_line(invoice, line, rev)` | Edit a draft |
| `add_discount(target, name, percent_bps=None, fixed_amount=None, covers=None, starts_on=None, ends_on=None, reason="", key=None)` | Discount an account, subscription or draft |
| `end_discount(discount, ends_on, reason)` | Stop a discount. Issued invoices do not change. |
| `add_pending(account, line, key)`, `remove_pending(item, reason)` | Put a charge on the next invoice, or take it off before billing |
| `issue(invoice, rev, send=True)` | Final price, tax and number |
| `send(invoice, key)` | Email the invoice or receipt |
| `void(invoice, reason, rev, rebill=False)`, `rebill(invoice)` | Cancel an unpaid invoice. `rebill` lets the period be billed again, at once or later. |
| `credit(invoice, lines, reason, key)` | Issue a credit note |
| `status(invoice)` | Shown status, balance, hold and disputed flag |

| Money | What it does |
|---|---|
| `start_payment(invoice, source, method_kind=None, payment_method=None, amount=None, key=None)` | Open the one attempt and return what the browser needs |
| `record_payment(invoice, amount, method_kind, reference, received_on, key)` | Staff record a check, wire or cash |
| `return_manual_payment(payment, amount, reason, key)` | Correct a bounced check or a mistake. Manual payments only. |
| `use_credit(invoice, amount=None, key=None)` | Apply account credit |
| `grant_credit(account, amount, reason, key)` | Goodwill credit |
| `refund(payment, amount, reason, key, credit_note=None)` | Return unused cash credit |
| `approve(request)`, `reject(request, reason)` | Decide an `ApprovalRequest` |
| `save_method(account, key)`, `remove_method(method)`, `set_default_method(account, method)` | Saved payment methods |
| `set_autopay(account, enabled, method=None, max_amount=None, consent_version=None)` | Customers turn it on or off. Staff can only turn it off. |
| `approve_autopay(invoice)` | The customer allows a charge that was held |

| Plans, accounts and links | What it does |
|---|---|
| `subscribe(account, plan, quantity=1, starts_on=None, custom_unit_amount=None, beneficiary_group=None, reference="", detail=None, key=None)` | Start a plan |
| `change(subscription, plan=None, quantity=None, custom_unit_amount=None, force=False, preview=False, rev=None, key=None)` | Change a plan. `preview=True` returns the cost and date and saves nothing. |
| `cancel_change(subscription, rev)` | Drop a waiting change |
| `cancel(subscription, at_period_end=True, reason="", rev=None, key=None)` | End a plan |
| `update_account(account, rev, **fields)` | Contact, address, terms and customer switches. Never autopay or methods. |
| `set_parent_access(account, parent, enabled)` | Allow one named parent group to see this account |
| `save_plan(rev=None, **fields)`, `add_price(plan, currency, unit_amount, starts_on)` | Plans. A price is added, never edited. |
| `save_shipping_option(rev=None, **fields)` | Shipping choices |
| `save_issuer(rev=None, **fields)` | Business profile, except the approval limit |
| `change_approval_limit(issuer, amount, rev, key)` | A higher limit, or none, returns an `ApprovalRequest` |
| `save_provider(rev=None, **fields)`, `save_accounting(rev=None, **fields)`, `disconnect_accounting(connection, rev)` | Connections. Secrets can be set, never read. |
| `submit_exemption(account, region, reason, certificate_number, certificate_file, starts_on, expires_on)` | Staff add a tax certificate for review |
| `hold(account, reason)`, `release_hold(account)`, `close(account)` | Account state. Closing needs a zero balance and no active plans. |
| `create_link(invoice, recipient)`, `revoke_links(invoice)` | Pay-by-link |
| `review_exemption(exemption, approved, reason)` | Accept or reject a tax certificate |

A call that needs a second person returns the `ApprovalRequest` instead of the money record. See [access.md](access.md).

One line shape everywhere: `kind`, `description`, `quantity`, `unit_amount`, `tax_category`, `accounting_code`, `period_start`, `period_end`, `reference`, `detail`. A negative `unit_amount` is refused. Use `add_discount`.

These are trusted Python calls. They check state and money rules but not who is asking. The REST layer checks access first, through `RestMeta` and inside each action. See [access.md](access.md#rest). A project that calls them for a user must do the same.

### Issue

1. Outside any transaction, get the tax calculation for a fingerprint of the draft.
2. In one transaction, lock the account and draft, confirm the revision and fingerprint still match, freeze everything, take the number, and write the `invoice.issued` event.
3. Record the tax transaction with the provider using the invoice's `uuid` as the idempotency key. Confirm first that the invoice is not void. If the call fails, the invoice stays issued with `tax_status = "pending"` and the daily run retries.

If tax cannot be calculated, the invoice stays a draft and staff see why. It is never issued with a guessed or zero tax.

### Repeats and locks

- The same idempotency key with the same input returns the first result, after checking access again. Different input is refused with `idempotency_conflict`.
- Lock order: account, subscription, invoice, payment, credit ledger, number sequence.
- No database transaction or row lock is held during a provider call. Save the intent, call, then save the answer.
- A timeout becomes `unknown`. Ask the provider by our idempotency key before doing anything else.

## Provider interface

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

   A refund made in the provider's own dashboard is saved as a `Refund` with `source = "provider"`. It takes cash credit from that payment. If there is not enough, the shortfall is recorded as negative credit. It always raises an incident, because it skipped our approval rules.
4. Apply the state move. Out-of-order events are harmless because the fresh read decides.

A daily check compares recent provider payments, refunds, disputes and payouts with ours and catches missed webhooks.

## Events for projects

A project registers `billing.on(kind, handler)`. Handlers run in a job after commit, at least once, and receive the `BillingEvent`. They must be safe to repeat.

| Area | Events |
|---|---|
| Invoice | `invoice.issued`, `invoice.paid`, `invoice.overdue`, `invoice.final_notice`, `invoice.reopened`, `invoice.voided`, `credit_note.issued` |
| Payment | `payment.pending`, `payment.cleared`, `payment.failed`, `payment.returned`, `payment.hold_ended`, `payment.action_required`, `refund.succeeded`, `refund.failed`, `dispute.opened`, `dispute.closed` |
| Subscription | `subscription.started`, `subscription.changed`, `subscription.change_scheduled`, `subscription.renewal_notice`, `subscription.past_due`, `subscription.ended` |

Every event carries `event`, `kind`, `created`, `account`, `mode`, the related record `uuid` values, `reference`, `amount` and `currency`. It never carries a name, email, address, internal note or provider secret.

## Daily run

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

| Setting | Default | Purpose |
|---|---|---|
| `BILLING_ALLOW_FAKE_PROVIDER` | `False` | Allow the test provider |
| `BILLING_LIVE_ENABLED` | `False` | Allow live provider calls |
| `BILLING_EMAIL_ENABLED` | `False` | Send customer email |
| `BILLING_GUEST_LINK_DAYS` | `30` | Life of a pay-by-link |
| `BILLING_AUTORUN_ENABLED` | `False` | Turn on the daily run |

These are read from file settings only, not from database settings. Business choices live on `IssuerProfile`.
