# Billing calls and events

> Everything up to [Settings](#settings) is built. From [Later calls](#later-calls) on it is a design contract. The number is the maestro task that adds it. See [README.md](README.md).

## Built

Import the module you need from `mojo.apps.billing.services`.

| `accounts` | What it does |
|---|---|
| `get_account(group=None, user=None, issuer=None, currency=None, mode="live", create=False, **fields)` | The payer's account, or `None`. Send a group or a user, not both. `issuer` is an `IssuerProfile` or its `slug`, and may be left out when only one is active. `currency` defaults to the issuer's. With `create=True` a missing account is created from `fields`, which must include `name`. An existing one comes back unchanged. |
| `recipients(account)` | Every address billing email goes to, main one first, without repeats |

| `invoices` | What it does |
|---|---|
| `create_invoice(account, lines=None, discounts=None, shipping=None, ship_to=None, include_pending=False, reference="", po_number=None, due_on=None, customer_note="", internal_notes="", payment_instructions="", key=None, request=None)` | A priced draft. See [What goes on a draft](#what-goes-on-a-draft). Without `po_number` it takes the account's. |
| `preview(account, lines=None, discounts=None, shipping=None, ship_to=None, include_pending=False)` | The price of that draft as a plain dict: `currency`, `subtotal_amount`, `discount_amount`, `shipping_amount`, `total_amount`, `discounts`, `shipping`, `ship_to` and `lines`. Takes no lock and saves nothing. |
| `issue(invoice, due_on=None, key=None, expected_revision=None, request=None)` | Freeze both parties, date it and number it. The amounts stay as they were on the draft. A draft without lines is refused. |
| `void(invoice, reason, key=None, expected_revision=None, request=None)` | Cancel a draft or an issued invoice. Refused while payment money is on it, while an [online payment](#an-open-online-payment) is open, or when it has a credit note. Credit used on it goes back. Charges and discounts that were waiting for the next invoice wait again. |
| `write_off(invoice, reason, key=None, expected_revision=None, request=None)` | Stop expecting the rest of the balance |
| `status(invoice)` | Whether it is paid and its money has cleared. See [below](#has-it-been-paid). |

| `drafts` | What it does |
|---|---|
| `add_line(invoice, reason, key=None, expected_revision=None, request=None, **line)` | Add a line to a draft. `line` is `description`, `quantity`, `unit_amount`, `kind`, `tax_category` and `detail`. The kind is `charge` unless you send another. |
| `remove_line(invoice, line, key=None, expected_revision=None, request=None)` | Take a line off a draft. `line` is its id. |
| `add_discount(invoice, reason, key=None, expected_revision=None, request=None, **discount)` | Discount this draft only. `discount` is `name`, `percent_bps` or `fixed_amount`, and `covers`. |
| `remove_discount(invoice, discount, key=None, expected_revision=None, request=None)` | Take a discount off a draft, also one that came from the account. `discount` is its `key` in `invoice.discounts`. |
| `set_shipping(invoice, option=None, weight=None, amount=None, ship_to=None, key=None, expected_revision=None, request=None)` | Choose how a draft ships. Without `ship_to` it keeps the draft's address, or else takes the account's. Without an `option` there is no shipping, and the address is cleared unless you send one. |

Each one prices the draft again and returns it.

| `discounts` | What it does |
|---|---|
| `add_discount(account, name, percent_bps=None, fixed_amount=None, covers=None, starts_on=None, ends_on=None, next_invoice_only=False, reason=None, key=None, request=None)` | Give an account a discount. New drafts take it. Needs a `reason`, and exactly one of `percent_bps` and `fixed_amount`. Send everything after `account` by name. |
| `end_discount(discount, reason, ends_on=None, key=None, expected_revision=None, request=None)` | Stop it now, or after the day `ends_on`, which can only come sooner than the day it has. Drafts and invoices keep their copy. |

| `pending` | What it does |
|---|---|
| `add_pending(account, description, unit_amount, quantity=1, tax_category="", detail=None, reason=None, key=None, request=None)` | Put a charge on the next invoice created with `include_pending`. Needs a `reason`. |
| `remove_pending(item, reason, key=None, expected_revision=None, request=None)` | Take it off before it is billed |

| `credits` | What it does |
|---|---|
| `credit(invoice, reason, lines=None, customer_note="", key=None, expected_revision=None, request=None)` | Credit an issued invoice and return the `CreditNote`. `lines` is a list of `{"line": id, "amount": n}`, each line once. Without `amount`, or without `lines`, it takes all that is left. See [Credit notes](records.md#credit-notes). |

| `payments` | What it does |
|---|---|
| `record_payment(account, amount, method_kind, received_on, key, invoices=(), reference="", hold_until=None, reason="", expected_revision=None, request=None)` | Record money received. `invoices` is a list of `{"invoice": id, "amount": n}`, paid in that order. Without `amount` an invoice takes what it still owes, or what the payment has left. The rest of the payment becomes credit. With `method_kind="goodwill"` it gives credit instead, and needs a `reason`. `expected_revision` is the account's. |
| `use_credit(invoice, amount=None, key=None, expected_revision=None, request=None)` | Pay an invoice from the account's credit. Without `amount` it uses as much as it can. |
| `return_payment(payment, reason, key=None, expected_revision=None, request=None)` | Take back a payment that bounced or was a mistake. Every invoice it paid opens again. Refused for a payment that came through a provider, because the provider reports that one. |

| `attempts` | What it does |
|---|---|
| `start_payment(invoice, return_url, method=None, amount=None, key=None, expected_revision=None, request=None)` | Start an online payment and return the `PaymentAttempt`. Its `_redirect_url` is the page to send the customer to, or `None` when nothing is left for them to do. `method` is the `uuid` of a saved method, which is charged at once. Without `amount` it pays the balance. An open page for the same invoice is closed first. |
| `sync(attempt)` | Read the payment at the provider and apply the answer. Returns the attempt as it is now. Safe to repeat. |
| `run(call)` | Run a money call, and close an open online payment that is in its way. See [below](#an-open-online-payment). |
| `close_open(attempt)` | Close one open attempt at the provider and return it, or raise `PaymentInProgress` |

`methods` has the calls for [saved methods](providers.md#saved-methods), and `keys` has [`set_keys`](providers.md#add-the-row-and-its-keys).

| `approvals` | What it does |
|---|---|
| `run_or_ask(request, kind, target, key, expected_revision=None, **values)` | Run a call, or save it for a second person and raise `ApprovalNeeded`. `kind` is one from the [table](access.md#second-approval), but not `limit_change`. `target` is the account, invoice or payment it is about, and `values` are the call's other arguments. |
| `approve(approval, request, expected_revision=None)` | Do what was asked for. Returns the `ApprovalRequest`, now `approved` or `failed`. |
| `reject(approval, request, reason, expected_revision=None)` | Refuse it |

- **These are trusted calls.** They check state and money rules, not who is asking. The REST layer checks access first. A project that calls them for a user must do the same. They never ask for a second person either. Only the REST endpoints and `run_or_ask` do.
- `key` is the request ID, a UUID. Repeating a call with the same key and the same input returns the same record and does nothing more. For `start_payment` a repeat also reads an open payment again, and a closed one stays closed: use a new key for a new try. The same key with other input is refused. Only `record_payment` and `run_or_ask` insist on one. Use one wherever a job can run twice.
- `expected_revision` refuses the call when the record has moved on. Leave it out when nobody was looking at a page.
- `request` records who did it. Without one the event says `system`. `approve` and `reject` always need it, because it says who decided.
- A call returns the record as stored after it. The object you passed in is not updated.
- A refusal is a `BillingError` with an `error_code`. Nothing has been saved, so the same key can be used again after a fix. The two exceptions come from `start_payment`: after `payment_refused` the attempt is `failed` and needs a new key, and after `provider_unavailable` send the same key again. The codes are in the [REST API](../../web_developer/billing/README.md#basics).
- Change other fields, such as an account's address, with an ordinary REST edit or `atomic_save()` after `set_expected_revision(row.revision)`. Do not `save()` a loaded row. That writes every column back, including balances that may have moved.
- Issuers and shipping options are plain records too. Raising or removing an issuer's `second_approval_amount` waits only over REST. Your own `atomic_save()` changes it at once.

### What goes on a draft

`create_invoice` and `preview` take the same input and give the same price.

- `lines`: each has `description`, `quantity`, `unit_amount`, and optionally `kind` (`item`, `subscription` or `charge`), `tax_category` and `detail`. `kind` is `item` unless you send another. A negative `unit_amount` is refused. Use a discount.
- `discounts`: for this invoice only. Each has `name`, `percent_bps` or `fixed_amount`, `reason`, and optionally `covers`. The account's own discounts in force today are always added.
- `shipping`: `{"option": slug}`. An option priced by weight also needs `weight`, and a quoted one needs `amount`.
- `ship_to`: an address. With `shipping` and no `ship_to`, the draft takes the account's `shipping_address`, or else its `billing_address`.
- `include_pending`: also take every waiting charge, and the account's `next_invoice_only` discounts. `lines` may then be empty, as long as a charge is waiting.

### Examples

They share these imports, and an `account` in US dollars.

```python
import uuid

from mojo.apps.billing.models import ShippingOption
from mojo.apps.billing.services import (
    approvals, attempts, credits, discounts, drafts, invoices, payments, pending)

lines = [{"description": "Reader", "quantity": 1, "unit_amount": 12000}]
```

**A discount the account keeps**, here 10% until the end of June, and one for a single invoice:

```python
partner = discounts.add_discount(
    account, name="Partner", percent_bps=1000, ends_on="2027-06-30", reason="Yearly deal")
bill = invoices.create_invoice(
    account, lines, discounts=[{"name": "Sorry", "fixed_amount": 2000, "reason": "Late delivery"}])
bill.total_amount                               # 12000 - 1200 - 2000 = 8800
discounts.end_discount(partner, "Deal is over")  # this draft keeps it
```

**A charge that waits for the next invoice:**

```python
pending.add_pending(account, "Extra checks", 5, quantity=300, reason="Over the plan in November")
bill = invoices.create_invoice(account, include_pending=True)
bill.total_amount                               # 1500
```

**Shipping**, free from 100.00:

```python
ShippingOption(
    issuer=account.issuer, slug="ground", name="Ground", currency="USD", amount=1500,
    free_over_amount=10000, regions=["US"]).atomic_save()
home = {"line1": "1 Main St", "city": "Oakland", "region": "CA", "postal_code": "94607", "country": "US"}
price = invoices.preview(account, lines, shipping={"option": "ground"}, ship_to=home)
price["shipping_amount"], price["total_amount"]  # (0, 12000)
```

**Preview**, then create the same thing:

```python
order = {"lines": lines, "shipping": {"option": "ground"}, "ship_to": home, "include_pending": True}
price = invoices.preview(account, **order)
bill = invoices.create_invoice(account, reference="ORDER-7", **order)
bill.total_amount == price["total_amount"]      # True
```

**Changing a draft:**

```python
bill = drafts.add_line(bill, "Asked by phone", description="Rush job", quantity=1, unit_amount=5000)
bill = drafts.add_discount(bill, "Late delivery", name="Sorry", fixed_amount=2000)
bill = drafts.set_shipping(bill, None)          # the customer collects it
```

**A credit note** for part of a line, then for all that is left:

```python
bill = invoices.issue(bill)
line = bill.lines.first()
note = credits.credit(
    bill, "Arrived damaged", [{"line": line.pk, "amount": 3000}], customer_note="Sorry about the dent.")
credits.credit(bill, "Order cancelled")
invoices.status(bill).status                    # "credited"
```

**Goodwill**, credit nobody paid for:

```python
payments.record_payment(
    account, 1000, "goodwill", "2026-12-01", key=str(uuid.uuid4()), reason="Outage on November 28")
```

**Second approval.** The REST endpoints ask by themselves. A project's own staff endpoint that wants the same rule uses `run_or_ask`:

```python
@md.POST('orders/cancel')
@md.requires_perms("manage_billing")
@billing_errors                                 # from mojo.apps.billing.errors
def on_order_cancel(request):
    bill = find_order_invoice(request)          # your code, which also checks access to it
    note = attempts.run(lambda: approvals.run_or_ask(
        request, "credit_note", bill, request.DATA.get("idempotency_key"), reason="Order cancelled"))
    return {"status": True, "data": {"credit_note": note.number}}
```

Below the limit it credits the invoice. Otherwise `billing_errors` answers 200 with `data.approval`, and the credit note is made when someone else approves it, over REST or with `approvals.approve(approval, request)`. `attempts.run` closes an online payment that is still open on the invoice.

**An online payment**, for an account whose issuer has a [provider](providers.md#turn-it-on):

```python
attempt = attempts.start_payment(
    bill, "https://app.example.com/billing", key=str(uuid.uuid4()), request=request)
if attempt._redirect_url:
    ...                                         # send the customer there
attempt.status                                  # "action_required", or "succeeded" for a saved card
```

### An open online payment

An open attempt could still take the customer's money. So `void`, `credit`, `use_credit`, and `record_payment` for that invoice are refused with `payment_in_progress` while there is one. They are plain database calls and never talk to the provider themselves.

Wrap the call in `attempts.run`. It closes the open page at the provider and runs the call again:

```python
attempts.run(lambda: invoices.void(bill, "Ordered twice"))
```

The provider cannot be called inside a transaction. So put `run` around the outside of your own:

```python
def cancel_order():
    with transaction.atomic():
        order.cancel()                          # your code
        invoices.void(bill, "Order cancelled")

attempts.run(cancel_order)
```

- The function may run more than once. Each earlier try was rolled back, so do nothing in it that a rollback cannot undo.
- Inside an open transaction `run` closes nothing and lets `payment_in_progress` through. When you cannot wrap the transaction, catch `PaymentInProgress` (from `mojo.apps.billing.errors`) after the rollback and call `attempts.close_open(err.attempt)`. Then try again.
- `payment_in_progress` also comes through when the money is already on its way, when nobody can tell yet, or when the attempt is `held`. Then the call has to wait. `provider_unavailable` means that the provider did not answer.
- The customer may pay just before the page closes. Then the payment is recorded, and your call sees a paid invoice. `close_open` returns the attempt, so look at its `status`.
- `write_off` ignores an open attempt.

### Has it been paid?

`invoices.status(invoice)` returns `state`, `status`, `mode`, `currency`, `total_amount`, `balance_amount`, `credited_amount`, `pending_amount`, `is_paid`, `funds_cleared` and `hold_until`.

- `is_paid`: issued, no balance, nothing written off, and not wholly credited.
- `funds_cleared`: paid, and no payment on it is still inside its `hold_until`. **Ship goods on this one.** Check `mode` too, so a test invoice never ships anything.
- `pending_amount` is money on its way through a provider. It pays nothing yet, so `is_paid` stays false.
- It is one query. It takes no lock and never commits, so it is safe inside your own transaction. It reads the primary database.

### Locks

- Every call that changes something locks the `BillingAccount` row, and that is the only lock apart from the number sequence, which `issue` and `credit` take after it. A provider's keys lock the provider's own row. So two requests for one account wait for each other, and requests for different accounts do not.
- Work on one account per transaction, and keep it short. Issuing or crediting for several accounts in one outer transaction can deadlock on the number sequence. PostgreSQL then cancels one of them.
- No lock and no transaction is held while a provider is called.

## Events for projects

Billing writes a `BillingEvent` for every change. A project can run its own code after one:

```python
from django.apps import AppConfig


class ShopConfig(AppConfig):
    name = "shop"

    def ready(self):
        from mojo.apps import billing
        from shop import orders
        billing.on("invoice.paid", orders.start)
```

```python
# shop/orders.py
from mojo.apps.billing.services import invoices


def start(event):
    if invoices.status(event.invoice).funds_cleared:
        ...                                     # ship the goods, once
```

- The handler gets the `BillingEvent`: `kind`, `created`, `account`, `invoice`, `payment`, `user`, `reason` and `data`. See [the record](records.md#history-and-accounting).
- It runs in a job, after the change is committed. A change that is rolled back sends nothing.
- It runs **at least once**, and events can arrive in any order. So it must be safe to repeat, and should read the record as it is now.
- When one handler fails, the others still run. Then all of them run again, once an hour for 3 days. After that an incident is filed and it is not sent again.
- Register in `AppConfig.ready`, so web and job processes both know the handler. An event of a kind nobody listens to counts as sent, so a handler added later does not get old ones. When only the job process does not know the handler, the event waits and is tried again.
- An unknown `kind` raises `ValueError`.
- `events.off(kind, handler)`, from `mojo.apps.billing.services`, takes a handler off again. Use it in tests.

| Kind | When |
|---|---|
| `invoice.created`, `invoice.updated` | A draft was made, or its text fields were edited |
| `invoice.line_added`, `invoice.line_removed`, `invoice.discount_added`, `invoice.discount_removed`, `invoice.shipping_set` | A draft changed |
| `invoice.issued` | |
| `invoice.credit_used` | Account credit was put on it |
| `invoice.paid` | It now shows `paid`, whatever made it so. A zero-total invoice sends it at issue. |
| `invoice.reopened` | It owed nothing and owes again, for example after a returned payment |
| `invoice.written_off`, `invoice.voided` | |
| `credit_note.issued` | `data.credit_note` is its id |
| `payment.started` | An online payment was started. No money yet. |
| `payment.pending` | Its money is on its way |
| `payment.failed` | It did not go through, or was canceled on its way. `data.failure_code` says why. |
| `payment.cleared` | Money was received: recorded by staff or an integration, or confirmed by the provider |
| `payment.returned` | A payment was taken back, by staff or by the bank |
| `credit.granted`, `credit.taken_back` | Goodwill was given, or taken back |
| `method.saved`, `method.removed` | A saved method. `data.is_default` or `data.was_default` says whether it is or was the default. |
| `method.default_changed` | Someone chose another default, or a method that needed action became the first usable one |
| `account.created`, `account.updated` | |
| `discount.created`, `discount.ended`, `pending_item.created`, `pending_item.removed` | An account's own discount, or a waiting charge |
| `approval.requested`, `approval.approved`, `approval.rejected`, `approval.failed` | A [second person](access.md#second-approval). `data.approval` is the request's id. |
| `issuer.created`, `issuer.updated`, `shipping_option.created`, `shipping_option.updated` | No account |
| `provider.created`, `provider.updated`, `provider.keys_set` | No account. `data.provider` is its id. Never holds a key. |

- `invoice.paid` does not say that the money is safe. Before shipping, ask `invoices.status()`, as above. When a payment has a `hold_until`, nothing is sent when it ends (Later, #14833), so look again after `hold_until`.
- `invoice.paid` and `invoice.reopened` come beside the event of the call that caused them, and name no person.
- `payment.started`, `payment.pending`, `payment.failed`, and `payment.cleared` and `payment.returned` from a provider, carry `data.attempt`, the attempt's `uuid`. A payment page that is closed without money sends nothing.
- A `payment.cleared` that staff or an integration recorded, and every `payment.returned`, name no `invoice`, because one payment can pay several. Read `event.payment.allocations`.

Later: `invoice.overdue`, `invoice.final_notice` and `payment.action_required` (#14834), `payment.hold_ended`, `refund.succeeded`, `refund.failed`, `dispute.opened` and `dispute.closed` (#14833), and `subscription.started`, `subscription.changed`, `subscription.change_scheduled`, `subscription.renewal_notice`, `subscription.past_due` and `subscription.ended` (#14834).

## Settings

`BILLING_LIVE_ENABLED` and `BILLING_ALLOW_FAKE_PROVIDER` are described with [providers](providers.md#turn-it-on). Both are off by default. These come later:

| Setting | Default | Purpose |
|---|---|---|
| `BILLING_EMAIL_ENABLED` | `False` | Send customer email |
| `BILLING_GUEST_LINK_DAYS` | `30` | Life of a pay-by-link |
| `BILLING_AUTORUN_ENABLED` | `False` | Turn on the daily run |

All are read from the settings file only, not from database settings. Business choices live on `IssuerProfile`.

## Later calls

| Invoices | What it does |
|---|---|
| `rebill(invoice)` | Let the period of a voided invoice be billed again, at once or later (#14834) |
| `send(invoice, key)` | Email the invoice or receipt (#14836) |

| Money | What it does |
|---|---|
| `refund(payment, amount, reason, key, credit_note=None)` | Return unused money (#14833) |
| `set_autopay(account, enabled, method=None, max_amount=None, consent_version=None)` | Customers turn it on or off. Staff can only turn it off. (#14834) |
| `approve_autopay(invoice)` | The customer allows a charge that was held (#14834) |

| Plans, accounts and links | What it does |
|---|---|
| `subscribe(account, plan, quantity=1, starts_on=None, custom_unit_amount=None, beneficiary_group=None, reference="", detail=None, key=None)` | Start a plan (#14834) |
| `change(subscription, plan=None, quantity=None, custom_unit_amount=None, force=False, preview=False, expected_revision=None, key=None)` | Change a plan. `preview=True` returns the cost and date and saves nothing. (#14834) |
| `cancel_change(subscription, expected_revision)` | Drop a waiting change (#14834) |
| `cancel(subscription, at_period_end=True, reason="", expected_revision=None, key=None)` | End a plan (#14834) |
| `add_price(plan, currency, unit_amount, starts_on)` | A price is added, never edited (#14834) |
| `hold(account, reason)`, `release_hold(account)`, `close(account)` | Account state. Closing needs a zero balance and no active plans. (#14834) |
| `submit_exemption(account, region, reason, certificate_number, certificate_file, starts_on, expires_on)`, `review_exemption(exemption, approved, reason)` | Tax certificates (#14832) |
| `create_link(invoice, recipient)`, `revoke_links(invoice)` | Pay-by-link (#14836) |
| `disconnect_accounting(connection, expected_revision)` | Accounting (#14838) |
| `set_parent_access(account, parent, enabled)` | Allow one named parent group to see this account (no task yet) |

- Later calls follow the built ones: `key`, `expected_revision` and `request` mean the same, and each locks the account first.
- Plain records, such as plans and accounting connections, are saved with ordinary REST edits and have no call. Secrets can be set, never read.
- Refunds and forced plan changes will use `run_or_ask` too. See [access.md](access.md#second-approval).
- Lines later also take `period_start`, `period_end` and `reference` (#14834), and `accounting_code` (#14838).

### Issue with tax (#14832)

1. Outside any transaction, get the tax calculation for a fingerprint of the draft.
2. In one transaction, lock the account, confirm the draft's revision and fingerprint still match, freeze everything, take the number, and write the `invoice.issued` event.
3. Record the tax transaction with the provider using the invoice's `uuid` as the idempotency key. Confirm first that the invoice is not void. If the call fails, the invoice stays issued with `tax_status = "pending"` and the daily run retries.

If tax cannot be calculated, the invoice stays a draft and staff see why. It is never issued with a guessed or zero tax.

### Tax interface (#14832)

Tax is a separate interface from the [payment provider](providers.md), so a payment provider can be used with another tax service: `calculate`, `commit`, `reverse`, `validate_tax_id`. The same rules hold: no transaction during a call, and after a timeout ask by our own reference before doing anything else.

## Daily run

Later, #14834.

It runs in each issuer's time zone, catches up missed days, and is safe to run twice:

1. Apply changes and endings that are due.
2. Send annual renewal notices 30 days ahead.
3. Bill due periods, adding waiting charges and starting discounts.
4. Charge autopay invoices that are due. Retry a failed card after 3, 5 and 7 days. Retry a failed bank debit once, after 3 days, and only for insufficient funds. An expired card or refused consent is not retried.
5. Send reminders 3 days before, on the due date, then 7, 14 and 30 days after. One email per account per day covers all its invoices. Day 30 sends `invoice.final_notice`.
6. Check provider records, payout totals and money rules (#14833).

A separate hourly run ends upgrade offers that have expired. Payment attempts have their own [sweep](providers.md#the-sweep).

Autopay does not charge when the account is on hold, the invoice is disputed, the amount is over the customer's ceiling, the annual notice was not sent in time, or the amount is more than twice the last invoice for the same subscription. The customer must then approve that one charge, or staff collect it another way.

A lost dispute or an unauthorized bank return turns autopay off and ends the consent. That invoice is never charged automatically again. The customer has to turn autopay back on.
