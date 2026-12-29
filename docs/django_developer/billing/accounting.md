# Billing and accounting

> The documents, the spreadsheet, the queue, a fake connector and a [QuickBooks Online](#quickbooks) connector are built. QuickBooks takes test documents only, and has not been tried with a real company yet. Parts marked **Later** name their task. See [README.md](README.md).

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
- **A part month.** `list_amount` is the price of the line. For 22 of 31 days at 9900, `quantity` is 1, `unit_amount` 9900 and `list_amount` 7026. When `amount` is not `quantity x unit_amount` (without the signs, on a void), a connector sends the amount alone. Sent with quantity and price, the books would show a full month, or no discount.
- Shipping is a line of kind `shipping`. When it became free, `waived_amount` is its price and `amount` is 0.
- **Tax** is never in the amount of an ordinary line. Each `tax_name` and `tax_percent` on the bill is a line of its own at the end, of kind `tax`, such as "Sales tax 8.25%". Its `amount` is the tax and its `taxable_amount` what that was taken from. On a credit note `taxable_amount` is empty, because only the tax it gives back is stored. An ordinary line without tax says why in [`zero_tax_reason`](calls.md#where-a-line-is-taxed).
- A tax line has no quantity, price, period or accounting code. Where tax is booked is chosen on the connection.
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

A line keeps the code it was made with. Changing a plan or a shipping option changes new drafts only. After issue a code cannot be added or changed. Filling in a missing one is later, with no task yet.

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
- `posts_to` holds the accounts and products there that staff chose. `GET /api/billing/accounting/choices` lists what each may be. Which names there are depends on the `kind`.
- Staff hear of what waits for them, in one incident a day for each business: `billing:accounting_stopped` when nothing can go until somebody did something, `billing:accounting_failed` when documents were refused, and `billing:accounting_stuck` when there was no answer for 3 days. What waits behind a refused document does not count for that.

`kind` is [`quickbooks`](#quickbooks), or `fake` for tests, and only where `BILLING_ALLOW_FAKE_PROVIDER` is on. To try the fake, with an `issuer` that has sent a test invoice:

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

1. [Imported invoices](#an-imported-invoice) are looked up first. The rest go oldest first. At most 200 go in a run. When one cannot go, that customer's later ones wait behind it, because a credit note cannot arrive before its invoice. Other customers go on. A payout that cannot go holds later payouts only, and no customer's document holds a payout.
2. The link is saved as `unknown` before the accounting system is called. A second run finds it and leaves the document alone.
3. The answer makes it `sent`, with the `remote_ref`, or `failed`, with the reason in `error`.
4. Without an answer it stays `unknown` and the run ends. After ten minutes a run looks for our `reference` there first, and sends the document only when it is not there.
5. A `failed` one waits for a person. `error` says why.

What a person can do about a `failed` one, each an action on the link:

| Action | What it does |
|---|---|
| `retry` | Lets it go again, in the same careful way. For after something was corrected there. |
| `retry_all` | The same for every failed document of the connection. |
| `set_customer` with `name` | Says which customer there this account is, by the exact name. All failed documents of the account go again. |
| `booked` with `remote_ref` | Somebody entered it there by hand, so what waits behind it can go. `remote_ref` is its ID there, and optional. This is not the invoice number. QuickBooks shows it in the address of the record's page, as `txnId`. With the ID of an invoice, billing also learns which customer the account is, and later payments are linked to that invoice. It must have our number there. When it has another one, use `booked` without an ID, and `set_customer` for the customer. |

`set_customer` and `booked` write an [event](calls.md#events-for-projects).

**AccountingCustomer** keeps what the accounting system calls an account, for each connection. Two accounts are never one customer there.

### An imported invoice

An invoice that was [sent elsewhere first](calls.md#an-invoice-that-was-sent-elsewhere) is in the books already. So its document, `imported_invoice`, is never sent. `send` refuses it.

- The queue asks the connector for the invoice there with the same number and the same total. That is its `match`. It makes and changes nothing.
- When it is found, the link is `sent` and `remote_ref` is that invoice. Later payments and credit notes [get it](#what-a-document-is-about) from the queue.
- When there is none, or its total is another, the link is `failed` and says so. Only a payment or a credit note for that invoice waits, and what the customer has after that. Correct the invoice in the accounting system and `retry`, or undo the import and bring in the right one.
- The customer it has there is the one that the account's later documents go to.
- Until billing knows which customer the account is there, all its other documents wait too, or they would make a second customer. They go once the invoice is found, or after `set_customer` or `booked`. This is so for an accounting system that keeps customers, such as QuickBooks.
- `starts_on` does not count for it, because nothing is sent. A payment made after that day needs the invoice also when the import is older.
- An import that was undone is not looked up, and the accounting system hears nothing of it. A payment on it that was not sent yet goes there as the customer's credit. Which customer the account is there is forgotten too, unless something else of the account was sent.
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

An account and a connection each have one `mode` that never changes, and a connection reads only the documents of its own. `send` checks it again on every document. A connector also says in `modes` which ones it takes. The fake and QuickBooks both take test documents only, so nothing live can be sent anywhere yet. A live connection also stops where [live money is switched off](providers.md#turn-it-on).

### Adding a connector

Write a class in `services/accounting/`, and add it to `CONNECTORS` there. `accounting.connect(row)` is the only way billing reaches it.

```python
class MyBooks(AccountingConnector):
    def _send(self, document): ...              # make the record, return its reference there
    def find(self, document): ...               # the reference of the record with ours, or None
    def _match(self, document): ...             # the invoice there with this number and total
```

- The base class has `send`. It refuses a document of the other mode, one whose lines do not add up, and a call inside a database transaction. Then it calls `_send`. The spreadsheet calls no one, so it sets `calls_out = False` and also works inside a transaction.
- `match` is for an [imported invoice](#an-imported-invoice). `_match` refuses when no invoice there has its `number`, or when that one has another total.
- The same `reference` must never make a second record. `document.attempt` counts how often a person let it go again, for a system that repeats its old answer to the same call.
- `open` is called before each run. It raises when nothing can be sent at all, so that no document is marked for it. `missing` lists what staff still have to do, without calling anyone.
- When staff choose accounts or products there, `posts_to` names them and `choices` lists what each may be. `customer_named` is for `set_customer`.
- `makes_customers` is `True` when it makes a customer for each account. `customer_of` gives the customer that an invoice there is on, for `booked`, and refuses one with another number.
- `modes` is `("test",)` unless you say otherwise. With `needs_sign_in` a new connection starts switched off. Switching it on calls `open`, so `open` must raise while anything is `missing`. The `connect` action knows only QuickBooks today.
- `self.row` is the connection. `self.transport` is for tests, and is called like `requests.request`.
- Raise `AccountingRefused(message)` for a definite no, and `AccountingUnavailable` when nobody can tell. Turn every other error into one of the two. An error of another kind stops the run at that document each time.

`tests/test_billing/_accounting_suite.py` has the checks that every connector must pass. The fake, the spreadsheet and QuickBooks do. `tests/test_billing/accounting.py` shows how to run them with a driver of your own.

## QuickBooks

Each business connects its own QuickBooks Online company. `quickbooks.py` makes the records, `quickbooks_sign_in.py` keeps the connection signed in, and `quickbooks_api.py` is the only file that talks to Intuit.

**Test documents only, for now.** They go to a sandbox company. Some behavior is only read in Intuit's documents and must be seen in a sandbox first. `tests/test_billing/_quickbooks_stand_in.py` lists it at the top. An accountant should look at the records there before live is opened. US companies only, and one currency: the company's own.

### Set it up

1. At [developer.intuit.com](https://developer.intuit.com), make an app for QuickBooks Online with the accounting scope. Its development keys are for sandbox companies.
2. Add the address `<BASE_URL>/api/billing/accounting/callback` to the app's redirect addresses, letter for letter. For development it may be `http://localhost:<port>/...`.
3. Put the two keys in the settings file:

| Setting | Purpose |
|---|---|
| `BILLING_QUICKBOOKS_TEST_CLIENT_ID`, `BILLING_QUICKBOOKS_TEST_CLIENT_SECRET` | The app's development keys, for `test` connections |
| `BILLING_QUICKBOOKS_CLIENT_ID`, `BILLING_QUICKBOOKS_CLIENT_SECRET` | Its production keys, for `live` ones. Not used yet. |

4. Set `BASE_URL`, and cover the billing path in `MOJO_SENSITIVE_BODY_PATHS`. Without either nobody can connect.

### Connect a company

1. Staff with `configure_billing` make a connection of kind `quickbooks`. It starts switched off.
2. The action `connect` with a `return_url` gives the address where somebody signs in at Intuit and picks the company. It works once, for an hour. The person with the QuickBooks login may be somebody else. `return_url` must be one of the issuer's `return_origins`.
3. Intuit sends them to our callback, which trusts only the one-time state. It keeps the tokens and the company's name, and sends them on to `return_url` with `accounting` added:

| `accounting` | What happened |
|---|---|
| `connected` | Signed in. Show the company's name, so that staff see it is the right one. |
| `declined` | They said no at Intuit |
| `other_company` | The connection already sent something to another company, or this company belongs to another connection |
| `not_supported` | The company is not in the US, or this server cannot use it |
| `failed` | Intuit did not accept it, or gave no answer. Start again. |

4. Staff choose where things are booked, in `posts_to`. All of it is needed:

| Name | What is booked there | May be |
|---|---|---|
| `receivable` | What customers owe | Accounts receivable |
| `clearing` | Card and bank payments, until the payout arrives. An account of its own, not `bank` or `manual`. | Bank or other current asset |
| `bank` | Payouts of the provider | Bank |
| `manual` | Checks and wires that staff recorded | Bank or other current asset |
| `fees` | Fees of the provider and of disputes | Expense, other expense or cost of goods sold |
| `goodwill` | Credit that nobody paid for | Income, expense or other expense |
| `tax_item` | The product for tax lines. It should book to the tax payable account. | Service or non-inventory product |
| `other_item` | The product for lines without an accounting code | Service or non-inventory product |

5. In QuickBooks, turn on custom transaction numbers. Otherwise it would replace our invoice numbers.
6. Switch the connection on. That is refused while something is missing, and says what.

On the first day the clearing account starts with what the provider still holds from before `starts_on`. Somebody enters that amount in QuickBooks by hand. Otherwise the first payout leaves the account below zero.

Signing in again to the same company only changes the tokens. Another company is possible while nothing was sent. Then `posts_to` is empty again and the connection is off.

**Staying signed in.** An access token lasts an hour. Before a call, billing asks for a new one when it has less than five minutes left. The row stays locked while it does, because two such requests at once can end the sign-in. Both tokens are stored encrypted, and no graph shows them. When Intuit says that the sign-in is over, the tokens are removed and staff are told to connect again. No answer, or a wrong app key, removes nothing.

### What each document becomes

| Document | In QuickBooks |
|---|---|
| `invoice` | Invoice with our number, one line for each line |
| `void`, `credit_note` | Credit memo, with the lines above zero. That of a void has the number `VOID <invoice>`. |
| `payment` | Payment of the whole amount, into `clearing` when it came through a provider, else into `manual`. Linked to the invoices it paid. The rest is the customer's credit. |
| `payment_return`, `refund`, `goodwill`, and what undoes them | Journal entry between `receivable`, with the customer, and `clearing`, `manual` or `goodwill` |
| `payout` | One journal entry: the total to `bank`, the fees to `fees`, everything else out of `clearing` |
| `imported_invoice` | Nothing. The invoice there is [looked up](#an-imported-invoice). |

- **Every record has our whole `reference` in its private note**, with our numbers, the PO number, the project and the provider's reference. Not the reason: that stays in billing. Do not remove the reference. It is how a record is found again.
- **Sync adds records.** A correction is a new record, never an edit or a deletion. A credit memo is not matched to its invoice, so both stay open side by side until somebody matches them, or QuickBooks does when it is set to apply credits by itself. The customer's balance is right all the time.
- **Money that went back** is a new open entry. The old invoice stays paid.
- **Tax is copied, never calculated.** Each tax line of the bill is a line on `tax_item`, and every line says that QuickBooks adds no tax. So QuickBooks' own sales tax report stays empty. File from the [tax service](calls.md#tax) or from billing.
- **Quantity and price** go along only when they give the exact amount. Otherwise the line says in words how its amount was made.
- **Links are careful.** A payment is linked to no more than is still open there, and not to an invoice that somebody deleted or moved to another customer. The money still arrives whole.
- **A payment that is there already.** The document is `failed` when the invoice has a payment there that billing did not send, and that one has the same total or leaves less open than was paid. Most likely somebody entered the same payment in both places. If so, use `booked` with the ID in `error`. If it is another one, enter this one there by hand and then use `booked`. Billing can only see this when the payment there is linked to the invoice. So enter each payment in one place only.
- **The total is checked** after each record is made. When QuickBooks made another total, the document is `failed` and says which record to correct or delete there. Then `retry`.
- **Closed months.** The closing date is read from QuickBooks before each run. A document from before it is dated on the first open day, and the note has its real date.
- **Customers.** A new account becomes a new customer with the account's name, and no email address, so nothing can be mailed from there. When the name is taken by another account of billing, a supplier or an inactive customer, a part of the account's `uuid` is added. A customer that billing does not know is used only when the email address is the same too. Otherwise the document waits for `set_customer`.
- **Products.** An `accounting_code` is the exact name of a service or non-inventory product there. Billing makes none. A code without a product waits. Make the product, then `retry_all`.
- **A number that is taken** by a record which billing did not send is refused, and `error` has the ID of that record. When it is the same bill, use `booked` with that ID.
- An invoice number of more than 21 characters does not fit. Keep `invoice_prefix` short enough.
- Letters that a US company does not take become a question mark.
- Billing never stops because QuickBooks is down.

Later, with no task yet: live companies, disconnecting, and filling in a missing code on an issued invoice.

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
| Fee, clearing, bank and tax accounts | None. Nothing is sent until they are chosen. | `posts_to` on the connection |
| Provider fees and dispute fees | An expense of their own, in one fee account | `fees` in `posts_to` |
| Goodwill credit | An income or expense account of its own, never money received | `goodwill` in `posts_to` |
| Where a line is booked | No code. The document goes with an empty one, and staff see the line in a list. In QuickBooks it is booked on one chosen product. | `accounting_code` on the plan, the shipping option, the waiting charge or the line |
| Invoices from before the connection | Not sent | `starts_on`, the first day on the connection. Give new invoices their own `invoice_prefix` on the issuer. One that is still owed can be [imported](calls.md#an-invoice-that-was-sent-elsewhere). |
| Closing the books | Monthly. A late change goes to the first open month. | The closing date in QuickBooks |
| Currencies | One that the company does not use is refused | Fixed rule |
| Bad debts and lost disputes | The invoice is open again, the cash side is sent, and staff see it in a list. Nothing is written off by itself. | Staff write it off, invoice by invoice |
