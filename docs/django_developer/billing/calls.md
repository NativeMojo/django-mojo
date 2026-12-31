# Billing calls and events

> All of this is built, online payment in test mode only. See [README.md](README.md).

## Built

Import the module you need from `mojo.apps.billing.services`.

| `accounts` | What it does |
|---|---|
| `get_account(group=None, user=None, issuer=None, currency=None, mode="live", create=False, **fields)` | The payer's account, or `None`. Send a group or a user, not both. `issuer` is an `IssuerProfile` or its `slug`, and may be left out when only one is active. `currency` defaults to the issuer's. With `create=True` a missing account is created from `fields`, which must include `name`. An existing one comes back unchanged. |
| `recipients(account)` | Every address billing email goes to, main one first, without repeats |
| `hold(account, reason, until=None, key=None, expected_revision=None, request=None)` | Stop reminders and automatic charges. See [An account on hold](#an-account-on-hold). `until` is the last day of it. Calling it again replaces both. |
| `release_hold(account, reason="", key=None, expected_revision=None, request=None)` | End that. Refused with `wrong_state` when there is none. |

| `invoices` | What it does |
|---|---|
| `create_invoice(account, lines=None, discounts=None, shipping=None, ship_to=None, include_pending=False, reference="", po_number=None, due_on=None, supplied_on=None, customer_note="", internal_notes="", payment_instructions="", back_url="", back_label="", key=None, request=None)` | A priced draft. See [What goes on a draft](#what-goes-on-a-draft). Without `po_number` it takes the account's. Its [tax](#tax) is added when it is issued, or before that by `taxes.prepare`. |
| `preview(account, lines=None, discounts=None, shipping=None, ship_to=None, include_pending=False)` | The price of that draft as a plain dict: `currency`, `subtotal_amount`, `discount_amount`, `shipping_amount`, `tax_amount`, `taxes`, `tax_status`, `tax_problem`, `tax_warning`, `total_amount`, `discounts`, `shipping`, `ship_to` and `lines`. Takes no lock and saves nothing. Without an answer from the tax service, `tax_amount` is `None`, `tax_problem` says why, and the total is before tax. |
| `issue(invoice, due_on=None, key=None, expected_revision=None, request=None, waive=False, reason=None)` | Freeze both parties, date it and number it. The amounts stay as they were on the draft, and its [tax](#issue-with-tax) is worked out first when that was not done for today. A draft without lines is refused. `reason` and `waive` are for [an updated bill](#an-updated-bill) only. |
| `import_issued(account, number, issued_on, due_on, lines, total_amount, shipping=None, ship_to=None, reference="", po_number="", customer_note="", internal_notes="", back_url="", back_label="", key=None, request=None)` | Bring in an invoice that another system sent already, with its own number and days. See [An invoice that was sent elsewhere](#an-invoice-that-was-sent-elsewhere). |
| `void(invoice, reason, key=None, expected_revision=None, request=None)` | Cancel a draft or an issued invoice. Refused while payment money is on it, also money that an [updated bill](#an-updated-bill) took over, while an [online payment](#an-open-online-payment) is open, or when it has a credit note. Credit used on it goes back. Charges and discounts that were waiting for the next invoice wait again. Refused for an [imported](#an-invoice-that-was-sent-elsewhere) one. |
| `undo_import(invoice, reason, key=None, expected_revision=None, request=None)` | Take back an import that was a mistake. See [An invoice that was sent elsewhere](#an-invoice-that-was-sent-elsewhere). |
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
| `credit(invoice, reason, lines=None, customer_note="", key=None, expected_revision=None, request=None)` | Credit an issued invoice and return the `CreditNote`. `lines` is a list of `{"line": id, "amount": n}`, each line once. Without `amount`, or without `lines`, it takes all that is left. An `amount` is before tax, and the tax of it is given back on top. See [Credit notes](records.md#credit-notes). |

| `credit_refunds` | What it does. See [Credit and refund in one step](#credit-and-refund-in-one-step). |
|---|---|
| `preview(invoice, lines=None)` | What `start` would do now, without doing it: `lines` with their amounts, `tax_amount`, `credit_amount`, `refund_amount`, `kept_amount` (what stays credit) and `refunds`, one for each payment that gets money back |
| `start(invoice, reason, lines=None, customer_note="", wait=False, key=None, expected_revision=None, request=None)` | Credit as `credit` does, send the money of it back, and return the `CreditRefund`. With `wait` nothing moves yet. |
| `go_ahead(credit_refund, expected_revision=None, request=None)` | Do one that waits. A repeat does nothing. |
| `retry(credit_refund, expected_revision=None, request=None)` | Send again what failed. It credits nothing. |
| `cancel(credit_refund, reason, expected_revision=None, request=None)` | Drop one that waits, or close one whose refund failed. It moves no money. |

| `replacements` | What it does. See [An updated bill](#an-updated-bill). |
|---|---|
| `start(invoice, ship_to=None, shipping=None, key=None, expected_revision=None, request=None)` | A draft that takes the place of an issued invoice when it is issued. `ship_to` and `shipping` are as for `create_invoice`. |
| `outcome(draft)` | What issuing that draft would do: `paid_amount` (what moves over), `due_amount` (left to pay), `credit_amount` (left over) and `waive_amount`. `None` until its tax is known. |

| `taxes` | What it does. See [Tax](#tax). |
|---|---|
| `prepare(invoice, must=False)` | Work out the tax of a draft, unless that was done for today and for all that is on it now. Returns the draft as it is stored then. Without an answer it is saved as `waiting` or `held`. With `must` it also asks for a `held` one, and raises `tax_unavailable` or `tax_problem`. Any other invoice is left alone. |
| `confirm_number(account, reason, key=None, expected_revision=None, request=None)` | Staff looked up the account's `tax_number` and it is right. Only from then on can it change the tax. Refused with `wrong_state` when there is no number. |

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
| `start_payment(invoice, return_url=None, method=None, amount=None, key=None, expected_revision=None, request=None, embedded=False, transfer=False, pay_with=None)` | Start an online payment and return the `PaymentAttempt`. Its `_redirect_url` is the page to send the customer to, or `None` when nothing is left for them to do. With `embedded` they pay [in the project's own page](providers.md#a-payment-form-in-the-projects-page): `_form` has what it needs, and `_redirect_url` is `None`. With `transfer` they pay by [bank transfer](providers.md#bank-transfers): it needs no page and no `return_url`, and `waiting_transfer()` says where to send the money. With `pay_with`, `card` or `bank_debit`, the page or form offers [only that](providers.md#which-way-to-pay-and-how-much). `method` is the `uuid` of a saved method, which is charged at once. Without `amount` it pays the balance. An open page for the same invoice is closed first. |
| `transfer_details(invoice)` | The [bank details](providers.md#bank-transfers) for the transfer an invoice waits for, or `None` when the provider only has a page. It asks the provider, so not inside a transaction. `wrong_state` when no transfer is waited for. |
| `sync(attempt)` | Read the payment at the provider and apply the answer. Returns the attempt as it is now. Safe to repeat. |
| `run(call)` | Run a money call. Close an open online payment that is in its way, and work out the tax of a draft that needs it. See [below](#an-open-online-payment). |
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
| `groups(account)` | Those that did not end as a row for each plan and today's price: `plan`, `interval`, `unit_amount`, `currency`, `count`, `quantity`, `amount`, `ending` and `changing`. For a page about an account that has hundreds. |

| `plan_changes` | What it does |
|---|---|
| `start(account, changes, when=None, reason="", version=None, by_customer=False, key=None, expected_revision=None, request=None, today=None)` | Change or end subscriptions of the account. See [Change a plan](#change-a-plan). Call it through `attempts.run`. `when="now"` for a lower plan needs a `reason`. Returns a [`SubscriptionChange`](records.md#what-is-sold). |
| `preview(account, changes, when=None, by_customer=False, today=None)` | What `start` would do and cost, as a plain dict. The [REST page](../../web_developer/billing/README.md#change-a-plan) lists what is in it. Saves nothing. |
| `undo(change, reason="", key=None, expected_revision=None, request=None)` | Take back what has not started. What has started stays. Call it through `attempts.run`. |

| `recurring` | What it does |
|---|---|
| `rebill(invoice, key=None, expected_revision=None, request=None)` | Bill the periods of a voided subscription invoice again, on a new draft that staff issue. See [Billing a period again](#billing-a-period-again). |
| `upcoming(account)` | `(date, estimated total)` of the next invoice from subscriptions, or `None`. It saves nothing. The estimate is before tax, because no tax service is asked. |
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
| `make(invoice, recipient="", can_pay=True, minutes=None, request=None)` | The same without an event or a lock, for your own code to pass on. With `can_pay=False` it is only for printing: then give it the `request`, or staff cannot see who [opened the page](#who-opened-an-invoice). `recipient` is the billing address it is sent to: the link stops when that address leaves the account. Without `minutes` it lasts 30 days, from the due date when that is later than today. |
| `revoke(invoice, key=None, expected_revision=None, request=None)` | Stop every link to this invoice, also the ones to print |

| `views` | What it does. See [Who opened an invoice](#who-opened-an-invoice). |
|---|---|
| `record(invoice, request, way="customer", refresh=False)` | Keep that this caller opened the invoice, for a page of your own that shows one. It returns nothing and never raises. |

| `notices` | What it does. See [Customer emails](#customer-emails). |
|---|---|
| `send_invoice(invoice, key=None, expected_revision=None, request=None)` | Email an issued invoice again, to every address of the account. A job sends it, and the invoice does not change. Refused with `not_supported` while email is off, and with `invalid_field` when the account has no address. |

| `documents` | What it does |
|---|---|
| `render(invoice)` | An issued invoice as HTML: `invoice`, and `receipt`, which is empty until money was paid |

| `accounting.export` | What it does |
|---|---|
| `export(issuer, mode, starts_on, ends_on)` | Every bill, credit, payment and payout of those days as a [spreadsheet for accounting](accounting.md#the-spreadsheet), as text. Both days are included, at most 366. |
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
- A refusal is a `BillingError` with an `error_code`. Nothing has been saved, so the same key can be used again after a fix. The two exceptions come from `start_payment`: after `payment_refused` the attempt is `failed` and needs a new key, and after `provider_unavailable` send the same key again. The tax of a draft is also kept when `issue` is refused after working it out. The codes are in the [REST API](../../web_developer/billing/README.md#basics).
- Change other fields, such as an account's address, with an ordinary REST edit or `atomic_save()` after `set_expected_revision(row.revision)`. Do not `save()` a loaded row. That writes every column back, including balances that may have moved.
- Issuers and shipping options are plain records too. Raising or removing an issuer's `second_approval_amount` waits only over REST. Your own `atomic_save()` changes it at once.

### What goes on a draft

`create_invoice` and `preview` take the same input and give the same price before [tax](#tax). `preview` also asks for the tax. A new draft gets it from `taxes.prepare`, or when it is issued.

- `lines`: each has `description`, `quantity`, `unit_amount`, and optionally `kind` (`item`, `subscription` or `charge`), `tax_category`, `accounting_code` and `detail`. `kind` is `item` unless you send another. It also decides [which address the tax follows](#where-a-line-is-taxed). A negative `unit_amount` is refused. Use a discount.
- `discounts`: for this invoice only. Each has `name`, `percent_bps` or `fixed_amount`, `reason`, and optionally `covers`. The account's own discounts in force today are always added.
- `shipping`: `{"option": slug}`. An option priced by weight also needs `weight`, and a quoted one needs `amount`.
- `ship_to`: an address. With `shipping` and no `ship_to`, the draft takes the account's `shipping_address`, or else its `billing_address`.
- `include_pending`: also take every waiting charge, and the account's `next_invoice_only` discounts. `lines` may then be empty, as long as a charge is waiting.
- `supplied_on`, for `create_invoice` only: the day the goods or services were supplied, when that is not the day of issue. It is the tax date that a VAT invoice shows. It does not change the rate.
- `back_url` and `back_label`, for `create_invoice` and `import_issued` only: the [way back](#a-way-back-to-your-pages) from the page of a pay link to your own.

### Examples

They share these imports, and an `account` in US dollars.

```python
import uuid

from mojo.apps.billing.models import Plan, ShippingOption
from mojo.apps.billing.services import (
    accounts, approvals, attempts, credits, discounts, drafts, invoices, payments, pending, plans,
    recurring, subscriptions, taxes)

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
bill = taxes.prepare(bill)                      # only for a business that adds tax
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

Below the limit it credits the invoice. Otherwise `billing_errors` answers 200 with `data.approval`, and the credit note is made when another person approves it, over REST or with `approvals.approve(approval, request)`. A group key that [does not act as a person](access.md#second-approval) gets 403 `person_needed` instead. `attempts.run` closes an online payment that is still open on the invoice.

**Tax**, with a rate that the business types in, here 8.25% on everything sent to one place:

```python
from mojo.apps.billing.services import taxes

issuer = account.issuer
issuer.tax_provider = "fixed"
issuer.tax_rates = [{"region": "XX-YY", "name": "Sales tax", "percent": "8.25"}]
issuer.set_expected_revision(issuer.revision)
issuer.atomic_save()

bill = invoices.create_invoice(account, lines, ship_to=address)     # an address in XX-YY
bill = taxes.prepare(bill)                      # only to see the total before it is issued
bill.tax_amount, bill.total_amount              # (990, 12990)
bill = invoices.issue(bill)
```

**An online payment**, for an account whose issuer has a [provider](providers.md#turn-it-on):

```python
attempt = attempts.start_payment(
    bill, "https://app.example.com/billing", key=str(uuid.uuid4()), request=request)
if attempt._redirect_url:
    ...                                         # send the customer there
attempt.status                                  # "action_required", or "succeeded" for a saved card
```

To keep the customer on the project's page, use [the provider's form](providers.md#a-payment-form-in-the-projects-page). A [bank transfer](providers.md#bank-transfers) needs neither a page nor a form.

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
- **Turn service on when `subscription.started` arrives,** and `event.account.mode` is `live`. It is sent when the invoice is paid, however that happened. When it was paid by bank, that is when the money has arrived. The days before are not given back. When the first period is over by then, the next one starts on that day.
- A sign-up that is not paid within 3 days is closed: its invoice is voided and it ends, with `subscription.ended`. It stays open while a payment page is open, a [bank transfer](providers.md#bank-transfers) is expected or money is on its way, or when a part was paid or credited. Then a person decides: take the rest of the money, or credit the invoice in full and `cancel` the sign-up.
- A sign-up's invoice takes the account's discounts, but no waiting charges and no lines of your own.
- With [tax](#tax), `subscribe` asks the tax service while nothing is saved. When there is no answer it raises `tax_unavailable` and nothing exists. Send the same `key` again later. Do not call it inside a transaction of your own: there it can only work with rates the business typed in, and otherwise raises `tax_needed`.

### Change a plan

`plan_changes` changes the plan, the seats or the price of an account's subscriptions, or ends them. One request takes up to 1,000 of them. All of it happens, or nothing.

```python
from mojo.apps.billing.services import attempts, plan_changes

rows = [{"subscription": 41, "plan": "pro"}, {"subscription": 42, "ends": True}]
shown = plan_changes.preview(account, rows)
if not shown["refused"]:
    change = attempts.run(lambda: plan_changes.start(
        account, rows, reason="Asked by phone", version=shown["version"], key=key, request=request))
```

- **When each one starts and what it costs** is in [pricing.md](pricing.md#plan-changes). `when="next_period"` lets all of it wait. `when="now"` also lowers a plan now, and gives back what is left with a credit note. It ends a subscription today, without giving anything back.
- **To take back a wrong upgrade that has started,** send the old plan and seats with `when="now"`. That plan [costs what was paid for it](pricing.md#going-back-in-the-same-period) in this period, not the price of today. An agreed price has to be sent again, or it is over with the next period. A plan that is switched off has to be switched on for it. `undo` only takes back what has not started.
- Each row has a `subscription` and what will be different: `plan` (a slug), `quantity`, `custom_unit_amount` (`None` is the plan's own price), or only `"ends": True`. Whatever you leave out stays.
- **To end one package and start another on the 1st, at an agreed price,** change the plan: `{"subscription": 41, "plan": "new", "custom_unit_amount": 2500}` with `when="next_period"`. It stays one subscription, so no day is billed twice.
- A row with today's terms takes a subscription out of what waits.
- `preview` saves nothing and leaves an open payment alone. It says what is paid today and on the next bills, what starts when, and in `refused` every subscription that cannot change, with the reason.
- **`version` is what somebody agreed to.** Give it to `start`. When a day or an amount is not the same any more, `start` raises `record_changed` and nothing happens.
- A request for many subscriptions makes no bill for each of them. The difference of each is a line on the next bill of that subscription, together with all that are billed that day. For an offer and for yearly plans they are on one bill the same day.
- Turn features on and off when `subscription.changed` arrives, one for each subscription. The answer of `start` can be an [offer](pricing.md#upgrades-that-wait-for-payment) that nobody pays.
- With `by_customer=True` the rows name subscriptions by `uuid`, and it follows what the issuer lets customers do: `customer_can_change`, `customer_can_cancel` for a row that only ends, `upgrade_when` and `change_timing`, and of the plans only those with `customer_can_choose`. The customer endpoints do that.
- With [tax](#tax), the tax of an offer is worked out before it is saved, as for a sign-up.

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

### Credit and refund in one step

A credit note makes money the account's credit, and a refund sends credit back. `credit_refunds.start` does both in one call:

```python
from mojo.apps.billing.services import attempts, credit_refunds

seen = credit_refunds.preview(invoice, [{"line": line.pk}])          # show it first
both = attempts.run(lambda: credit_refunds.start(
    invoice, "Arrived damaged", [{"line": line.pk}], key=key))
both.credit_amount, both.refund_amount, both.shown_status()          # 4330, 4330, "refunding"
```

- **Second person.** Over REST someone else approves both amounts, once, from the issuer's limit on. `start` itself never asks. In a staff endpoint of your own, use `approvals.run_or_ask(request, "credit_refund", invoice, key, reason="Returned", lines=[...], wait=True)`, as in the [example](#examples).
- **The refund can be less than the credit.** Only money that came in online and that this credit frees is sent back, each part to the payment it came from. A part that the invoice still owed is only taken off. A part paid by check or as goodwill stays the account's credit: `kept_amount` in the preview. When nothing can be sent back it is refused with `over_limit`, and nothing is credited.
- It is refused whenever [a refund](providers.md#refunds) is, for example before `hold_until` or during a dispute. Then nothing is credited either.
- **The refund can fail** after the credit note is made. The status is then `refund_failed`, and the money is the account's credit. `retry` sends the same amount to the same payment again, and never credits twice. It needs no new approval, because nothing about it changed. It is refused with `over_limit` when the credit was used meanwhile, and with `wrong_state` when somebody has refunded that payment in another way. `cancel` then closes the record.

**A return** waits until the goods are back:

```python
both = attempts.run(lambda: credit_refunds.start(
    invoice, "Returned", [{"line": line.pk}], wait=True, key=key))
...
attempts.run(lambda: credit_refunds.go_ahead(both))       # when the goods are checked in
```

- With `wait` it is tried and undone, so what cannot work is refused at once. The record keeps the exact amounts. Where a second person is needed, they approve those at the start, not again at the end.
- `go_ahead` moves exactly those amounts. It is refused with `over_limit` when less is left on a line than was asked for, and with `record_changed` when an amount would be different now. Nothing moves then, and trying again does not help: cancel it, and ask again for what is left.
- It waits until `go_ahead` or `cancel`. It never ends by itself.
- Several can wait for one invoice. They reserve nothing.
- **Goods can come back before the second person has approved.** There is no record then. So your project keeps its own mark that they are back, and calls `go_ahead` at the check-in, on the event `credit_refund.asked`, and once an hour for what still waits. Catch `BillingError` at the check-in, so that a refund that cannot go yet does not stop it. Show staff the ones that keep being refused.

### An invoice that was sent elsewhere

A customer owes on an invoice that another system sent, for example the accounting system. `import_issued` brings it in as it was:

```python
import uuid

from mojo.apps.billing.services import invoices

bill = invoices.import_issued(
    account, number="1042", issued_on="2026-11-02", due_on="2026-12-02",
    lines=[{"description": "Reader", "quantity": 2, "unit_amount": 12500, "accounting_code": "4000"},
           {"description": "Cable", "quantity": 2, "unit_amount": 0}],
    shipping={"name": "Ground", "amount": 2050},
    ship_to={"line1": "1 Dock Road", "city": "Northport", "region": "NO", "country": "XA"},
    reference="ORDER-7", total_amount=27050, key=uuid.uuid4(),
    back_url="https://shop.example.com/?group=1#/orders/7", back_label="Back to your order")
```

It is issued and owed at once. It can be paid, credited, written off and [updated](#an-updated-bill) like any other, and the customer sees it in their list.

- **The total must fit.** `total_amount` is what the customer was billed. When the lines and the shipping come to something else, it is refused with `invalid_field` and nothing is saved.
- **Nothing is added.** The account's discounts, waiting charges, purchase order number and tax stay out. An invoice with tax or a discount on it cannot be imported yet, because its total does not fit.
- **The number comes in once.** A number that the issuer has already, imported or its own, is refused with `already_exists`. The issuer's own numbers go on where they were, and pass over an imported one.
- `shipping` is the `name` and `amount` that were billed, with an optional `accounting_code`. It is no shipping option.
- **Stop it in the other system first.** Switch off online payment and reminders for it there before you import it, so that nobody pays it twice. From then on record its payments here.
- **Nobody is told.** There is no email, and [no reminder](#reminders) ever, however late it is. So it is not in Follow-up either, and there is no `invoice.final_notice`: look for late ones in the list of invoices. Staff can email it with the action `send`. Autopay does not charge it. The event is `invoice.imported`, never `invoice.issued`.
- `back_url` and `back_label` are the [way back](#a-way-back-to-your-pages) from its pay page to your own. Send them now, because they cannot be added later.
- **It is all still owed.** Import what nothing was paid on. A payment recorded here emails a receipt and goes to accounting, so a part that was paid before would be booked twice.
- **Accounting has it already**, so it is [looked up there and never sent](accounting.md#an-imported-invoice). Payments and credit notes after it go there as usual.
- **The customer does not owe it any more:** [credit](records.md#credit-notes) it, so that accounting hears of it. `void` is refused.
- **The import was a mistake,** such as a wrong number or customer: `undo_import`. The invoice is then `void`, its number is free, and the right one can be imported. The customer no longer sees the wrong one. Nothing changes in the accounting system. Refused when it has a credit note.
- **A mistake that was paid:** the money becomes the account's credit. Use it on the right invoice of the same customer. Accounting does not hear of credit that is used, so check there which invoice the payment is on. When the money is another customer's, `return_payment` it, and record it again on their invoice.
- `import_issued` and `undo_import` never need a second person.
- **All or nothing.** Several invoices of one account can share a transaction of yours, so that all of them come in or none. The same goes for `undo_import`. Give each its own `key`, and let a `BillingError` leave the transaction. Never import for two accounts in one: see [Locks](#locks).

### An updated bill

An issued invoice never changes. When a customer has paid and something is different after all, such as the address, an item or a price, make an updated one. Only the difference is owed:

```python
from mojo.apps.billing.services import drafts, invoices, replacements, taxes

draft = taxes.prepare(replacements.start(bill, ship_to=new_address, key=key))
draft = drafts.add_line(draft, "Asked by phone", description="Case", quantity=1, unit_amount=900)
replacements.outcome(taxes.prepare(draft))      # show it before anybody agrees
new = invoices.issue(draft, reason="The customer moved", key=str(uuid.uuid4()))
```

- **The draft** has the lines, prices, discounts and shipping of the first invoice, as they are on it, whatever the account's discounts or the price list say today. Its references, notes and way back come along too, and a `supplied_on` that you gave. It is due as any new invoice, so send `due_on` with `issue` to keep the first day. It is an ordinary draft: change it with the [`drafts` calls](#built), or `void` it when nothing comes of it. Nothing moves until it is issued, and the first invoice still counts.
- **Shipping keeps its price** when only `ship_to` changes. Send `shipping` too when the new place costs something else.
- **Issuing it does everything in one transaction.** The new invoice gets its number. The first one is credited in full, with its own tax, and stays on record as `credited`. The same payments then pay the new one, so each keeps its `hold_until`, and can still go back to the card it came from. When any part is refused, the first invoice stands as it was. The customer gets one email, the new invoice with what is left to pay.
- **It costs more:** the customer owes the difference, `due_amount`. With `waive=True` they do not pay it: it is given as goodwill, with your `reason`. What was still owed on the first invoice is never waived, also not a part that was written off.
- **A small difference cannot always be paid online.** A provider has a minimum, such as 0.50 USD at Stripe. A new tax rate alone often makes less than that, so waive it when you issue.
- **It costs less:** the rest is the account's credit, goodwill first, then from the newest payment. To send it back, [refund](providers.md#refunds) that payment.
- **Ship on the new invoice.** `funds_cleared` is false on the first one from then on, and true on the new one once the difference is paid or waived. So move your order over when you hear of it:

```python
def on_replaced(event):
    Order.objects.filter(invoice=event.invoice_id).update(invoice=event.data["replaced_by"])

billing.on("invoice.replaced", on_replaced)     # event.invoice is the first one
```

If the order is being packed already, stop it and let it wait again, with the address and lines of the new invoice.

- **Refused:** an invoice for a subscription, with `not_supported`, because its periods are billed once. One with a credit note, or of zero, with `wrong_state`: make a new invoice instead. One whose money was sent back or is disputed, with `dispute_open`. While a bank payment for it is on its way, issuing answers [`payment_in_progress`](#an-open-online-payment).
- The checks run again when it is issued. When two drafts replace the same invoice, the second one is refused. The new invoice can be updated again.
- **Waiting charges and one-time discounts** were used up by the first invoice. When you take one off the updated bill, or void it, it does not wait again: add it once more if a later invoice should have it.
- **Second person.** Over REST someone else issues it when what the customer gets back, need not pay or gets off by hand reaches the [limit](access.md#second-approval). So do `charge` lines added by hand, as on any invoice. A difference that comes from the tax, the shipping or an `item` needs nobody.

### An open online payment

An open attempt could still take the customer's money. So `void`, `undo_import`, `credit`, `credit_refunds.start` and `go_ahead`, `use_credit`, ending a sign-up, and `record_payment` for that invoice are refused with `payment_in_progress` while there is one. They are plain database calls and never talk to the provider themselves. Issuing an [updated bill](#an-updated-bill) closes the page by itself, unless you call it inside a transaction of your own.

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
- `run` does the same for `tax_needed`: it works out the [tax](#issue-with-tax) of the draft, once, and runs the call again.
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

- Every call that changes something locks the `BillingAccount` row, and that is the only lock apart from the number sequence, which `issue`, `import_issued` and `credit` take after it. A provider's keys lock the provider's own row, and `add_price` the plan's. So two requests for one account wait for each other. Requests for different accounts wait only while they take a number from the same issuer: it stays locked until your outermost transaction ends.
- Work on one account per transaction, and keep it short. Issuing, importing or crediting for several accounts in one outer transaction can deadlock on the number sequence. PostgreSQL then cancels one of them.
- No lock and no transaction is held while a provider or a tax service is called.

## Tax

Each business chooses with `tax_provider` on its issuer how its tax is worked out. Setup is in [Turn on tax](README.md#turn-on-tax).

| `tax_provider` | How |
|---|---|
| Empty, the default | No tax is added |
| `fixed` | With the rates the business types in, in `tax_rates`. Nobody is called, and nothing is reported anywhere. |
| `stripe` | By Stripe Tax, where the business is registered there. Every sale, credit note and void is reported to it. |
| `fake` | For tests, with test money only |

Prices never include tax. The tax comes on top of what is left after discounts, and shipping is taxed too. How it is rounded is in [pricing.md](pricing.md#tax).

### Where a line is taxed

| Lines | Address |
|---|---|
| `item` and `shipping` | The invoice's `ship_to`, else the account's shipping address, else its billing address |
| `subscription` and `charge` | The account's billing address, else its shipping address |

- When the two are different places, the invoice has two *parts*. Each is a calculation and a record of its own. A part has at most 100 lines with Stripe, so a very long invoice has more.
- With `fixed` the address needs the two-letter code of its country, and the code of its region where the rates name one. Stripe also needs the state and the postal code where the rate depends on them.
- **Category.** What is sold decides the rate. A subscription's line goes by the `tax_category` its plan has today, so correcting the plan corrects its drafts. Any other line has its own. Without one, the issuer's `default_tax_category` counts. For Stripe it is one of [its tax codes](https://docs.stripe.com/tax/tax-codes), such as `txcd_10103001`, and a line without one is held. For `fixed` it is any word that `tax_rates` uses. Shipping needs none.
- **`nontaxable`** is billing's own category, for a line that is never taxed. No service is asked about it.
- **Exemptions.** A [`TaxExemption`](records.md#who-is-billing-and-who-pays) of the place counts from its first to its last day, by the day of issue.
- **Tax numbers.** A business customer in another country may have to account for the tax itself. That happens only with a `tax_number` that staff [confirmed](access.md#tax), written with its country letters first. Billing does not check it anywhere. With Stripe only UK and EU VAT numbers count. Any other is printed on the bill and never sent.

**When a line has no tax,** its `zero_tax_reason` says why:

| `zero_tax_reason` | Meaning |
|---|---|
| `not_registered` | The business collects no tax in that place. Sets `tax_warning` on the invoice, because it may have to. |
| `not_supported` | The tax service does not know the tax of that place. Also a `tax_warning`. |
| `no_tax_here` | The place has no such tax |
| `product_exempt`, `zero_rated` | What is sold is not taxed there, or at 0% |
| `customer_exempt` | The customer has an exemption |
| `reverse_charge` | The customer accounts for the tax. The invoice says so. |
| `nontaxable` | The line's own category says so |
| `too_small` | The tax comes to nothing after rounding |
| `no_amount` | The line costs nothing |

### Issue with tax

The tax is worked out on the draft, outside any transaction, and only copied when it is issued.

1. `taxes.prepare` asks for the tax and saves it on the draft, with a fingerprint of what it depends on: the day, the places, the amounts, the categories, the exemptions, a confirmed number, and the service or its rates.
2. `issue` compares that with today. When anything differs, it asks again first. So a draft of last week gets the rate of today.
3. If that changes the total, and you sent an `expected_revision`, the answer is `record_changed`. The draft keeps the new total. Show it, and try again.
4. In the transaction that issues the invoice, billing freezes the tax and writes a [`TaxRecord`](records.md#history-and-accounting) for each part. A job reports it.

After that nothing is worked out again. A credit note and a void give the tax back at the original rate. Nothing else does, a refund included.

**In your own transaction** a tax service cannot be called, so `issue` raises `tax_needed`. Work the tax out before the transaction:

```python
bill = invoices.create_invoice(account, lines, key=key)
taxes.prepare(bill, must=True)                  # raises when there is no answer
with transaction.atomic():
    invoices.issue(bill)
    order.confirm()                             # your code
```

Or wrap all of it in [`attempts.run`](#an-open-online-payment). With `fixed` rates `prepare` also works inside a transaction.

### When there is no answer

**Nothing is ever issued without its tax.** The draft stays, with a `tax_status`:

| `tax_status` | Meaning | What happens |
|---|---|---|
| Empty | The business adds no tax | |
| `needed` | Nobody has asked yet | `prepare` or `issue` asks |
| `ready` | Worked out, for the day it was asked | It can be issued that day. After a new registration at the tax service, `calculate_tax` asks again for a draft with a `tax_warning`. |
| `waiting` | `tax_problem` is `no_answer`, or `not_set_up`: no key, a key that is refused, no head office at the service, or live money that is [switched off](providers.md#turn-it-on) | A job asks again every 5 minutes. Then the [billing run](#the-billing-run) issues its own drafts, and staff the others. |
| `held` | Someone must correct what `tax_problem` names | Once that is done, the next billing run asks again for a draft that it is about to issue. For any other `issue` does, or the action `calculate_tax`. |

| `tax_problem` of a `held` draft | What to correct |
|---|---|
| `address_incomplete`, `address_unknown` | The address |
| `place_mismatch` | The state and the postal code do not belong together |
| `category_missing`, `category_unknown` | The `tax_category` of the line, the plan or the issuer |
| `tax_number_invalid` | The customer's `tax_number` |
| `refused` | Something else that the service does not accept |

An invoice issued after an outage has the date of the day it is issued.

### What the tax service is told

`services/tax_records.py` sends each `TaxRecord`, every 5 minutes, until the service has it.

- **Each is reported once.** Its `reference` is made from the `uuid` of the invoice or credit note, and works only once at the service. When an answer is lost, the same one is sent again and found there.
- **A sale counts on the moment of issue,** also when it is sent later.
- **A reversal counts on the day the service receives it,** because it takes no date from us. Mostly that is minutes after the credit note or void. After an outage it can fall in a later month, and so in another tax return.
- A reversal waits until its sale is there. It goes to the service the sale went to, also when the business has moved to another one.
- A `failed` one was refused. `error` says why. Staff correct the cause there and use its action `retry`.
- `fixed` reports nothing, and has no records.

| Incident category | When |
|---|---|
| `billing:tax_waiting` | The service gives no answer, and drafts have waited for over 15 minutes |
| `billing:tax_held` | Drafts of the [billing run](#the-billing-run) are held. Or a [notice of a renewal](#yearly-renewals) went out without its tax: this one is for an account. |
| `billing:tax_record_failed` | A sale or a reversal was refused |
| `billing:tax_record_stuck` | One could not be sent for 3 days. Stripe forgets a calculation after 90. |

Each comes once a day for a business, or for that account, at most. Those for a business have the number of rows and their ids.

### Tax interface

Tax is a separate interface from the [payment provider](providers.md), so a business can use one company for payments and another for tax. It is in `services/tax/`. `tax.connect(issuer, mode)` is the only way in. `stripe` and `fake` take their key from the issuer's own [`BillingProvider`](records.md#money-through-a-provider) row of that kind and mode, also when it is switched off for payments.

| Method | What it returns |
|---|---|
| `calculate(part)` | `ref`, `at`, `region` and `lines`, one for each line of the part: `ref`, `tax`, `taxable`, `name`, `percent`, `reason` and `line_ref`. A line has tax or a `reason`. |
| `record(reference, calculation_ref, posted_at)` | The service's reference of the sale |
| `reverse(reference, sale_ref, lines=None)` | `ref`, and `posted_at`, the moment it counts from. Without `lines` it takes the whole sale back. |
| `registrations()` | The regions where the business collects tax |

To add one, write a class on `TaxProvider` with `_calculate`, `_record`, `_reverse` and `_registrations`, and add it to `TAX_PROVIDERS`.

- The same `reference` must never make a second record.
- A remote service is never called inside a transaction. The base class raises `RuntimeError`.
- Raise `TaxUnavailable` when nobody knows, and `TaxProblem` when a person must correct something. Give reasons in billing's words, never the service's.
- `tests/test_billing/_tax_suite.py` has the checks that every service must pass. `tests/test_billing/tax.py` shows how to run them with a driver of your own.

## The billing run

Once an hour, at minute 5, every account with something to do gets a job of its own. So the job engine and its schedule must be running. Something that comes due just after that waits up to an hour.

A day is a day in the issuer's time zone. An account's run does this, in order:

1. **Start and end.** A subscription whose first day has come becomes `active`. One whose `ends_on` has come becomes `ended`. A [change of plan](#change-a-plan) whose day has come starts, and an offer that was not paid in time ends. While the provider cannot say whether it was paid, no other change and no end of its subscriptions takes effect, and [they are billed later](pricing.md#upgrades-that-wait-for-payment).
2. **Bill.** Each billing date that has come gets one draft, oldest first, with a line for every period not billed yet, on the plan and price of its first day. The draft also takes the differences of plan changes, the waiting charges, the discounts in force on the billing date, and the project's [own lines](#your-own-lines). After an outage each missed date gets its own invoice.
3. **Tax.** Outside any transaction, the [tax](#tax) of the new drafts and of those about to be issued is worked out.
4. **Issue** the drafts that are `auto_issue_days` old. The days count from when the draft was made. When the field is empty, staff issue them.
5. **Charge** what is due, where the customer agreed to [autopay](#autopay).
6. **Close sign-ups** that were not paid within 3 days.
7. **Tell the customer**, from 8:00 on: [reminders](#reminders) of unpaid bills, and [notices](#yearly-renewals) of yearly renewals.

- **No period is billed twice.** The run reads what is due again under the account lock, and the database refuses a second line for one period. Running it again changes nothing.
- A draft that anybody touched is left to staff, also when they only asked for an approval. So is one from `rebill`.
- A line that staff take off a draft is not billed again.
- A draft whose tax is not known yet is left for a later run. That is no failure. Working out the tax does not count as touching a draft.
- The run never asks for a [second approval](access.md#second-approval), because the plan and the price were already someone's decision.
- Each invoice is its own transaction. When one fails, the others go on, an incident `billing:run_failed` is filed, at most once a day per account, and the next run tries again.
- A closed issuer (`is_active` off) has no run.

### Billing a period again

When an invoice from the run is voided, its periods stay unbilled. If that was a mistake in the invoice, staff call `rebill`, or use the action of the same name. It makes a new draft for the same billing date and periods.

- Each period gets the price in force on its first day, so a price that was corrected counts. A period in which a change of plan was charged or credited keeps the price that this was counted from.
- Waiting charges and one-time discounts that the void set free come along. Lines typed in by hand do not.
- When the subscription now ends sooner, the period is cut at that day.
- It is refused with `wrong_state` when one of the periods has been billed on another invoice that is not void, or when nothing is left to bill.
- Staff must issue the draft. The run never does. When that draft is voided too, rebill the later one, because it knows about a cut.

### Autopay

Autopay charges the account's default [saved method](providers.md#saved-methods) for each invoice from the billing run, on its due date. Only the customer can turn it on, by agreeing to the words of `autopay.text(account)`. Those words, the person, the time, the address and the limit are [kept](records.md#who-is-billing-and-who-pays). Staff can stop it, with the account action `stop_autopay`. They cannot turn it on or approve a charge.

It charges only what the customer agreed to:

- Invoices due on or after the day they turned it on, and only those with a `recurring_on`. A sign-up's first invoice is never charged. The customer pays that one.
- Nothing when the person who pays is inactive, or the group that pays is not active. The project must still end the subscription, or bills keep coming.

**A charge that is too large waits.** The invoice becomes `held`, with the event `autopay.held`, until the customer approves it. The reason is one of these:

- `limit`: what it owes is over `max_amount`.
- `renewal`: it has a [yearly renewal](#yearly-renewals) that the customer was not told of in time, or that costs more than they were told.
- `unusual`: it is more than twice what is usual.

What is usual:

- It is the largest full price among the last invoice of each subscription on this one. What a dearer plan costs more does not count when the customer chose it. When all of them are new, it is the last invoice of each other subscription of the account. Without any, only the limit counts. An invoice that still waits for approval does not count, so the same mistake waits again the next time.
- Full price means without part months and discounts. So the first full month after a short or a free one is not unusual. Both sides are before tax. The customer's own `max_amount` is compared with what is owed, tax included.
- The first bill of an added subscription does not count, as long as it costs no more than the largest one the account already pays for. So a second kiosk is not unusual. A plan ten times as expensive is.
- A yearly renewal that the customer was told of never counts.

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
- Nothing is charged while the [account is on hold](#an-account-on-hold). What came due in that time is charged when the hold is over.
- An invoice is not charged while a [bank transfer](providers.md#bank-transfers) is expected for it, or while a payment on it is disputed.
- A lost dispute or a returned bank debit [turns autopay off](providers.md#when-a-bank-takes-money-back).

### Reminders

The issuer's `reminder_days` are days counted from the due date. Below zero is before it. `[-3, 0, 7, 14, 30]` is the default, and an empty list switches reminders off.

- **One email a day at most**, for all bills of the account that are due. After an outage only the latest reminder is sent. The run starts at 8:00 in the business's time zone.
- **Not every unpaid bill.** Left out are bills with a payment on its way, with a dispute, that [autopay](#autopay) will still charge, that are an [offer](#change-a-plan) of a day, or of an account on hold. When an email about a failed payment went out that day, the reminder waits for the next day on the list.
- All of this is looked at again just before the email is sent. When nothing is left to pay by then, there is no email.
- A bill never starts a reminder on its day of issue, because the bill itself was sent then. One that is due at once is listed when the account gets a reminder of others that day. An [imported](#an-invoice-that-was-sent-elsewhere) bill is never reminded of, nor one that was issued before billing had reminders.
- When a part of a bank transfer has arrived, the reminder says how much, and asks for the rest.
- **After the last day** billing sends `invoice.final_notice` and stops. Somebody has to talk to the customer: `GET account?follow_up=1` lists them. The last day is not passed over. While something is in its way it waits.
- When a payment is taken back, or a dispute is lost, the days start again: from that day, or from the due date when that is later. A return that staff record sends no email of its own, so the first reminder comes the next morning and says it. So does the first one after a dispute that was lost.
- Other days count at once, for unpaid bills too. A day that is over is not made up for.
- **A reminder never says that service will stop.** Billing does not decide that. Your project does.

`invoice.remind_on` is the day of the next one, or empty. The days are counted from `invoice.remind_from`.

### An account on hold

Use it when a customer promised to pay on a day, or while you sort something out. While it lasts:

- No reminder is sent, and nothing is charged by itself.
- Invoices are still made, issued and emailed. The customer can still pay, and autopay still asks for approval.

It ends after the day in `until`, or when staff call `release_hold`. Staff also have it as the account's actions `hold` and `release_hold`. The reason is for staff only.

### Yearly renewals

A customer hears `renewal_notice_days` before a yearly plan renews: when, what it will cost, and how to stop it. The default is 30, and empty is never. A law may ask for such a notice, and for certain words in it. Have a lawyer check that for the places you sell in.

- Everything that renews on one day is in one event, `subscription.renewal_notice`, and one email.
- The first period of a plan that just started is no renewal. A plan that changes to yearly is one, unless the customer chose it after the day of the notice.
- **When the price goes up after the notice**, a new one says so, as long as at least half of the days are left. A price that goes down needs none.
- The amount has the tax in it. When the tax service gives no answer it is asked again for 3 days. After that, or when the address is not good enough, the notice says "plus tax" and `billing:tax_held` is filed.
- **Autopay charges a renewal only when the customer knew.** The notice must have gone out at least half of the days before, and must name at least what this costs, before tax. Otherwise the invoice waits for approval with the reason `renewal`. The customer's own `max_amount` counts too.
- A notice went out when billing's email was sent. With email off, it is when your own handler of the event was done. When neither can reach the customer, no event is made, and a later run makes it.

## Pay links and printed bills

A link opens a page of this server, `BASE_URL` plus `/api/billing/pay`. It shows one issued invoice, takes the payment through the [provider](providers.md), and prints the invoice and the receipt. Nobody signs in. Who can see what is in [access.md](access.md#pay-by-link).

```python
from mojo.apps.billing.services import links

link, url = links.create(invoice, key=str(uuid.uuid4()))        # put `url` in your own message
```

- It needs `BASE_URL`, and the billing path in `MOJO_SENSITIVE_BODY_PATHS`. Without them the answer is `not_supported`.
- The page is billing's own, so the issuer needs no `return_origins` for it. The Pay button shows when the account's provider can open a page.
- To let a signed-in customer print, use [`my/print`](../../web_developer/billing/README.md#print-an-invoice-or-receipt). There is no PDF file: the page prints on A4 and Letter, and every browser can save that as a PDF.

**The look.** Each business sets its own on its issuer: `legal_name`, `address`, `email`, `tax_ids`, `logo_url`, `brand_color`, `payment_instructions` and `footer`. Put what else the law wants on a bill, such as a company number, in the `footer`. An invoice keeps all of it as it was on the day it was issued. The logo is only an address, so keep old logo files online.

**Tax on the bill.** Each line shows its rate and its tax, and each rate has a row with the amount it is taken from. The bill also has both tax numbers, the tax date when that is not the day of issue, the reverse-charge note, and the tax in a second currency when the issuer's `tax_exchange_rates` ask for it. A credit note shows the tax it gave back. Without tax none of this is there.

**Many subscriptions.** The page, the paper and the emails show the same thing many times as one row, such as 150 × Pro. The pay page opens a list of each one, to search, to page through and to download. Whoever holds the link sees it, with the `reference` and the facts in `detail` of each subscription, so keep out of those what a payer should not read. The paper says how many there are, and to open the bill online for each one. One line for each subscription stays stored: `bill_lines.groups(bill_lines.of(invoice))` gives the rows, and `bill_lines.listed(invoice, search="harbor")` each one.

**Your own template.** A project can replace `billing/invoice_v3.html`, the newest, with a file of the same name in its own templates folder. Do so before the first invoice, or the old ones change with it. It gets the values of `documents.values(invoice)`, and `is_receipt`, which says which of the two pages it is. The pay page needs an outer element with the class `bill` and an `aria-label`, which becomes the page title and the name of a saved PDF. The colours `--brand` and `--on-brand` in its `style` are also those of the Pay button. `{% load billing_text %}` gives the filters `{{ amount|short_money:currency }}` for `$1,234.50` and `{{ amount|money:currency }}` for `USD 1,234.50`. When `subscriptions` has a number, many are shown as one, so give the pay page a button inside an element with the class `full`: it opens the list. The other values are `lines` (`description`, `period`, `quantity`, `unit_amount`, `list_amount`, `discount_amount`, `net_amount`, `tax_amount`, `tax_percent`). `unit_amount` is what one costs in these days. It is `None` when that is no whole amount, such as a third of $13.94, and `period` when a line has no days, so test both before you print them. There are also `payments` (`received_on`, `method`, `name`, `amount`), `on_its_way` (payments without a result yet, not in any total) and `credit_notes`. Billing prints text with Django's normal escaping, so never mark a value as safe.

**Versions.** An invoice keeps the number of its template in `template_version`. A released template is never edited. `invoice_v1.html` stays for the invoices that were issued with it, from before there was tax, and `invoice_v2.html` for those with a row for each subscription. The next change is a new file, `invoice_v4.html`, and `documents.VERSION = 4`.

**On test money** the page, the paper and the emails say TEST.

### A way back to your pages

Whoever opens a bill from your page, or from an email, is then on a page of billing. Give the invoice an address, and the page has a link to it, before and after paying:

```python
bill = invoices.create_invoice(
    account, lines, reference="ORDER-7",
    back_url="https://shop.example.com/?group=1#/orders/7", back_label="Back to your order")
```

- `back_url` must be on the issuer's `return_origins`, as a [`return_url`](providers.md#turn-it-on) must. It has up to 2,000 characters, and may have a query and a part after `#`. Anything else is refused with `invalid_field`.
- `back_label` is the text of the link, up to 40 characters. Without it the link says "Back".
- It is on the invoice, so every link to it has it: from `links.create`, in an email, and from `my/print`. It is not on the printed bill.
- Only your server sets it, when it makes the draft or [imports](#an-invoice-that-was-sent-elsewhere) the invoice. It cannot be added later. The REST API takes neither field, and the billing run and `rebill` make invoices without one. An [updated bill](#an-updated-bill) keeps the one of the first.
- The link stays while a payment is checked or is on its way. A link that no longer works shows no way back, because the page then knows no invoice.
- It only opens your page. It says nothing about the payment, so [ask](#has-it-been-paid) before you act on it.

## Who opened an invoice

Billing keeps an [`InvoiceView`](records.md#history-and-accounting) each time someone opens one invoice. Staff read them at [`invoice_view`](../../web_developer/billing/README.md#who-opened-an-invoice). Customers are never told.

| `way` | When | Who |
|---|---|---|
| `customer` | `my/invoice/<uuid>` | The person, or the key |
| `link` | `guest/invoice`, from an email or a link that was passed on | The address it was emailed to. Nobody knows who a forwarded link reached. |
| `print` | `guest/invoice`, with a link that is only for printing | Whoever asked for the link |
| `staff` | `GET invoice/<id>` | The person, or the key |

Two other calls show what is on an invoice. Each adds a row only for a viewer who did not open that invoice in the last day:

- **The lines of a bill**, `my/invoice_lines`, `invoice_lines` and `guest/lines`, as a page or as a file.
- **A `POST` to `invoice/<id>` that changes nothing, and the action `calculate_tax`.** Both answer with the invoice, and neither is in the [history](records.md#history-and-accounting).

**Not recorded:**

- The list of invoices, a search in it and its download. They never have the whole invoice: a list that asks for another `graph` than `basic` or `customer` gets `list`.
- The answer to a new invoice, an edit or any other action. The history has who did it. A repeat with the same `idempotency_key` answers with the invoice as it is now, and adds nothing to either.
- The [spreadsheet for accounting](accounting.md#the-spreadsheet) and the list of lines without a code, `accounting/missing`. Both go through many invoices at once.
- Other records that name an invoice, such as a payment, an event, a credit note or an approval request.
- The email itself, and a page that was printed, saved or forwarded as a file.
- A link that does not work, or an invoice the caller may not see.
- A view that could not be saved. That is logged, and the invoice is still shown.

**A page of your own.** When your own endpoint shows a bill, record it there, after you know that the caller may see it:

```python
from mojo.apps.billing.services import links, views

views.record(bill, request)                     # a customer opened it
views.record(bill, request, way="staff")        # someone of the business did

link, url = links.make(bill, can_pay=False, minutes=15, request=request)    # they print it
```

- Every call is a row. When your page reads the bill again by itself, because it polls or a payment just went through, pass `refresh=True`. Then nothing is added if the same viewer opened it in the same way less than a day ago. Without such a view it is recorded all the same.
- **The same viewer** is the same person or key, signed in the same way. Anybody can hold a link, so there it is the same link from the same address and browser. Someone who opens a link at home and reads it again on another network has one row more.
- `refresh` is the page's own word. Whoever opened an invoice today can read it again with `refresh`, and only the first time shows.
- Do not call it for a page behind one of billing's own links. That page is recorded already.
- A view that cannot be saved is logged, and the invoice is shown all the same. In your own transaction only the view is lost.
- It costs one insert, and takes no lock that a payment waits for.

## Customer emails

With `BILLING_EMAIL_ENABLED` on, billing emails the customer after some of its own [events](#events-for-projects). An email goes to each of `accounts.recipients(account)`, with a [pay link](#pay-links-and-printed-bills) made for that address. Setup is in [Turn on email](README.md#turn-on-email).

| Event | Email | Not sent when by then |
|---|---|---|
| `invoice.issued`, `invoice.send_requested` | The invoice | It is void |
| `payment.cleared` | A receipt: one for the payment, with a link to each invoice it paid | The payment was returned |
| `payment.failed`, `payment.action_required` | The payment failed, why, and a link to pay | The invoice is void or owes nothing, or another payment for it is on its way |
| `payment.returned`, when a bank debit or transfer came back | The bank took back the payment, and which invoice is open again: the one it was for, or one that its money paid later as credit | The same |
| `autopay.failed`, only for `no_method` | The same | The same |
| `refund.succeeded` | A refund, also one that was made at the provider: how much, and a link to the invoice, unless that is void | The refund failed after all |
| `account.reminder_due` | A [reminder](#reminders): every bill that is due, how much, how late, and a link to each. Also the account's credit | It is another day, or nothing is left to remind of |
| `subscription.renewal_notice` | A [yearly renewal](#yearly-renewals): the day, the price, and what will be charged | One of the plans no longer renews that day |
| `subscription.change_scheduled` | A [change](#change-a-plan) that waits for its day: what each month costs now and from then on, with other changes that wait. These are before tax, and before discounts when the account has any: the email says so. | Nothing waits any more, or it all started at once. That is on a bill. |

- Nothing else sends an email. Not a return that staff record, which is often a correction: the next reminder says it. Not goodwill. Not a card dispute, because the customer asked for it, and not a `use_transfer` that failed, because staff tried it. Not `autopay.held`, because the invoice email says it. Not an `autopay.failed` for another reason: it comes after a failed payment or a return. And not an end of a subscription that staff set with `cancel`.
- **The invoice email says what happens next**: there is nothing to pay, a payment is on its way or autopay is charging it now, the default method will be charged on a day, the charge waits for approval, or how to pay. It is worked out when the email is sent. When the customer cannot pay online, it shows the invoice's `payment_instructions`.
- A charge that waits can only be approved after signing in. The email says why it waits, and offers the link to pay instead.
- **What was taken off the total has a row each**: credit notes, credit from the business, what was paid, and what is no longer due.
- **Subscriptions with the same plan, price, days and tax are one row**, so 150 of them are "150 × Pro, $12.00 each". Any other line is a row of its own. There are at most 10 rows, and one for the rest. Discounts are one row, and all rows add up to the total.
- After a failed try of autopay, the email says when it tries again, or that it does not.
- To email an invoice again, call `notices.send_invoice` or use the `send` action. The other emails are not sent again.

**The sender.** Billing sends from the `Mailbox` with the issuer's `email`. Without one it takes the default mailbox of that address's domain, and then the system's. The mailbox must allow outbound mail, on a verified domain. Answers go to the issuer's `email`.

**When it cannot send**, because of the mailbox, `BASE_URL` or `MOJO_SENSITIVE_BODY_PATHS`, it files `billing:email_not_ready` and tries again once an hour for 3 days. Your own handlers of that event run again with it, as after any [handler that fails](#events-for-projects).

**Each email goes out once.** A [`Notice`](records.md#history-and-accounting) is saved for each event and address before the email is sent, and gets its `sent_at` when the mail service has taken it. When the service refuses, or gives no clear answer, nobody knows whether the email went out. So it is not sent again by itself. Billing files `billing:email_unknown`, and the other addresses still get theirs. A person looks at it, and can send the invoice again. So an email can be missing. Very rarely the mail service delivers one twice.

**Your own wording.** Put a file of the same name in your own templates folder: `billing/email/invoice`, `receipt`, `payment_failed`, `refund`, `reminder`, `renewal` and `plan_change`, each as `.html` and `.txt`, with `billing/email/base.html` and `base.txt` around them. Start a `.txt` with `{% autoescape off %}`, or a name like "A & B" comes out wrong. The subject is fixed.

| Value | What it is |
|---|---|
| `business` | `name`, `email`, `logo_url`, `brand_color` and `text_color`, as they are now |
| `customer`, `currency`, `is_test` | The account's name and currency, and whether it is test money |
| `bills` | One for each invoice: `number` and `url`. On a receipt also `amount`, what the payment put on it. On a reminder `amount` is what is missing, and `note` when it is due. |
| `rows` | On an invoice, a receipt, a renewal and a change of plan: `text`, `amount` (text already), `note` and `strong` |
| On an invoice | `how`, which is `nothing`, `on_its_way`, `autopay`, `approval`, `online` or `instructions`, and `charge_on`, `due_on`, `total_amount`, `balance_amount`, `payment_instructions`. Also `method`, such as "Visa ending 4242", `max_amount`, the customer's limit, and `why`, a text for another reason to wait. |
| On a receipt | `amount`, `received_on`, `method`, and `credit_amount`, what is left of it as credit |
| On a failed payment | `reason`, `amount`, `method`, `try_on`, `is_card`, `by_itself` (autopay tried), `has_method`, `needs_customer`, and `balance_amount`, what the invoice still owes |
| On a refund | `amount`, and `number`, the invoice's. `bills` is empty when that is void. |
| On a reminder | `about`, which is `soon`, `late`, `last`, `returned`, `short` or `several`, and `total_amount`, `received_amount` (what is there of a transfer that is `short`), `due_on`, `is_late`, `is_today`, `can_pay`, `credit_amount`, `payment_instructions`, `method`, `is_by_bank` |
| On a renewal | `renews_on`, `amount`, `plus_tax`, `is_new_price`, `before_amount`, `is_first` (the first year of a yearly plan), `until` (its last day, when it ends within that year), `method`, `billed_on` and `charge_on` (empty when staff issue the bill), and `customer_url`, which is empty when customers cannot cancel |
| On a change of plan | `changes`, one sentence each, `is_end`, `is_all`, `is_one`, `ends_on`, `can_undo`, `customer_url` |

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
    status = invoices.status(order.invoice)
    if status.mode == "live" and status.funds_cleared:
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

**An order that is being packed.** To stop it, listen to `refund.started`, `dispute.opened`, `payment.returned` and `invoice.replaced`. An event names one invoice at most, so ask `status` again for every open order of `event.account`.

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
| `invoice.imported` | An invoice that [another system sent](#an-invoice-that-was-sent-elsewhere) was brought in. `data.number` and `data.total_amount`. |
| `invoice.import_undone` | That was a mistake. The same `data`. The invoice has no `number` any more. |
| `invoice.send_requested` | Staff asked to email it again |
| `invoice.credit_used` | Account credit was put on it |
| `invoice.paid` | It now shows `paid`, whatever made it so. A zero-total invoice sends it at issue. |
| `invoice.reopened` | It owed nothing and owes again, for example after a returned payment |
| `invoice.written_off`, `invoice.voided` | |
| `invoice.replaced` | An [updated bill](#an-updated-bill) took the place of this invoice. `data.replaced_by` is the id of the new one, and `data.credit_note` of the credit note. Also `data.paid_amount` (what moved over), `data.waived_amount`, `data.due_amount` (left to pay) and `data.credit_amount` (left over). |
| `credit_note.issued` | `data.credit_note` is its id |
| `credit_refund.asked` | A [credit with its refund](#credit-and-refund-in-one-step) was made, and approved if it had to be. `data.credit_refund` is its id. Also `data.credit_amount`, `data.refund_amount` and `data.wait`. |
| `credit_refund.credited` | Its credit note is made and its refunds are on their way |
| `credit_refund.canceled`, `credit_refund.closed` | It was dropped while it waited, or nobody tries its failed refund again |
| `link.created`, `link.revoked` | Staff made a pay link, `data.link` is its id, or stopped every link to the invoice |
| `payment.started` | An online payment was started. No money yet. |
| `payment.pending` | Its money is on its way |
| `payment.failed` | It did not go through, or was canceled on its way. `data.failure_code` says why. |
| `payment.cleared` | Money was received: recorded by staff or an integration, or confirmed by the provider |
| `payment.returned` | A payment, or a part of one, was taken back, by staff or by the bank. From a bank `data.amount` is how much, `data.dispute` the `uuid` of the [dispute](records.md#money-that-goes-back), and `data.dispute_kind` `dispute` or `return`. |
| `payment.return_reversed` | The bank gave some of that back. The same `data`. |
| `dispute.opened`, `dispute.closed` | The customer's bank opened a dispute about a card payment, or it is over. `data.status` is `open`, `won` or `lost`, and `data.due_at` the last moment to answer. |
| `refund.started` | Money is being sent back, and is off the payment. `data.source` is `provider` when it was made there. Also `data.refund`, its `uuid`, and `data.amount`, and `data.credit_refund` when it was made in one step with a credit note. |
| `refund.succeeded`, `refund.failed` | It was sent, or it failed and the money is back on the payment. A failure can come days after a success. |
| `credit.granted`, `credit.taken_back` | Goodwill was given, or taken back |
| `method.saved`, `method.removed` | A saved method. `data.is_default` or `data.was_default` says whether it is or was the default. |
| `method.default_changed` | Someone chose another default, or a method that needed action became the first usable one |
| `account.created`, `account.updated` | |
| `account.held`, `account.hold_released` | It was put [on hold](#an-account-on-hold), or is not any more. `data.until` is the last day, or `null`. |
| `account.reminder_due` | The customer is [reminded](#reminders) today. `data.day`, `data.invoices`, the ids of the bills whose day it is, and `data.last`, those with no other reminder after this. |
| `invoice.final_notice` | This invoice had its last reminder and is not paid. `data.balance_amount` is what it owes. |
| `account.tax_number_confirmed` | Staff confirmed the number in `data.tax_number` |
| `exemption.created`, `exemption.updated` | `data.exemption` is its id |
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
| `subscription.changed` | **Its new plan or number of seats counts now.** One for each subscription. `data.from` and `data.to` have `plan` (a slug) and `quantity`. Also `data.starts_on`, and `data.change`, the id of the request. A change that only ends one sends `subscription.end_set` instead. |
| `subscription.change_scheduled` | A change was asked for: one for each request. `data.change` is its id, and `data.counts` how many are `started`, `waiting` or `unpaid`. |
| `subscription.change_ended` | A change is over, and what had not started does not start: it was undone, not paid in time, or another one took its place |
| `autopay.turned_on`, `autopay.turned_off` | `data.consent` is the id of the consent, and `data.max_amount` its limit |
| `subscription.renewal_notice` | Yearly plans [renew](#yearly-renewals) on `data.day`. `data.amounts` has the price before tax of each, by the id of the subscription. `data.total_amount` is with tax, unless `data.tax_amount` is `null`: then it is not known. `data.lines` are the lines in groups, `data.is_first` says that the first year of a yearly plan begins, and `data.before` is the notice whose price went up, or `null`. |
| `autopay.held`, `autopay.approved` | An invoice waits for the customer's approval, or has it. `data.amount`, and `data.why`: `limit`, `renewal` or `unusual`. |
| `autopay.failed` | No more tries for this invoice. `data.failure_code` is the last one, or `returned` or `no_method`. Also `data.amount` and `data.tries`. |
| `payment.action_required` | The bank wants the customer to confirm an autopay charge, and nothing was taken. Ask them to pay the invoice. `data.attempt` and `data.amount`. |
| `payout.paid` | No account. The provider sent money to the business's bank, and the [daily check](providers.md#the-daily-check) knows what is in it. `data.payout` is its id. Also `data.amount`, below zero when it took money, `data.currency` and `data.mode`. |

- `invoice.paid` does not say that the money is safe. Before shipping, ask `invoices.status()`, as above.
- Working out the tax of a draft, and reporting it, send no event.
- `invoice.paid` and `invoice.reopened` come beside the event of the call that caused them, and name no person.
- `invoice.created` has `data.recurring_on`, the billing date, when subscriptions made the invoice, `data.rebill_of` when it bills a voided one again, and `data.replaces` when it is to take the place of another one.
- `subscription.started`, `subscription.ended`, `subscription.end_set` and `subscription.end_cleared` have `data.ends_on`, or `null` there.
- `payment.started`, `payment.pending`, `payment.failed`, and `payment.cleared` and `payment.returned` from a provider, carry `data.attempt`, the attempt's `uuid`. A payment page that is closed without money sends nothing.
- A `payment.cleared` that staff or an integration recorded, and a `payment.returned` by staff, name no `invoice`. The other events about an online payment, its refunds and its disputes name the invoice it was started for. A refund made in one step with a credit note names the invoice that was credited. A payment can pay others too, from what is left of it, so read `event.payment.allocations`.

## Settings

`BILLING_LIVE_ENABLED` and `BILLING_ALLOW_FAKE_PROVIDER` are described with [providers](providers.md#turn-it-on). Live money is on by default and the fake provider is off. Both also cover [tax](#tax). [Pay links](#pay-links-and-printed-bills) need `BASE_URL`, a setting of the whole project.

| Setting | Default | Purpose |
|---|---|---|
| `BILLING_EMAIL_ENABLED` | `False` | Send [customer emails](#customer-emails). While it is off, the `send` action is refused too. |

The `BILLING_` settings are read from the settings file only, not from database settings. Live money also needs the framework's `MEMBER_PERMS_PROTECTION` and `APIKEY_PERMS_PROTECTION` to name [the permissions only staff give out](access.md#who-can-grant-them). Business choices live on `IssuerProfile`. The [billing run](#the-billing-run) has no switch: it finds nothing to do until there is a subscription.

Plain records, such as accounting connections and tax exemptions, are saved with ordinary REST edits and have no call. Secrets can be set, never read.
