# Billing calls and events

> Everything up to and including [Settings](#settings) is built, online payment in test mode only. From [Later calls](#later-calls) on it is a design contract. The number is the maestro task that adds it. See [README.md](README.md).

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
| `status(invoice)` | Whether it is paid, and whether goods may leave. See [below](#has-it-been-paid). |

| `drafts` | What it does |
|---|---|
| `add_line(invoice, reason, key=None, expected_revision=None, request=None, **line)` | Add a line to a draft. `line` is `description`, `quantity`, `unit_amount`, `kind`, `tax_category`, `accounting_code` and `detail`. The kind is `charge` unless you send another. |
| `remove_line(invoice, line, key=None, expected_revision=None, request=None)` | Take a line off a draft. `line` is its id. |
| `add_discount(invoice, reason, key=None, expected_revision=None, request=None, **discount)` | Discount this draft only. `discount` is `name`, `percent_bps` or `fixed_amount`, and `covers`. |
| `remove_discount(invoice, discount, key=None, expected_revision=None, request=None)` | Take a discount off a draft, also one that came from the account. `discount` is its `key` in `invoice.discounts`. |
| `set_shipping(invoice, option=None, weight=None, amount=None, ship_to=None, key=None, expected_revision=None, request=None)` | Choose how a draft ships. Without `ship_to` it keeps the draft's address, or else takes the account's. Without an `option` there is no shipping, and the address is cleared unless you send one. |

Each one prices the draft again and returns it.

| `discounts` | What it does |
|---|---|
| `add_discount(account, name, percent_bps=None, fixed_amount=None, covers=None, starts_on=None, ends_on=None, next_invoice_only=False, subscription=None, reason=None, key=None, request=None)` | Give an account a discount. New drafts take it. Needs a `reason`, and exactly one of `percent_bps` and `fixed_amount`. With `subscription`, its id, it is a percentage of that subscription only. Send everything after `account` by name. |
| `end_discount(discount, reason, ends_on=None, key=None, expected_revision=None, request=None)` | Stop it now, or after the day `ends_on`, which can only come sooner than the day it has. Drafts and invoices keep their copy. |

| `pending` | What it does |
|---|---|
| `add_pending(account, description, unit_amount, quantity=1, tax_category="", accounting_code="", detail=None, reason=None, key=None, request=None)` | Put a charge on the next invoice created with `include_pending`. Needs a `reason`. |
| `remove_pending(item, reason, key=None, expected_revision=None, request=None)` | Take it off before it is billed |

| `credits` | What it does |
|---|---|
| `credit(invoice, reason, lines=None, customer_note="", key=None, expected_revision=None, request=None)` | Credit an issued invoice and return the `CreditNote`. `lines` is a list of `{"line": id, "amount": n}`, each line once. Without `amount`, or without `lines`, it takes all that is left. See [Credit notes](records.md#credit-notes). |

| `payments` | What it does |
|---|---|
| `record_payment(account, amount, method_kind, received_on, key, invoices=(), reference="", hold_until=None, reason="", expected_revision=None, request=None)` | Record money received. `invoices` is a list of `{"invoice": id, "amount": n}`, paid in that order. Without `amount` an invoice takes what it still owes, or what the payment has left. The rest of the payment becomes credit. With `method_kind="goodwill"` it gives credit instead, and needs a `reason`. `expected_revision` is the account's. |
| `use_credit(invoice, amount=None, key=None, expected_revision=None, request=None)` | Pay an invoice from the account's credit. Without `amount` it uses as much as it can. |
| `return_payment(payment, reason, key=None, expected_revision=None, request=None)` | Take back a payment that bounced or was a mistake. Every invoice it paid opens again. Refused for a payment that came through a provider, because the provider reports that one. |

| `refunds` | What it does. See [Refunds](providers.md#refunds). |
|---|---|
| `create(payment, reason, key, amount=None, expected_revision=None, request=None)` | Send money of an online payment back to the customer, and return the `Refund`. Without `amount` it is all that is left of the payment. The money is off the payment at once, and a job asks the provider after the commit. |
| `send(refund)` | What that job does: ask the provider, unless it has this refund already, and read what became of it. Returns the refund as it is now. Safe to repeat. |

| `attempts` | What it does |
|---|---|
| `start_payment(invoice, return_url, method=None, amount=None, key=None, expected_revision=None, request=None)` | Start an online payment and return the `PaymentAttempt`. Its `_redirect_url` is the page to send the customer to, or `None` when nothing is left for them to do. `method` is the `uuid` of a saved method, which is charged at once. Without `amount` it pays the balance. An open page for the same invoice is closed first. |
| `sync(attempt)` | Read the payment at the provider and apply the answer. Returns the attempt as it is now. Safe to repeat. |
| `run(call)` | Run a money call, and close an open online payment that is in its way. See [below](#an-open-online-payment). |
| `close_open(attempt)` | Close one open attempt at the provider and return it, or raise `PaymentInProgress` |
| `allowed(invoice, amount)` | The ways to pay this much online: some of `card`, `bank_debit` and `bank_transfer`. See [the limits](providers.md#which-way-to-pay-and-how-much). |

| `funds` | What it does. See [Bank transfers](providers.md#bank-transfers). |
|---|---|
| `use_transfer(invoice, key=None, expected_revision=None, request=None)` | Pay an invoice with a bank transfer that arrived and that no payment took, at most its balance. Returns the `PaymentAttempt`, with `source` `staff`. Refused with `wrong_state` when no money arrived, or while a returned transfer of the account has no payment. |
| `sync(customer)` | Read a `ProviderCustomer`'s waiting transfers and unused money again. Safe to repeat. |

| `disputes` | What it does |
|---|---|
| `set_payment(dispute, payment, key=None, expected_revision=None, request=None)` | Say which payment a returned bank transfer had paid. `payment` is its id. It must be a bank payment of the same account and provider. See [A returned bank transfer](providers.md#when-a-bank-takes-money-back). |

| `plans` | What it does |
|---|---|
| `add_price(plan, currency, unit_amount, starts_on, request=None, expected_revision=None)` | A price for every period that starts on `starts_on` or later. It can be a future day. For a day that has a price it replaces that one. Returns the plan. |
| `price_on(plan, currency, day)` | The price of a period that starts on `day`, or `None` |
| `prices_on(plan, day)` | The same for each currency, as a dict |
| `options(account)` | The plans the account can start today, each with its price in the account's currency |

| `subscriptions` | What it does |
|---|---|
| `subscribe(account, plan, quantity=1, starts_on=None, custom_unit_amount=None, pay_first=False, reference="", detail=None, key=None, request=None, today=None)` | Start a plan. `plan` is a `Plan`, or its slug at the account's issuer. It starts today, or on `starts_on`. Without a `custom_unit_amount` the plan needs a price in the account's currency on that day. With `pay_first` it starts when the first invoice is paid. See [A sign-up](#a-sign-up). |
| `cancel(subscription, reason="", ends_on=None, today=None, key=None, expected_revision=None, request=None)` | End it on `ends_on`, the first day without service. Without one it ends when the paid period does, or now when that is over or nothing was billed. An earlier end that is already set stays. A day that has come ends it at once. The day can be moved until then. An unpaid sign-up ends at once, and its invoice is voided. When a part of that invoice was paid or credited, [credit](records.md#credit-notes) the rest first. Call it through [`attempts.run`](#an-open-online-payment). |
| `undo_cancel(subscription, reason="", key=None, expected_revision=None, request=None)` | Let it go on without an end. Only until it has ended. |

| `recurring` | What it does |
|---|---|
| `rebill(invoice, key=None, expected_revision=None, request=None)` | Bill the periods of a voided subscription invoice again, on a new draft that staff issue. See [Billing a period again](#billing-a-period-again). |
| `upcoming(account)` | `(date, estimated total)` of the next invoice from subscriptions, or `None`. It saves nothing. |
| `due_accounts(now=None)`, `run_account(account_id, today=None)` | [The billing run](#the-billing-run). Its job calls them. In your own tests, `today` sets the day. |

| `autopay` | What it does |
|---|---|
| `text(account)` | `(words, version)`: the words a customer agrees to, and their version |
| `find(account)` | The `AutopayConsent` in force, or `None` |
| `turn_on(account, version, max_amount=None, key=None, request=None, today=None)` | Record that the customer agreed. An old `version` is refused with `record_changed`, and an account without a usable default method with `wrong_state`. Also sets a new limit. Call it only for the customer, never for staff. |
| `turn_off(account, reason="", key=None, expected_revision=None, request=None)` | End it |
| `approve(invoice, key=None, expected_revision=None, request=None)` | Let one invoice be charged that waits for the customer's approval |
| `will_charge(invoice)` | The day it will be charged, or `None`. `charge_dates(invoices)` gives them for a list, by invoice id. |

| `sources` | What it does |
|---|---|
| `add_line_source(source)` | Add your own lines to the invoices that subscriptions make. Also `billing.add_line_source`. See [Your own lines](#your-own-lines). |
| `remove(source)` | Take it off again. Use it in tests. |

| `shipping` | What it does |
|---|---|
| `available(account)` | The active `ShippingOption` rows in the account's currency that serve its address |

| `money` | What it does |
|---|---|
| `text(amount, currency)` | A stored amount for people: `text(123450, "USD")` is `USD 1,234.50` |
| `plain(amount, currency)` | For a spreadsheet: `plain(-3500, "USD")` is `-35.00` |
| `decimals(currency)` | How many decimals the currency has: 2 for `USD`, 0 for `JPY` |

| `links` | What it does. See [Pay links and printed bills](#pay-links-and-printed-bills). |
|---|---|
| `create(invoice, key=None, expected_revision=None, request=None)` | A link that shows and pays this issued invoice without signing in. Returns the `GuestLink` and the full address. The address cannot be read again, so a repeat with the same key gives a new link. |
| `make(invoice, recipient="", can_pay=True, minutes=None)` | The same without an event or a lock, for your own code to pass on. `recipient` is the billing address it is sent to: the link stops when that address leaves the account. Without `minutes` it lasts 30 days, from the due date when that is later than today. |
| `revoke(invoice, key=None, expected_revision=None, request=None)` | Stop every link to this invoice, also the ones to print |

| `notices` | What it does. See [Customer emails](#customer-emails). |
|---|---|
| `send_invoice(invoice, key=None, expected_revision=None, request=None)` | Email an issued invoice again, to every address of the account. A job sends it, and the invoice does not change. Refused with `not_supported` while email is off, and with `invalid_field` when the account has no address. |

| `documents` | What it does |
|---|---|
| `render(invoice)` | An issued invoice as HTML: `invoice`, and `receipt`, which is empty until money was paid |

| `accounting.export` | What it does |
|---|---|
| `export(issuer, mode, starts_on, ends_on)` | Every bill, credit and payment of those days as a [spreadsheet for accounting](accounting.md#the-spreadsheet), as text. Both days are included, at most 366. |
| `totals(issuer, mode, starts_on, ends_on)` | What that file adds up to: `kind`, `currency`, `count` and `total_amount` for each |

`methods` has the calls for [saved methods](providers.md#saved-methods), and `keys` has [`set_keys`](providers.md#add-the-row-and-its-keys).

| `approvals` | What it does |
|---|---|
| `run_or_ask(request, kind, target, key, expected_revision=None, **values)` | Run a call, or save it for a second person and raise `ApprovalNeeded`. `kind` is one from the [table](access.md#second-approval), but not `limit_change`. `target` is the account, invoice or payment it is about, and `values` are the call's other arguments. |
| `approve(approval, request, expected_revision=None)` | Do what was asked for. Returns the `ApprovalRequest`, now `approved` or `failed`. |
| `reject(approval, request, reason, expected_revision=None)` | Refuse it |

- **These are trusted calls.** They check state and money rules, not who is asking. The REST layer checks access first. A project that calls them for a user must do the same. They never ask for a second person either. Only the REST endpoints and `run_or_ask` do.
- `key` is the request ID, a UUID. Repeating a call with the same key and the same input returns the same record and does nothing more. For `start_payment` a repeat also reads an open payment again, and a closed one stays closed: use a new key for a new try. The same key with other input is refused. Only `record_payment` and `run_or_ask` insist on one. `add_price` takes none: send `expected_revision`, and a repeat is refused. Use one wherever a job can run twice.
- `expected_revision` refuses the call when the record has moved on. Leave it out when nobody was looking at a page.
- `request` records who did it. Without one the event says `system`. `approve` and `reject` always need it, because it says who decided.
- A call returns the record as stored after it. The object you passed in is not updated.
- A refusal is a `BillingError` with an `error_code`. Nothing has been saved, so the same key can be used again after a fix. The two exceptions come from `start_payment`: after `payment_refused` the attempt is `failed` and needs a new key, and after `provider_unavailable` send the same key again. The codes are in the [REST API](../../web_developer/billing/README.md#basics).
- Change other fields, such as an account's address, with an ordinary REST edit or `atomic_save()` after `set_expected_revision(row.revision)`. Do not `save()` a loaded row. That writes every column back, including balances that may have moved.
- Issuers and shipping options are plain records too. Raising or removing an issuer's `second_approval_amount` waits only over REST. Your own `atomic_save()` changes it at once.

### What goes on a draft

`create_invoice` and `preview` take the same input and give the same price.

- `lines`: each has `description`, `quantity`, `unit_amount`, and optionally `kind` (`item`, `subscription` or `charge`), `tax_category`, `accounting_code` and `detail`. `kind` is `item` unless you send another. A negative `unit_amount` is refused. Use a discount.
- `discounts`: for this invoice only. Each has `name`, `percent_bps` or `fixed_amount`, `reason`, and optionally `covers`. The account's own discounts in force today are always added.
- `shipping`: `{"option": slug}`. An option priced by weight also needs `weight`, and a quoted one needs `amount`.
- `ship_to`: an address. With `shipping` and no `ship_to`, the draft takes the account's `shipping_address`, or else its `billing_address`.
- `include_pending`: also take every waiting charge, and the account's `next_invoice_only` discounts. `lines` may then be empty, as long as a charge is waiting.

### Examples

They share these imports, and an `account` in US dollars.

```python
import uuid

from mojo.apps.billing.models import Plan, ShippingOption
from mojo.apps.billing.services import (
    accounts, approvals, attempts, credits, discounts, drafts, invoices, payments, pending, plans,
    recurring, subscriptions)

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

**A plan**, billed on the 1st, with a higher price from March on:

```python
kiosk = Plan(issuer=account.issuer, slug="kiosk", name="Kiosk plan", interval="month", calendar_month=True)
kiosk.atomic_save()
plans.add_price(kiosk, "USD", 9900, "2027-01-01")
plans.add_price(kiosk, "USD", 10900, "2027-03-01")
```

**A subscription**, with half off until the end of January. The [billing run](#the-billing-run) does the rest:

```python
row = subscriptions.subscribe(account, "kiosk", reference="K-1042", starts_on="2027-01-10")
discounts.add_discount(
    account, name="Welcome", percent_bps=5000, ends_on="2027-01-31", subscription=row.pk, reason="Launch offer")
recurring.upcoming(account)                     # (the next 1st, the estimated total)
```

**Ending it.** Without a date it ends when the paid period does:

```python
attempts.run(lambda: subscriptions.cancel(row, "Kiosk returned", ends_on="2027-05-15"))
row = subscriptions.undo_cancel(row, "They keep it")
```

### A sign-up

The project makes its own sign-up page. Its endpoint starts the plan and sends the customer to pay:

```python
@md.POST('shop/sign_up')
@md.requires_auth()
@billing_errors                                 # from mojo.apps.billing.errors
def on_sign_up(request):
    account = accounts.get_account(user=request.user, create=True, name=request.user.display_name)
    row = subscriptions.subscribe(
        account, "kiosk", pay_first=True, key=request.DATA.get("idempotency_key"), request=request)
    return {"status": True, "data": {"pay_invoice": row.signup_invoice()}}
```

- With `pay_first` it starts today. The first period is billed at once, due today, and the state stays `pending`.
- `pay_invoice` is the invoice's `uuid`. The page sends it to [`my/pay`](../../web_developer/billing/README.md#pay-an-invoice-online). It is `None` when nothing is owed, and then service has started.
- **Turn service on when `subscription.started` arrives.** It is sent when the invoice is paid, however that happened. When it was paid by bank, that is when the money has arrived. The days before are not given back. When the first period is over by then, the next one starts on that day.
- A sign-up that is not paid within 3 days is closed: its invoice is voided and it ends, with `subscription.ended`. It stays open while a payment page is open, a [bank transfer](providers.md#bank-transfers) is expected or money is on its way, or when a part was paid or credited. Then a person decides: take the rest of the money, or credit the invoice in full and `cancel` the sign-up.
- A sign-up's invoice takes the account's discounts, but no waiting charges and no lines of your own.

### Your own lines

A line source adds the project's own lines, such as usage, to each invoice the billing run makes:

```python
from mojo.apps import billing


def usage_lines(account, day, periods):
    found = []
    for period in periods:
        # Your code. Plans are billed ahead, so count the month before the period.
        checks = count_checks(period.subscription.reference, before=period.start)
        if checks:
            found.append({"description": f"Checks: {period.subscription.reference}",
                          "quantity": checks, "unit_amount": 5})
    return found


billing.add_line_source(usage_lines)            # in your AppConfig.ready
```

- It is called once per invoice, with every period on it. `day` is the billing date. Each period has a `subscription`, a `start`, and an `end`, the first day after it.
- It returns lines as [`create_invoice`](#what-goes-on-a-draft) takes them, or `None`.
- It runs under the account lock, so it must be quick and only read the project's own tables.
- It is asked again for `upcoming` and `rebill`, and must give the same lines for the same periods. So never mark usage as billed in it.
- When it raises, that invoice is not made. The next run tries again an hour later, and an incident is filed.
- Register it where the jobs run, or the invoices go out without its lines.

### The last usage

Plans are billed ahead, so usage of the last period is not on any invoice when a subscription ends. The project bills it:

```python
from mojo.apps.billing.models import Subscription


def last_usage(event):                          # billing.on("subscription.ended", last_usage)
    row = Subscription.objects.get(pk=event.data["subscription"])
    lines = usage_since_last_invoice(row)       # your code
    if lines:
        bill = invoices.create_invoice(
            row.account, lines, include_pending=True, reference=row.reference, key=event.uuid)
        if bill.state == "draft":               # the handler may run twice
            invoices.issue(bill)
```

It also takes the charges that still wait. Autopay does not charge it, because only invoices of the billing run are charged. The customer gets it as an ordinary bill.

### An open online payment

An open attempt could still take the customer's money. So `void`, `credit`, `use_credit`, ending a sign-up, and `record_payment` for that invoice are refused with `payment_in_progress` while there is one. They are plain database calls and never talk to the provider themselves.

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
- A [bank transfer](providers.md#bank-transfers) that is expected is open too, for weeks, and `run` closes it like a page. When its money comes later, or a part had arrived, `funds.use_transfer` can still use it.
- The customer may pay just before the page closes. Then the payment is recorded, and your call sees a paid invoice. `close_open` returns the attempt, so look at its `status`.
- `write_off` ignores an open attempt.

### Has it been paid?

`invoices.status(invoice)` returns `state`, `status`, `mode`, `currency`, `total_amount`, `balance_amount`, `credited_amount`, `pending_amount`, `is_paid`, `funds_cleared`, `hold_until`, `has_shortfall` and `is_disputed`.

- `is_paid`: issued, no balance, nothing written off, and not wholly credited.
- `funds_cleared`: goods may leave, because every payment that pays the invoice now is settled. **Ship goods on this one.** Check `mode` too, so a test invoice never ships anything.
- **When to ask.** On `invoice.paid`, and once an hour for every order that still waits. The hourly question also finds the end of a `hold_until`, which sends no event, and invoices that no event names. [The example](#events-for-projects) has both.
- **Ask again right before the goods leave,** in the same step that hands them over, and never store the answer. Money can go back at any time.
- It is about what is left of the invoice after its credit notes. When `credited_amount` is not 0, look at what was credited of each line first, and do not send that.

When `funds_cleared` is false, one of these says why:

| Reason | What it means | What ends it |
|---|---|---|
| `is_paid` is false | Something is still owed, or everything was credited | A payment. After a full credit, nothing. |
| `hold_until` has a time | A payment on it can still be taken back. The latest one counts. | That time |
| `has_shortfall` | Money that paid it was sent back, and no credit note says for what yet. It does not mean that the customer paid too little. When that payment pays other invoices too, all of them wait, because nobody knows which goods it was for. | A credit note for what was sent back. When the customer still wants those goods, credit the whole invoice, make a new one and [use the credit](#built) on it. |
| `is_disputed` | The customer's bank asks for the money of a payment on it back. Or it took a bank transfer back, and staff have not said yet which payment that was. | The end of the dispute, or `set_payment` |

- Only payments that still pay the invoice count. An invoice that lost its money in a dispute and was paid again with other money is clear, while the dispute goes on. An invoice paid with credit from a disputed payment waits. So this `is_disputed` is not the field of the same name on the invoice, which [autopay](#autopay) looks at.
- None of them changes `is_paid`, the balance or autopay, so nobody is charged again.
- `pending_amount` is money on its way through a provider. It pays nothing yet, so `is_paid` stays false.
- It is one query. It takes no lock and never commits, so it is safe inside your own transaction. It reads the primary database.

### Locks

- Every call that changes something locks the `BillingAccount` row, and that is the only lock apart from the number sequence, which `issue` and `credit` take after it. A provider's keys lock the provider's own row, and `add_price` the plan's. So two requests for one account wait for each other, and requests for different accounts do not.
- Work on one account per transaction, and keep it short. Issuing or crediting for several accounts in one outer transaction can deadlock on the number sequence. PostgreSQL then cancels one of them.
- No lock and no transaction is held while a provider is called.

## The billing run

Once an hour, at minute 5, every account with something to do gets a job of its own. So the job engine and its schedule must be running. Something that comes due just after that waits up to an hour.

A day is a day in the issuer's time zone. An account's run does this, in order:

1. **Start and end.** A subscription whose first day has come becomes `active`. One whose `ends_on` has come becomes `ended`.
2. **Bill.** Each billing date that has come gets one draft, oldest first, with a line for every period not billed yet. The draft also takes the waiting charges, the discounts in force on the billing date, and the project's [own lines](#your-own-lines). After an outage each missed date gets its own invoice.
3. **Issue** the drafts that are `auto_issue_days` old. The days count from when the draft was made. When the field is empty, staff issue them.
4. **Charge** what is due, where the customer agreed to [autopay](#autopay).
5. **Close sign-ups** that were not paid within 3 days.

- **No period is billed twice.** The run reads what is due again under the account lock, and the database refuses a second line for one period. Running it again changes nothing.
- A draft that anybody touched is left to staff, also when they only asked for an approval. So is one from `rebill`.
- A line that staff take off a draft is not billed again.
- The run never asks for a [second approval](access.md#second-approval), because the plan and the price were already someone's decision.
- Each invoice is its own transaction. When one fails, the others go on, an incident `billing:run_failed` is filed, at most once a day per account, and the next run tries again.
- A closed issuer (`is_active` off) has no run.

### Billing a period again

When an invoice from the run is voided, its periods stay unbilled. If that was a mistake in the invoice, staff call `rebill`, or use the action of the same name. It makes a new draft for the same billing date and periods.

- Each period gets the price in force on its first day, so a price that was corrected counts.
- Waiting charges and one-time discounts that the void set free come along. Lines typed in by hand do not.
- When the subscription now ends sooner, the period is cut at that day.
- It is refused with `wrong_state` when one of the periods has been billed on another invoice that is not void, or when nothing is left to bill.
- Staff must issue the draft. The run never does. When that draft is voided too, rebill the later one, because it knows about a cut.

### Autopay

Autopay charges the account's default [saved method](providers.md#saved-methods) for each invoice from the billing run, on its due date. Only the customer can turn it on, by agreeing to the words of `autopay.text(account)`. Those words, the person, the time, the address and the limit are [kept](records.md#who-is-billing-and-who-pays). Staff can stop it, with the account action `stop_autopay`. They cannot turn it on or approve a charge.

It charges only what the customer agreed to:

- Invoices due on or after the day they turned it on, and only those with a `recurring_on`. A sign-up's first invoice is never charged. The customer pays that one.
- Nothing when the person who pays is inactive, or the group that pays is not active. The project must still end the subscription, or bills keep coming.

**A charge that is too large waits.** The invoice becomes `held`, with the event `autopay.held`, until the customer approves it. The reason is `limit` when what it owes is over `max_amount`, and `unusual` when it is more than twice what is usual:

- What is usual is the largest full price among the last invoice of each subscription on this one. When all of them are new, it is the last invoice of each other subscription of the account. Without any, only the limit counts. An invoice that still waits for approval does not count, so the same mistake waits again the next time.
- Full price means without part months and discounts. So the first full month after a short or a free one is not unusual.
- The first bill of an added subscription does not count, as long as it costs no more than the largest one the account already pays for. So a second kiosk is not unusual. A plan ten times as expensive is.

A held invoice stays held when credit brings it under the limit. When the customer agrees again with a new limit, open invoices are looked at again. Without an approval it is never charged, and becomes overdue like any other.

**On the due date** the account's credit is used first, and the method is charged for the rest. What happens then:

| The provider says | What billing does |
|---|---|
| Paid, or money on its way | Nothing more |
| `declined` or `insufficient_funds`, by card | Tries again 3 days later, then 2, then 2: at most 4 tries |
| `insufficient_funds`, by bank | Tries once more, 3 days later |
| Any other failure, such as an expired card | Gives up |
| The bank wants the customer to confirm | Closes the try and gives up. It sends `payment.action_required`. |
| No answer | Tries nothing else for 24 hours, or until the [sweep](providers.md#the-sweep) finds out. When nothing was charged by then, it charges again. |

- **Giving up** sets the invoice to `failed` and sends `autopay.failed`. After `payment.action_required` it sends no second event. Giving up comes with the first run after the last try. It also gives up when there is no usable default method, or the business does not take [this much](providers.md#which-way-to-pay-and-how-much) with it (`no_method`), and when a payment on the invoice was taken back (`returned`).
- After that the invoice is not charged again, also not when the customer turns autopay off and on. They can pay it themselves. The next invoice is charged as usual.
- **Billing never stops service.** Listen for `autopay.failed` and `payment.action_required`, and decide.
- A customer who turns it off stops every charge that has not been started.
- An invoice is not charged while a [bank transfer](providers.md#bank-transfers) is expected for it, or while a payment on it is disputed.
- A lost dispute or a returned bank debit [turns autopay off](providers.md#when-a-bank-takes-money-back).

## Pay links and printed bills

A link opens a page of this server, `BASE_URL` plus `/api/billing/pay`. It shows one issued invoice, takes the payment through the [provider](providers.md), and prints the invoice and the receipt. Nobody signs in. Who can see what is in [access.md](access.md#pay-by-link).

```python
from mojo.apps.billing.services import links

link, url = links.create(invoice, key=str(uuid.uuid4()))        # put `url` in your own message
```

- It needs `BASE_URL`, and the billing path in `MOJO_SENSITIVE_BODY_PATHS`. Without them the answer is `not_supported`.
- The page is billing's own, so the issuer needs no `return_origins` for it. The Pay button shows when the account's provider can open a page.
- To let a signed-in customer print, use [`my/print`](../../web_developer/billing/README.md#print-an-invoice-or-receipt). There is no PDF file: the page prints on A4 and Letter, and every browser can save that as a PDF.

**The look.** Each business sets its own on its issuer: `legal_name`, `address`, `email`, `logo_url`, `brand_color`, `payment_instructions` and `footer`. Put what the law wants on a bill, such as a company number, in the `footer`. An invoice keeps all of it as it was on the day it was issued. The logo is only an address, so keep old logo files online.

**Your own template.** A project can replace `billing/invoice_v1.html` with a file of the same name in its own templates folder. Do so before the first invoice, or the old ones change with it. It gets the values of `documents.values(invoice)`, and `is_receipt`, which says which of the two pages it is. The pay page needs an outer element with the class `bill` and an `aria-label`, which becomes the page title and the name of a saved PDF. The colours `--brand` and `--on-brand` in its `style` are also those of the Pay button. `{% load billing_text %}` gives the filter `{{ amount|money:currency }}`. Billing prints text with Django's normal escaping, so never mark a value as safe.

**Versions.** An invoice keeps the number of its template in `template_version`. A released template is never edited. A change is a new file, `invoice_v2.html`, and `documents.VERSION = 2`.

**On test money** the page, the paper and the emails say TEST.

## Customer emails

With `BILLING_EMAIL_ENABLED` on, billing emails the customer after some of its own [events](#events-for-projects). An email goes to each of `accounts.recipients(account)`, with a [pay link](#pay-links-and-printed-bills) made for that address. Setup is in [Turn on email](README.md#turn-on-email).

| Event | Email | Not sent when by then |
|---|---|---|
| `invoice.issued`, `invoice.send_requested` | The invoice | It is void |
| `payment.cleared` | A receipt: one for the payment, with a link to each invoice it paid | The payment was returned |
| `payment.failed`, `payment.action_required` | The payment failed, why, and a link to pay | The invoice is void or owes nothing, or another payment for it is on its way |
| `payment.returned`, when a bank debit or transfer came back | The same, about the invoice it was for, or one that its money paid later as credit | The same |
| `autopay.failed`, only for `no_method` | The same | The same |
| `refund.succeeded` | A refund, also one that was made at the provider: how much, and a link to the invoice, unless that is void | The refund failed after all |

- Nothing else sends an email. Not a return that staff record, which is often a correction, and not goodwill. Not a card dispute, because the customer asked for it, and not a `use_transfer` that failed, because staff tried it. Not `autopay.held`, because the invoice email says it. And not an `autopay.failed` for another reason: it comes after a failed payment or a return.
- **The invoice email says what happens next**: there is nothing to pay, a payment is on its way or autopay is charging it now, the default method will be charged on a day, the charge waits for approval, or how to pay. It is worked out when the email is sent. When the customer cannot pay online, it shows the invoice's `payment_instructions`.
- A charge that waits can only be approved after signing in. The email says so, and offers the link to pay instead.
- To email an invoice again, call `notices.send_invoice` or use the `send` action. The other emails are not sent again.

**The sender.** Billing sends from the `Mailbox` with the issuer's `email`. Without one it takes the default mailbox of that address's domain, and then the system's. The mailbox must allow outbound mail, on a verified domain. Answers go to the issuer's `email`.

**When it cannot send**, because of the mailbox, `BASE_URL` or `MOJO_SENSITIVE_BODY_PATHS`, it files `billing:email_not_ready` and tries again once an hour for 3 days. Your own handlers of that event run again with it, as after any [handler that fails](#events-for-projects).

**Each email goes out once.** A [`Notice`](records.md#history-and-accounting) is saved for each event and address before the email is sent, and gets its `sent_at` when the mail service has taken it. When the service refuses, or gives no clear answer, nobody knows whether the email went out. So it is not sent again by itself. Billing files `billing:email_unknown`, and the other addresses still get theirs. A person looks at it, and can send the invoice again. So an email can be missing. Very rarely the mail service delivers one twice.

**Your own wording.** Put a file of the same name in your own templates folder: `billing/email/invoice`, `receipt`, `payment_failed` and `refund`, each as `.html` and `.txt`, with `billing/email/base.html` around the pages. Start a `.txt` with `{% autoescape off %}`, or a name like "A & B" comes out wrong. The subject is fixed.

| Value | What it is |
|---|---|
| `business` | `name`, `email`, `logo_url`, `brand_color` and `text_color`, as they are now |
| `customer`, `currency`, `is_test` | The account's name and currency, and whether it is test money |
| `bills` | One for each invoice: `number` and `url`. On a receipt also `amount`, what the payment put on it. |
| On an invoice | `how`, which is `nothing`, `on_its_way`, `autopay`, `approval`, `online` or `instructions`, and `charge_on`, `due_on`, `total_amount`, `balance_amount`, `payment_instructions` |
| On a receipt | `amount`, `received_on`, and `credit_amount`, what is left of it as credit |
| On a failed payment | `reason`, `amount`, and `balance_amount`, what the invoice still owes |
| On a refund | `amount`, and `number`, the invoice's. `bills` is empty when that is void. |

To send emails of your own instead, leave the setting off, listen for the events and call `links.make`.

## Events for projects

Billing writes a `BillingEvent` for every change. A project can run its own code after one:

```python
from django.apps import AppConfig


class ShopConfig(AppConfig):
    name = "shop"

    def ready(self):
        from mojo.apps import billing
        from shop import orders
        billing.on("invoice.paid", orders.paid)
```

```python
# shop/orders.py. `Order` is your own, with the invoice it waits for.
from mojo.apps.billing.services import invoices


def paid(event):
    for order in Order.objects.filter(invoice=event.invoice, state="waiting"):
        start(order)


def start(order):
    if invoices.status(order.invoice).funds_cleared:
        ...                                     # tell the warehouse, once. It asks again at the door
```

**An order that waits** is asked about once an hour, because nothing is sent when a `hold_until` ends:

```python
# shop/cronjobs.py
from mojo.decorators.cron import schedule


@schedule(minutes="20")
def start_waiting_orders():
    for order in Order.objects.filter(state="waiting").select_related("invoice"):
        orders.start(order)
```

Do not plan a job with `run_at` for the end of a hold. A job expires 15 minutes after it is published, so it would never run.

**An order that is being packed.** To stop it, listen to `refund.started`, `dispute.opened` and `payment.returned`. An event names one invoice at most, so ask `status` again for every open order of `event.account`.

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
| `invoice.send_requested` | Staff asked to email it again |
| `invoice.credit_used` | Account credit was put on it |
| `invoice.paid` | It now shows `paid`, whatever made it so. A zero-total invoice sends it at issue. |
| `invoice.reopened` | It owed nothing and owes again, for example after a returned payment |
| `invoice.written_off`, `invoice.voided` | |
| `credit_note.issued` | `data.credit_note` is its id |
| `link.created`, `link.revoked` | Staff made a pay link, `data.link` is its id, or stopped every link to the invoice |
| `payment.started` | An online payment was started. No money yet. |
| `payment.pending` | Its money is on its way |
| `payment.failed` | It did not go through, or was canceled on its way. `data.failure_code` says why. |
| `payment.cleared` | Money was received: recorded by staff or an integration, or confirmed by the provider |
| `payment.returned` | A payment, or a part of one, was taken back, by staff or by the bank. From a bank `data.amount` is how much, `data.dispute` the `uuid` of the [dispute](records.md#money-that-goes-back), and `data.dispute_kind` `dispute` or `return`. |
| `payment.return_reversed` | The bank gave some of that back. The same `data`. |
| `dispute.opened`, `dispute.closed` | The customer's bank opened a dispute about a card payment, or it is over. `data.status` is `open`, `won` or `lost`, and `data.due_at` the last moment to answer. |
| `refund.started` | Money is being sent back, and is off the payment. `data.source` is `provider` when it was made there. Also `data.refund`, its `uuid`, and `data.amount`. |
| `refund.succeeded`, `refund.failed` | It was sent, or it failed and the money is back on the payment. A failure can come days after a success. |
| `credit.granted`, `credit.taken_back` | Goodwill was given, or taken back |
| `method.saved`, `method.removed` | A saved method. `data.is_default` or `data.was_default` says whether it is or was the default. |
| `method.default_changed` | Someone chose another default, or a method that needed action became the first usable one |
| `account.created`, `account.updated` | |
| `discount.created`, `discount.ended`, `pending_item.created`, `pending_item.removed` | An account's own discount, or a waiting charge |
| `approval.requested`, `approval.approved`, `approval.rejected`, `approval.failed` | A [second person](access.md#second-approval). `data.approval` is the request's id. |
| `issuer.created`, `issuer.updated`, `shipping_option.created`, `shipping_option.updated` | No account |
| `provider.created`, `provider.updated`, `provider.keys_set` | No account. `data.provider` is its id. Never holds a key. |
| `plan.created`, `plan.updated`, `plan.price_added` | No account. `data.plan` is its id. |
| `accounting.created`, `accounting.updated` | No account. `data.accounting` is the id of the [connection](accounting.md#a-connection). Sending a document sends no event. |
| `subscription.created`, `subscription.updated` | `data.subscription` is its id |
| `subscription.started` | **Service may start.** Its first day has come, or its first invoice is paid. |
| `subscription.end_set`, `subscription.end_cleared` | An end was set or moved, or taken back. `data.ends_on` is the first day without service. |
| `subscription.ended` | **Service ends.** The day has come. Also sent for a sign-up that was never paid. |
| `autopay.turned_on`, `autopay.turned_off` | `data.consent` is the id of the consent, and `data.max_amount` its limit |
| `autopay.held`, `autopay.approved` | An invoice waits for the customer's approval, or has it. `data.amount`, and `data.why`: `limit` or `unusual`. |
| `autopay.failed` | No more tries for this invoice. `data.failure_code` is the last one, or `returned` or `no_method`. Also `data.amount` and `data.tries`. |
| `payment.action_required` | The bank wants the customer to confirm an autopay charge, and nothing was taken. Ask them to pay the invoice. `data.attempt` and `data.amount`. |
| `payout.paid` | No account. The provider sent money to the business's bank, and the [daily check](providers.md#the-daily-check) knows what is in it. `data.payout` is its id. Also `data.amount`, below zero when it took money, `data.currency` and `data.mode`. |

- `invoice.paid` does not say that the money is safe. Before shipping, ask `invoices.status()`, as above.
- `invoice.paid` and `invoice.reopened` come beside the event of the call that caused them, and name no person.
- `invoice.created` has `data.recurring_on`, the billing date, when subscriptions made the invoice, and `data.rebill_of` when it bills a voided one again.
- Every `subscription.` event but the first two has `data.ends_on`, or `null` there.
- `payment.started`, `payment.pending`, `payment.failed`, and `payment.cleared` and `payment.returned` from a provider, carry `data.attempt`, the attempt's `uuid`. A payment page that is closed without money sends nothing.
- A `payment.cleared` that staff or an integration recorded, and a `payment.returned` by staff, name no `invoice`. The other events about an online payment, its refunds and its disputes name the invoice it was started for. A payment can pay others too, from what is left of it, so read `event.payment.allocations`.

Later: `subscription.changed` and `subscription.change_scheduled` (#14835), and `invoice.overdue`, `invoice.final_notice`, `subscription.past_due` and `subscription.renewal_notice` (#14837).

## Settings

`BILLING_LIVE_ENABLED` and `BILLING_ALLOW_FAKE_PROVIDER` are described with [providers](providers.md#turn-it-on). Both are off by default. [Pay links](#pay-links-and-printed-bills) need `BASE_URL`, a setting of the whole project.

| Setting | Default | Purpose |
|---|---|---|
| `BILLING_EMAIL_ENABLED` | `False` | Send [customer emails](#customer-emails). While it is off, the `send` action is refused too. |

The `BILLING_` settings are read from the settings file only, not from database settings. Business choices live on `IssuerProfile`. The [billing run](#the-billing-run) has no switch: it finds nothing to do until there is a subscription.

## Later calls

| Plans and accounts | What it does |
|---|---|
| `change(subscription, plan=None, quantity=None, custom_unit_amount=None, force=False, preview=False, expected_revision=None, key=None)` | Change a plan. `preview=True` returns the cost and date and saves nothing. (#14835) |
| `cancel_change(subscription, expected_revision)` | Drop a waiting change (#14835) |
| `hold(account, reason)`, `release_hold(account)` | Put an account on hold (#14837) |
| `submit_exemption(account, region, reason, certificate_number, certificate_file, starts_on, expires_on)`, `review_exemption(exemption, approved, reason)` | Tax certificates (#14832) |

- Later calls follow the built ones: `key`, `expected_revision` and `request` mean the same, and each locks the account first.
- Plain records, such as accounting connections, are saved with ordinary REST edits and have no call. Secrets can be set, never read.
- Forced plan changes will use `run_or_ask` too. See [access.md](access.md#second-approval).

### Issue with tax (#14832)

1. Outside any transaction, get the tax calculation for a fingerprint of the draft.
2. In one transaction, lock the account, confirm the draft's revision and fingerprint still match, freeze everything, take the number, and write the `invoice.issued` event.
3. Record the tax transaction with the provider using the invoice's `uuid` as the idempotency key. Confirm first that the invoice is not void. If the call fails, the invoice stays issued with `tax_status = "pending"` and a job tries again.

If tax cannot be calculated, the invoice stays a draft and staff see why. It is never issued with a guessed or zero tax.

### Tax interface (#14832)

Tax is a separate interface from the [payment provider](providers.md), so a payment provider can be used with another tax service: `calculate`, `commit`, `reverse`, `validate_tax_id`. The same rules hold: no transaction during a call, and after a timeout ask by our own reference before doing anything else.

### Later in the billing run

- Reminders before and after the due date, with `invoice.overdue` and `invoice.final_notice`, and a notice before a yearly renewal (#14837). An account on hold is not charged.
- Changes of plan that wait for the next period (#14835).
