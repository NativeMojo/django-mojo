# Billing and accounting

> Design contract. Not built yet (#14838). See [README.md](README.md).

QuickBooks Online is the first connection. A spreadsheet export carries the same facts for anyone without it. Each business connects its own QuickBooks company.

## Sync rules

1. Every issued invoice is sent, with our number and one line per invoice line.
2. Sync adds records. A correction is a new credit note or reversing entry, never an edit or deletion.
3. Card and bank payments through a provider go to a clearing account. Each payout becomes one deposit: payments, less refunds, disputes and fees. The clearing account should return to zero. A payment that came through a provider has an `attempt`.
4. A lost dispute always posts its cash side: out of clearing and back onto the customer's unpaid invoice. Only writing off the debt is left to the firm.
5. Voiding an invoice already sent posts a reversing credit. An invoice with a credit note cannot be voided.
6. Manual checks and wires go to undeposited funds unless staff choose an account. A payment with `method_kind` `goodwill` is not money and goes to no bank or clearing account. See question 14.
7. Nothing dated on or before `closed_through` is changed. A late correction is dated in the first open month and noted.
8. Failures wait in a list for staff. Billing never stops because accounting is down.
9. A timeout is `unknown`. We look the record up by our reference before sending again.
10. Tax is copied from the invoice. QuickBooks must not calculate it again. If a company's setup cannot accept that, `tax_mode` posts tax as its own line to the tax payable account.

## Annual income

Each business chooses `at_issue` or `over_period`. The choice, accounts and service dates are frozen on the invoice line, so later changes affect new invoices only.

With `over_period`:

- The net amount goes to deferred income at issue. Tax never does.
- At each month end, `release = net x days so far / total days, rounded - already released`. The last month takes the remainder. See [example 20](pricing.md#worked-examples).
- A credit note first reduces income not yet earned, then reverses earned income in the first open month.
- An early end without a credit releases the rest in the month the service ends.
- A returned payment does not change the release. An unpaid invoice is a bad debt question, not an income question.

## Questions for the accounting firm

The system can be built with these defaults. Each one is a setting or can change before the first live sync. None of them is a decision. The questions about annual income (3, 4 and 12) and tax (9) are still open.

| # | Question | Safe default until answered |
|---|---|---|
| 1 | Does each business have its own QuickBooks Online company? | Yes. One connection per issuer. |
| 2 | Should every invoice go across, or a daily summary? | Every invoice |
| 3 | Is annual income recognized over the year or at once? | `at_issue`, nothing deferred, until the firm chooses |
| 4 | If over the year, by exact days or equal twelfths? | Exact days |
| 5 | Which income, deferred, fee, clearing and tax accounts apply? | Nothing syncs until they are mapped |
| 6 | Are MojoWare invoices already in QuickBooks, and with what numbers? | Do not send old invoices. Start from an agreed date with a new prefix. |
| 7 | How often are books closed? | Monthly. Late changes go to the first open month. |
| 8 | Are provider fees and dispute fees separate expenses? | Yes, one fee account |
| 9 | Is UK VAT filed from QuickBooks? | Assume yes. UK sync stays off until VAT codes are mapped. |
| 10 | Do any companies use more than one currency? | No. Refuse to sync a currency the company does not use. |
| 11 | How are setup fees recognized? | At issue |
| 12 | What happens to deferred income when a customer leaves early without a credit? | Release the rest in the ending month |
| 13 | How are bad debts and lost disputes recorded? | Reopen the invoice, post the cash side, and list it for the firm. Never write off a debt automatically. |
| 14 | How is goodwill credit recorded? | Post it as a sales allowance only once an account is mapped |
