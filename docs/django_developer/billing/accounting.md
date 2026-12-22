# Billing and accounting

> Design contract. The sync is not built yet (#14838). What it needs from an invoice is there: a subscription line says which days it covers, in `period_start` and `period_end`. See [README.md](README.md).

QuickBooks Online is the first connection. A spreadsheet export carries the same facts for anyone without it. Each business connects its own QuickBooks company.

## Sync rules

1. Every issued invoice is sent, with our number and one line per invoice line.
2. Sync adds records. A correction is a new credit note or reversing entry, never an edit or deletion.
3. Card and bank payments through a provider go to a clearing account. Each payout becomes one deposit: payments, less refunds, disputes and fees. The clearing account should return to zero. A payment that came through a provider has an `attempt`.
4. A lost dispute always posts its cash side: out of clearing and back onto the customer's unpaid invoice. Writing off the debt is always a person's decision.
5. Voiding an invoice already sent posts a reversing credit. An invoice with a credit note cannot be voided.
6. Manual checks and wires go to undeposited funds unless staff choose an account. A payment with `method_kind` `goodwill` is not money and goes to no bank or clearing account.
7. Nothing dated on or before `closed_through` is changed. A late correction is dated in the first open month and noted.
8. Failures wait in a list for staff. Billing never stops because accounting is down.
9. A timeout is `unknown`. We look the record up by our reference before sending again.
10. Tax is copied from the invoice. QuickBooks must not calculate it again. If a company's setup cannot accept that, `tax_mode` posts tax as its own line to the tax payable account.

## Annual income

Later, #14840. A yearly invoice is paid ahead. A business can count that income in two ways:

- `at_issue`: all of it when the invoice is issued. This is the default, and nothing is deferred.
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
| Where tax is collected | Where the business is registered with its tax provider | At that provider (#14832) |
| What is taxable | What the tax provider decides for the `tax_category` | `tax_category` on the plan, the line and the shipping option. Used from #14832 on. |
| VAT and other tax numbers | None shown | The issuer's own tax numbers, `tax_ids` (#14832) |
| What an invoice must say | Names, addresses, dates, number and lines | The issuer's `footer` (#14836) |
| When annual income counts | `at_issue` | `over_period`, for the business or one plan (#14840) |
| How `over_period` is shared out | By exact days | Fixed rule |
| Deferred income when a customer leaves early without a credit | The rest counts in the last month | Fixed rule. Staff can credit the unused days. |
| Setup fees | At issue | Fixed rule |
| Companies in QuickBooks | Each issuer has its own | Fixed rule: one connection per issuer |
| What is sent | Every invoice, not a daily summary | Fixed rule |
| Income, deferred, fee, clearing and tax accounts | None. Nothing is sent until they are chosen. | The accounts on the connection (#14839) |
| Provider fees and dispute fees | An expense of their own, in one fee account | The fee account on the connection (#14839) |
| Goodwill credit | Not sent until it has an account. Then it is a sales allowance. | The accounts on the connection (#14839) |
| Invoices from before the connection | Not sent | The first day on the connection (#14838). Give new invoices their own `invoice_prefix` on the issuer. |
| Closing the books | Monthly. A late change goes to the first open month. | `closed_through` on the connection (#14839) |
| Currencies | One that the company does not use is refused | Fixed rule |
| Bad debts and lost disputes | The invoice is open again, the cash side is sent, and staff see it in a list. Nothing is written off by itself. | Staff write it off, invoice by invoice |
