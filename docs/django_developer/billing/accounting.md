# Billing and accounting

> The documents, the spreadsheet, the queue and a fake connector for tests are built. No real accounting system can be connected yet. QuickBooks is #14839, and other parts marked **Later** name their task. See [README.md](README.md).

Every change in what a customer owes becomes one document for accounting, and so does every payout of the payment provider. Two things take the same documents: a [spreadsheet](#the-spreadsheet) for a range of days, which needs no setup, and a [connection](#a-connection) to an accounting system, which gets each document once.

Billing never waits for accounting.

## The documents

`services/accounting/documents.py` makes a document from a `BillingEvent`, so it exists from the moment the money call commits. A bill that was rolled back has none. An amount above zero means that the customer owes more, and below zero less. A `payout` is about the business's bank, not about a customer: above zero the money reached that bank, and below zero it was taken from it.

| Event | `kind` | `date` | `total_amount` | Lines |
|---|---|---|---|---|
| `invoice.issued` | `invoice` | `issued_on` | plus the total | One for each invoice line, then one for each tax |
| `invoice.imported` | `imported_invoice` | `issued_on` | plus the total | As an `invoice`. The accounting system [has it already](#an-imported-invoice). |
| `invoice.import_undone` | `import_undone` | The day it was undone | less the total | Every line of the import, turned round. Only in the spreadsheet. |
| `invoice.voided` | `void` | The day it was voided | less the total | Every line of the invoice document, turned round. A draft that is voided was never a bill, and has no document. |
| `credit_note.issued` | `credit_note` | `issued_on` | less the total | One for each credited line, then one for each tax |
| `payment.cleared` | `payment` | `received_on` | less the amount | One for each invoice it paid when it was recorded, and one for the rest, kept as credit |
| `payment.returned` | `payment_return` | The day it was returned | plus what was taken back | One |
| `payment.return_reversed` | `payment_return_reversed` | The day the bank gave it back | less that amount | One |
| `refund.started` | `refund` | The day it was made, or first seen when it was made at the provider | plus the amount | One |
| `refund.failed` | `refund_failed` | The day it failed | less the amount | One |
| `credit.granted` | `goodwill` | `received_on` | less the amount | As a payment |
| `credit.taken_back` | `goodwill_return` | The day it was taken back | plus the amount | One |
| `payout.paid` | `payout` | `arrives_on` | plus the amount | One for each kind of money in it, and one for its fees |

All documents of an account add up to what it owes, and a payout belongs to none: the balances and written-off amounts of its invoices, less its credit, plus what its payments are [short of](records.md#money-that-goes-back). A shortfall is money that was sent back without a credit note, so somebody still has to say what it was for. These two are no documents: credit used on a later invoice, because the total owed stays the same, and a write-off, which the business's accountant decides on.

On every document:

| Field | What it is |
|---|---|
| `kind`, `mode`, `currency`, `total_amount`, `lines` | |
| `reference` | The event's `uuid`. Our name for the record in the accounting system. |
| `recorded_on`, `date` | The day it was entered in billing, in the issuer's time zone, and the day it counts for. A payment typed in late has an older `date`. |
| `number` | The invoice's or credit note's own number |
| `invoice_number` | The invoice that a void, an undone import or a credit note is about |
| `corrects` | The `reference` of the document that this one undoes or reduces |
| `customer_ref`, `customer_name` | The account's `uuid`, and the name on the invoice, or the account's name for money. Empty on a `payout`. |
| `due_on`, `po_number`, `project_reference` | From the invoice. `due_on` is on an `invoice` and an `imported_invoice` only. |
| `method_kind`, `payment_reference`, `provider_ref` | From the payment. It has a `provider_ref` when it came through a provider. A `payout` has its own `provider_ref`. |
| `reason` | The event's |

On every line: `kind`, `description`, `amount`, `accounting_code`, `period_start`, `period_end` (the first day after it) and `invoice_number`, the invoice that part of a payment went to. The lines of an `invoice`, an `imported_invoice`, a `void` and an `import_undone` also have `quantity`, `unit_amount`, `list_amount`, `discount_amount`, `waived_amount` and `discounts`, a list of names. For tax there are `tax_name`, `tax_percent`, `taxable_amount` and `zero_tax_reason`. Amounts are whole numbers, days are ISO text, and `quantity` is text. What does not apply is empty, or `None` for an amount.

- `amount = list_amount - discount_amount - waived_amount`. A discount stays on the line it reduces. It is never a line of its own.
- **A part month.** `list_amount` is the price of the line. For 22 of 31 days at 9900, `quantity` is 1, `unit_amount` 9900 and `list_amount` 7026. When `list_amount` is not `quantity x unit_amount` (without the signs, on a void), a connector sends the amount alone. Sent with quantity and price, the books would show a full month.
- Shipping is a line of kind `shipping`. When it became free, `waived_amount` is its price and `amount` is 0.
- **Tax** is never in the amount of an ordinary line. Each `tax_name` and `tax_percent` on the bill is a line of its own at the end, of kind `tax`, such as "Sales tax 8.25%". Its `amount` is the tax and its `taxable_amount` what that was taken from. On a credit note `taxable_amount` is empty, because only the tax it gives back is stored. An ordinary line without tax says why in [`zero_tax_reason`](calls.md#where-a-line-is-taxed).
- A tax line has no quantity, price, period or accounting code. The tax account is chosen on the connection, later (#14839).
- A credit can be for a part of a line, so its lines have no quantity and no prices.
- A void turns `quantity` and every amount but `unit_amount`. The invoice's own document stays, so nothing disappears from the books.
- Goodwill has its own kinds and is never money received.
- The lines of a payment have the kinds `applied` and `credit`, those of a return and its reversal `returned`, and those of a refund `refunded`. None has an accounting code. Money that moves later does not change the document, also when a dispute takes it and gives it back.
- What went back, or came again after that, has the payment's own document in `corrects`.
- **A payout** has a line for each kind of money in it: `payment`, `refund`, `return` (taken by banks, and given back) and `other`. Those are before fees. The line `fee` is every fee in it, below zero. Together they are what reached the bank. A bank debit that failed is in `payment` twice, once each way, and only its fees are left. Which payments are in it is on the [payout](records.md#money-that-goes-back) itself.
- A payout becomes a document once it is `paid` and [all of it is known](providers.md#the-daily-check). One that fails after that is corrected by hand.

## Accounting codes

`accounting_code` on an invoice line is free text that says where the business books it. Billing does not check it, and customers never see it. It comes from:

- the `accounting_code` of the [plan](records.md#what-is-sold), for a subscription line, also when a period is billed again
- the shipping option, for the shipping line
- the waiting charge that became the line
- the line itself, when you send one with the invoice, with `add_line` or from [your own line source](calls.md#your-own-lines)

A line keeps the code it was made with. Changing a plan or a shipping option changes new drafts only. After issue a code cannot be added or changed. Filling in a missing one is later, #14839.

A document whose lines have no code goes out all the same, with an empty one. `GET /api/billing/accounting/missing` lists those lines, so staff can correct the plan or the shipping option they came from. Tax is not in that list, and neither is an imported invoice, which is booked already. A credit note for one still takes the code of its line, so send one with the import when you have it.

## The spreadsheet

```python
from mojo.apps.billing.services.accounting import export

text = export.export(issuer, "live", "2026-12-01", "2026-12-31")
rows = export.totals(issuer, "live", "2026-12-01", "2026-12-31")
```

`export` gives the file, one row for each line of each document. `totals` gives what it must add up to: `kind`, `currency`, `count` and `total_amount`. It adds up the invoices, credit notes, payments and payouts themselves, and for a part that went back the amount on its event, not the documents. So it checks the file. The columns and the REST endpoints are in the [REST API](../../web_developer/billing/README.md#accounting).

- Both days are included, and it can cover at most 366 days. A document belongs to the day it was entered (`recorded_on`), in the issuer's time zone. So a payment typed in late is in the next file, once, and no file that was already sent changes.
- After an issuer's `timezone` changes, its days begin at another moment, and a document from around midnight could be in no file, or in two. So start the next file one day earlier, and leave out every `reference` that the last file already had.
- One file has one issuer and one mode.
- A document whose lines do not add up to billing's own total gives an error and no file.

## A connection

**AccountingConnection** is an issuer's books in one accounting system, for `live` or for `test` documents. Staff with `configure_billing` make one with `POST /api/billing/accounting`.

- Documents entered on or after `starts_on` are sent, also those from before the connection was made. Moving `starts_on` to an earlier day sends the older ones too.
- Switched off, nothing is sent. Switched on again, it goes on where it was, and sends nothing twice.
- A job sends what waits every 15 minutes, for each active connection. The request that made the bill never does.

The only `kind` today is `fake`, for test documents, and only where `BILLING_ALLOW_FAKE_PROVIDER` is on. To try it, with an `issuer` that has sent a test invoice:

```python
import datetime

from mojo.apps.billing.models import AccountingConnection
from mojo.apps.billing.services.accounting import fake, queue

row = AccountingConnection.objects.create(
    issuer=issuer, kind="fake", mode="test", starts_on=datetime.date(2026, 12, 1))
queue.run(row)                                  # the job does this
fake.Books(row.pk).documents()                  # what arrived
```

### How a document is sent once

**AccountingLink** is one document at one connection. A document waits until its link says `sent`. That is worked out each time, not stored, so nothing can be left out.

1. Documents go oldest first, at most 200 in a run. When one cannot go, that customer's later ones wait behind it, because a credit note cannot arrive before its invoice. Other customers go on. A payout that cannot go holds later payouts only, and no customer's document holds a payout.
2. The link is saved as `unknown` before the accounting system is called. A second run finds it and leaves the document alone.
3. The answer makes it `sent`, with the `remote_ref`, or `failed`, with the reason in `error`.
4. Without an answer it stays `unknown` and the run ends. After ten minutes a run looks for our `reference` there first, and sends the document only when it is not there.
5. A `failed` one waits for a person. The action `retry` lets it go again, in the same careful way.

### An imported invoice

An invoice that was [sent elsewhere first](calls.md#an-invoice-that-was-sent-elsewhere) is in the books already. So its document, `imported_invoice`, is never sent. `send` refuses it.

- The queue asks the connector for the invoice there with the same number and the same total. That is its `match`. It makes and changes nothing.
- When it is found, the link is `sent` and `remote_ref` is that invoice. Later payments and credit notes [get it](#what-a-document-is-about) from the queue.
- When there is none, or its total is another, the link is `failed` and says so. Only a payment or a credit note for that invoice waits, and what the customer has after that. Correct the invoice in the accounting system and `retry`, or undo the import and bring in the right one.
- `starts_on` does not count for it, because nothing is sent. A payment made after that day needs the invoice also when the import is older.
- An import that was undone is not looked up, and the accounting system hears nothing of it. A payment on it that was not sent yet goes there as the customer's credit.
- The spreadsheet calls nobody. It has the invoice under its own `kind`, so whoever books it can leave it out, and an `import_undone` when that was a mistake.

### What a document is about

A credit note, a void or a returned payment is about a record that is there already, and so is a payment for an invoice. Before it sends one, the queue adds the `remote_ref` of that record's link:

| Field | What it is there |
|---|---|
| `corrects_ref` | The record of the document in `corrects` |
| `invoice_ref`, on a line of kind `applied` | The invoice that this part of the payment went to |

Both are empty when that document never went to this connection, for example because it is from before `starts_on`. Always use these. An imported invoice does not have our `reference` there, so nothing else leads to it.

One connection shows in `queue` how many are `waiting` (never tried), `unknown` and `failed`.

### Test and live never mix

An account and a connection each have one `mode` that never changes, and a connection reads only the documents of its own. `send` checks it again on every document. The fake takes no live ones, and it is the only connector, so nothing live can be sent anywhere yet.

### Adding a connector

Write a class in `services/accounting/`, and add it to `CONNECTORS` there. `accounting.connect(row)` is the only way billing reaches it.

```python
class MyBooks(AccountingConnector):
    def _send(self, document): ...              # make the record, return its reference there
    def find(self, reference): ...              # the reference of the record with ours, or None
    def _match(self, document): ...             # the invoice there with this number and total
```

- The base class has `send`. It refuses a document of the other mode, one whose lines do not add up, and a call inside a database transaction. Then it calls `_send`. The spreadsheet calls no one, so it sets `calls_out = False` and also works inside a transaction.
- `match` is for an [imported invoice](#an-imported-invoice). `_match` refuses when no invoice there has its `number`, or when that one has another total.
- The same `reference` must never make a second record.
- Raise `AccountingRefused(message)` for a definite no, and `AccountingUnavailable` when nobody can tell. Turn every other error into one of the two. An error of another kind stops the run at that document each time.

`tests/test_billing/_accounting_suite.py` has the checks that every connector must pass. The fake and the spreadsheet both do. `tests/test_billing/accounting.py` shows how to run them with a driver of your own.

## QuickBooks

Later, #14839. Each business connects its own QuickBooks Online company. These rules hold for it, and the built parts already follow those that apply:

1. Every issued invoice is sent, with our number and one line per invoice line. An [imported](#an-imported-invoice) one is found there by its number and never sent. The customer it has there is the one that the account's later documents go to.
2. Sync adds records. A correction is a new credit note or reversing entry, never an edit or deletion.
3. Card and bank payments through a provider go to a clearing account. Each `payout` document becomes one deposit: payments, less refunds, disputes and fees. The fees of a bank debit that failed, and a refund that failed and came back, are in it too. The clearing account should return to zero. A payment that came through a provider has a `provider_ref`.
4. Money that a bank takes back posts its cash side the day it leaves, not when a dispute is lost: out of clearing and back onto the customer's unpaid invoice. Writing off the debt is always a person's decision.
5. Voiding an invoice already sent posts a reversing credit. An invoice with a credit note cannot be voided.
6. Manual checks and wires go to undeposited funds unless staff choose an account. Goodwill is not money and goes to no bank or clearing account.
7. Nothing dated on or before `closed_through` is changed. A late correction is dated in the first open month and noted.
8. Failures wait in a list for staff. Billing never stops because accounting is down.
9. A timeout is `unknown`. After ten minutes we look the record up by our reference before sending again.
10. Tax is copied from the invoice. QuickBooks must not calculate it again. If a company's setup cannot accept that, `tax_mode` posts tax as its own line to the tax payable account.
11. When a company is connected, QuickBooks is asked whether it is a sandbox. When that does not fit the connection's `mode`, it is refused.

It also adds filling in a missing code on an issued invoice, and holding an invoice until its codes are there. The two come together, and only the lines of `invoice`, `void` and `credit_note` documents count, because a payment never has a code. An import is never held for one.

## Annual income

Later, #14840. A yearly invoice is paid ahead. A business can count that income in two ways:

- `at_issue`: all of it when the invoice is issued. This is the default, and nothing is deferred. It is what the documents show today, each line with the days it covers.
- `over_period`: spread over the days it covers.

A business chooses for itself, or for one plan. The choice is kept on each line at issue, so a later change affects new invoices only.

With `over_period`:

- The net amount goes to deferred income at issue. Tax never does.
- At each month end, `release = net x days so far / total days, rounded - already released`. The last month takes the remainder. See [example 20](pricing.md#worked-examples).
- A credit note first reduces income not yet earned, then reverses earned income in the first open month.
- An early end without a credit releases the rest in the month the service ends.
- A line without a period, such as a setup fee, is always earned at issue.
- A returned payment does not change the release. An unpaid invoice is a bad debt question, not an income question.

## Defaults a business can change

Billing works with these defaults from the first day. Every business may want something else, and sets its own. A change applies to invoices issued after it. An issued invoice keeps what it had.

| Topic | Default | Where it is changed |
|---|---|---|
| Which business invoices a customer | The `issuer` the project gives the account when it makes it | Chosen once per account. For another business, make another account. |
| Who works out the tax | Nobody. No tax is added. | `tax_provider` on the issuer |
| Where tax is collected, and at which rate | Nowhere | With `fixed`, the issuer's `tax_rates`. With a tax service, where the business is registered there. |
| What is taxable | What the rates or the tax service say of its `tax_category` | `tax_category` on the plan, the waiting charge, the line and the shipping option, and `default_tax_category` on the issuer |
| Who pays no tax | Nobody | The account's [tax exemptions](records.md#who-is-billing-and-who-pays) |
| VAT and other tax numbers | None shown | `tax_ids` on the issuer, and `tax_number` on the account |
| Where goods are sent from, for the tax | The head office at the tax service | `ships_from` on the issuer |
| What a bill says when the customer accounts for the tax | "Reverse charge: the customer accounts for the tax." | `reverse_charge_note` on the issuer |
| Tax in a second currency | Not printed | `tax_exchange_rates` on the issuer |
| What an invoice must say | Names, addresses, dates, number and lines | The issuer's `footer` |
| When annual income counts | `at_issue` | `over_period`, for the business or one plan (#14840) |
| How `over_period` is shared out | By exact days | Fixed rule |
| Deferred income when a customer leaves early without a credit | The rest counts in the last month | Fixed rule. Staff can credit the unused days. |
| Setup fees | At issue | Fixed rule |
| Companies in QuickBooks | Each issuer has its own | Fixed rule: one connection per issuer |
| What is sent | Every invoice, not a daily summary | Fixed rule |
| Income, deferred, fee, clearing and tax accounts | None. Nothing is sent until they are chosen. | The accounts on the connection (#14839) |
| Provider fees and dispute fees | An expense of their own, in one fee account | The fee account on the connection (#14839) |
| Goodwill credit | Not sent until it has an account. Then it is a sales allowance. | The accounts on the connection (#14839) |
| Where a line is booked | No code. The document goes with an empty one, and staff see the line in a list. | `accounting_code` on the plan, the shipping option, the waiting charge or the line |
| Invoices from before the connection | Not sent | `starts_on`, the first day on the connection. Give new invoices their own `invoice_prefix` on the issuer. One that is still owed can be [imported](calls.md#an-invoice-that-was-sent-elsewhere). |
| Closing the books | Monthly. A late change goes to the first open month. | `closed_through` on the connection (#14839) |
| Currencies | One that the company does not use is refused | Fixed rule |
| Bad debts and lost disputes | The invoice is open again, the cash side is sent, and staff see it in a list. Nothing is written off by itself. | Staff write it off, invoice by invoice |
