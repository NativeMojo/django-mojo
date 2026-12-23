# Billing pricing rules

> Parts marked **Later** are a design contract. The number is the maestro task that adds them. Everything else is built. `services/pricing.py` can already work out plan changes, credits for an early downgrade and monthly income, but nothing uses it for them yet. See [README.md](README.md).

Every amount is a whole number of the currency's smallest unit (cents for USD). No floats anywhere. One invoice has one currency.

## Order of work

`lines -> percent discounts -> fixed discounts -> free-shipping test -> shipping discounts -> tax -> total -> account credit -> amount due`

1. **Line amount** = quantity x unit amount. Quantity allows four decimal places. Halves round up. Sell very small units in packs, for example "per 1,000 checks". A subscription line for a [part period](#part-periods) is the share for the days used.
2. **Percent discounts** covering a line are added together, capped at 100%, and applied once to the original line amount.
3. **Fixed discounts** follow in the order they are listed on the invoice: the account's own first, oldest first, then those given to this invoice. Each is shared across what remains on the lines it covers.
4. **Shipping** is priced last. A free-shipping threshold is tested against `item` lines after discounts. Reaching it is enough. If shipping is still charged, shipping discounts apply to it now.
5. **Tax** is added to each line's net amount, shipping included. How it is worked out is in [Tax](#tax).
6. **Total** = all net amounts + all tax.
7. **Account credit** pays part of the total. It does not change the total or the tax.

Listed prices do not include tax. Tax-inclusive prices are out of scope for the first version.

## Discounts

- A discount covers items and subscriptions by default. Manual charges are covered only when chosen.
- A shipping discount covers shipping and nothing else. Mixing shipping with other kinds in one discount is refused, so no part of a discount is lost on shipping that turns out to be free.
- A discount for one subscription covers every line of it whose period **starts** inside the discount's dates. So half off until January 31 halves a part of January, and not the February that is billed beside it. It is always a percentage, and works together with the other percent discounts.
- A discount is not an agreed price. For a customer who pays 89.00 in place of 99.00, set the subscription's `custom_unit_amount`.
- A share is `amount * line / total of covered lines`. Odd cents go to the largest remainder, then to the earliest line.
- A line never goes below zero. Any unused part of a fixed discount lapses.
- A staff member who takes something off a draft by hand adds a one-invoice discount, a percent or a fixed amount. It is never stored as a negative line, because a negative line has no correct tax.
- When several percent discounts cover a line, each one's reported share is split from the combined amount by its percentage, using the same odd-cent rule.
- Every line keeps its combined discount and each discount's share. A draft is priced again on each change. Issuing does not price it again, so what staff saw is what is sent.

## Shipping

A shipping option has a `rule`, a base `amount` and a `unit_amount`:

| `rule` | Price |
|---|---|
| `flat` | `amount` |
| `quantity` | `amount` + the quantity of all `item` lines x `unit_amount` |
| `weight` | `amount` + the weight sent with the invoice x `unit_amount` |
| `quoted` | The amount sent with the invoice |

- `free_over_amount` works with every rule. The price stays on the line as `list_amount`, and `waived_amount` shows what became free.
- The weight allows four decimal places and has no unit here. The issuer decides whether it means kilograms or pounds.

## Tax

Each business chooses who works its tax out: nobody, its own rates, or a tax service. See [calls.md](calls.md#tax). Whoever it is, these rules hold:

- Tax is taken from what is left of a line after its discounts.
- The lines that go to one place are worked out together. Goods and shipping follow the delivery address, and services the customer's own.
- **One rounding for each rate.** With its own rates, all lines of one place with the same rate are added up first, shipping included, and the tax of that sum is rounded once, halves up. It is then shared out over the lines by amount, with the odd-cent rule above. So the tax of a bill is what anyone gets who works it out from the total. A tax service rounds and shares out in its own way, and billing keeps its figures.
- A line without tax keeps [the reason](calls.md#where-a-line-is-taxed).
- An issued invoice is never worked out again.
- **Giving tax back.** A credit is an amount before tax, and its tax comes on top: `tax * credited so far / line net - tax already given back`. So the rate is the one of the bill, and the last credit takes all tax that is left. A void gives back all of it.

**Example: goods and a service in different places.** A reader for 100.00 and software for 50.00, with 10.00 off, and 15.00 for shipping. The reader goes to a place with 8.25% tax. The customer is in a place that does not tax software.

| | Before tax | Tax |
|---|---|---|
| Reader | 93.33 | 7.70 |
| Shipping | 15.00 | 1.24 |
| Software | 46.67 | 0, because that place does not tax it |
| **Total** | **155.00** | **8.94** |

The customer pays 163.94. The first two lines are one sale for the tax service, and the third is another.

**Example: a credit for part of a line, then for the rest.** On that bill, 31.11 of the reader is credited. That is a third of 93.33, and it gives back 2.57 of the 7.70. The credit note is 33.68. Later the other 62.22 is credited, with the 5.13 that is left: 67.35. Together that is 101.03, all the customer paid for the reader.

## Part periods

Plans are billed ahead, a whole month or year at a time. A period is shorter when a subscription starts or ends inside it.

- A period includes its first day and excludes its last. April is `2027-04-01` to `2027-05-01`.
- Dates use the biller's time zone, not the customer's or the server's.
- A plan with `calendar_month` has periods from the 1st to the 1st. A start on another day gives a part of that month first.
- Any other plan has periods that run from the start date, so only an end can cut one. A start on the 29th to 31st uses the last day of shorter months, then returns to the original day. From January 31: to February 28, March 31, April 30.
- Part charge = `(amount * days * 2 + length) // (length * 2)`, for the whole line and not per seat. `length` is the whole month or year that the part belongs to.
- The price is the one in force on the first day of the period: the subscription's agreed price (`custom_unit_amount`), or else the plan's. A new price never changes a period that has started. An agreed price is shared out over a part month in the same way.
- The line says so: `Kiosk plan: K-1042 (22 of 31 days)`. A whole period has only `Kiosk plan: K-1042`, the plan's name and the subscription's `reference`.
- Ending a subscription gives nothing back for days that were billed. Staff can [credit](records.md#credit-notes) them.

## Plan changes

Later, #14835.

| Change | When it applies | What is charged |
|---|---|---|
| Upgrade, or more seats | Now | One positive line for the price difference over the days left |
| Downgrade, or fewer seats | End of the period | Nothing now |
| Monthly to annual | End of the paid month | Full annual price then |
| Annual to monthly | End of the paid year | Monthly price then |
| Staff force an early downgrade | Now | A credit note, never a negative line |

- Whether a change is an upgrade is decided by price per day before discounts, including seats. Equal price applies at the end of the period.
- The old price is the one in force, including a custom price. A seat change keeps a custom price. A plan change drops it unless staff set a new one.
- The change day belongs to the new plan.
- With `upgrade_when = "paid"` (the default for a customer's own upgrade), the difference is invoiced at once for any plan length. The upgrade starts when that invoice is paid.
- With `upgrade_when = "now"` (always used for staff changes), the upgrade starts at once. A monthly difference goes on the next invoice. An annual difference is invoiced at once.
- `change_timing = "next_period"` makes every change wait for the next period.
- Percent discounts carry to the difference line, which starts from prices before discounts so the discount is applied once. Fixed discounts do not touch difference lines.
- Fixed and time-limited discounts end on a switch between monthly and annual. Unlimited percent discounts stay.
- A subscription has at most one waiting change. A new one replaces it.

### Upgrades waiting for payment

- Only methods that clear right away can pay an upgrade invoice, so nobody pays for days spent waiting. Someone paying by bank debit asks staff, who use `now`.
- The offer ends after 24 hours or at the period end, whichever is first. Ending or replacing it voids its invoice. If a payment is in progress, it must finish or be cancelled first.
- The invoice must be paid in full by one payment. Part payment is refused, and so is starting a payment after the offer ends.
- These invoices never send reminders or make a subscription past due.
- Money that still arrives after the offer ends becomes account credit.

## Credits

Later, #14835. These rules are for a downgrade that staff force early. Any other credit note is described in [records.md](records.md#credit-notes).

- A forced change looks at **every** line that covers the days left: the period's own line, any difference lines, and charges still waiting for the next invoice. Earlier forced credits for the same days count against them.
- `credit = unused net on those lines - earlier credits for those days - new net for those days`, never below zero. All figures are after percent discounts.
- A waiting charge keeps its original amount. Each reduction is stored on it with its net amount and dates, counts as an earlier credit, and is subtracted after discounts when the charge is billed.
- A switch between monthly and annual cannot be forced. It waits for the period end.
- The credit is taken from waiting charges first, by reducing them, then from the newest difference line, then from the period's own line.
- A credit is capped at the line's net less earlier credits. A line with nothing left is skipped.
- The tax that goes with it is given back as for every [credit](#tax).

## Worked examples

Money is in cents. `bps` is hundredths of a percent, so `1000` is 10%. `covers` lists line kinds when it differs from the default. Tax rates here are made up. `unused` lists the lines covering the days left, newest first, with the days each one covers.

<!-- examples:start -->
| # | Case | Input | Result | Why |
|---|---|---|---|---|
| 1 | Taxed and untaxed lines with one fixed discount | lines [kind subscription, amount 10000, tax_bps 825; kind item, amount 5000, tax_bps 0], discounts [fixed 1000] | **discounts [667; 333], nets [9333; 4667], taxes [770; 0], total 14770, due 14770** | $10.00 splits two to one by amount. The odd cent goes to the largest remainder. Tax uses the discounted amount. |
| 2 | Stacked discounts: 10% and 5%, then $20 | lines [kind subscription, amount 10000, tax_bps 825], discounts [bps 1000; bps 500; fixed 2000] | **discounts [3500], nets [6500], taxes [536], total 7036, due 7036** | Percentages add to 15% of the original price. They do not compound. |
| 3 | Discounts that cover different lines | lines [kind item, amount 10000, tax_bps 0; kind subscription, amount 5000, tax_bps 0], discounts [bps 1000; bps 2000, covers [item]] | **discounts [3000; 500], nets [7000; 4500], taxes [0; 0], total 11500, due 11500** | The item gets 30%. The subscription gets 10%. |
| 4 | Fixed discount larger than the lines it covers | lines [kind subscription, amount 3000, tax_bps 0; kind charge, amount 1000, tax_bps 0], discounts [fixed 5000] | **discounts [3000; 0], nets [0; 1000], taxes [0; 0], total 1000, due 1000** | Manual charges are not covered unless chosen. The unused $20.00 lapses. |
| 5 | Odd cent across three equal lines | lines [kind item, amount 1000, tax_bps 0; kind item, amount 1000, tax_bps 0; kind item, amount 1000, tax_bps 0], discounts [fixed 1000] | **discounts [334; 333; 333], nets [666; 667; 667], taxes [0; 0; 0], total 2000, due 2000** | Equal remainders go to the earliest line. |
| 6 | Discount drops the order below free shipping | lines [kind item, amount 12000, tax_bps 0; kind shipping, amount 1500, tax_bps 0, free_over 10000], discounts [bps 2000] | **discounts [2400; 0], nets [9600; 1500], taxes [0; 0], total 11100, due 11100** | The $100.00 threshold is tested after discounts, on items only. |
| 7 | Order exactly reaches free shipping | lines [kind item, amount 12500, tax_bps 0; kind shipping, amount 1500, tax_bps 0, free_over 10000], discounts [bps 2000] | **discounts [2500; 0], nets [10000; 0], taxes [0; 0], total 10000, due 10000** | Reaching the threshold is enough. |
| 8 | Expedited shipping is not free, and both lines are taxed | lines [kind item, amount 15000, tax_bps 700; kind shipping, amount 4500, tax_bps 700], discounts [] | **discounts [0; 0], nets [15000; 4500], taxes [1050; 315], total 20865, due 20865** | Only shipping options with a free threshold can become free. |
| 9 | Service starts part way through a month | amount 9900, start 2027-03-17, period_start 2027-03-01, period_end 2027-04-01 | **days 15, length 31, amount 4790** | March 17 to 31 is 15 of 31 days. |
| 10 | Half a cent rounds up | amount 2501, start 2027-04-16, period_start 2027-04-01, period_end 2027-05-01 | **days 15, length 30, amount 1251** | Exactly 1,250.5 cents becomes 1,251. |
| 11 | Upgrade part way through, with a 10% discount | old 9900, new 14900, bps 1000, on 2027-04-11, period_start 2027-04-01, period_end 2027-05-01 | **list 3333, discount 333, net 3000** | One positive line for 20 of 30 days of the $50.00 difference. |
| 12 | Two seats added | old 7500, new 10500, bps 0, on 2027-04-16, period_start 2027-04-01, period_end 2027-05-01 | **list 1500, discount 0, net 1500** | Five seats become seven at $15.00 each, for 15 of 30 days. |
| 13 | Second upgrade in the same period | old 14900, new 19900, bps 0, on 2027-04-21, period_start 2027-04-01, period_end 2027-05-01 | **list 1667, discount 0, net 1667** | The difference starts from the plan in force that day, not the plan the period began with. |
| 14 | Downgrade asked for mid-period | old 14900, new 9900, on 2027-04-11, period_start 2027-04-01, period_end 2027-05-01 | **now 0, effective 2027-05-01, next 9900** | Nothing changes and nothing is credited until the period ends. |
| 15 | Staff force that downgrade early | unused [net 13410, tax 939, start 2027-04-01], new 9900, bps 1000, on 2027-04-11, period_start 2027-04-01, period_end 2027-05-01 | **credits [net 3000, tax 210, total 3210], total 3210** | Unused old service $89.40, less the new plan for the same days $59.40. Tax is reversed in proportion. |
| 16 | Credit is capped at what is left on the line | net 5000, tax 350, credited_net 4000, credited_tax 280, ask 2500 | **net 1000, tax 70, total 1070** | The final credit takes all remaining tax, so rounding never leaves a stray cent. |
| 17 | Annual plan upgraded to a larger annual plan | old 99000, new 149000, bps 0, on 2027-07-01, period_start 2027-01-15, period_end 2028-01-15 | **list 27123, discount 0, net 27123** | 198 of 365 days. An annual difference is invoiced at once. |
| 18 | Monthly plan switched to annual | old 9900, new 99000, on 2027-04-11, period_start 2027-04-01, period_end 2027-05-01 | **now 0, effective 2027-05-01, next 99000** | The paid month finishes first. The annual period starts May 1 at full price. |
| 19 | Account credit used on a taxed invoice | lines [kind subscription, amount 10000, tax_bps 700], discounts [], credit 4000 | **discounts [0], nets [10000], taxes [700], total 10700, credit_used 4000, due 6700** | Credit is a way of paying. It does not lower the total or the tax. |
| 20 | Annual income released by month | net 120000, period_start 2027-01-15, period_end 2028-01-15 | **months 13, first [5589; 9206; 10191], last 4603, sum 120000** | Each month is earned to date less what was already released. The last month takes the remainder. |
| 21 | Early downgrade after an upgrade that is not billed yet | unused [net 3333, tax 0, start 2027-04-11; net 9900, tax 0, start 2027-04-01], new 9900, bps 0, on 2027-04-21, period_start 2027-04-01, period_end 2027-05-01 | **credits [net 1667, tax 0, total 1667; net 0, tax 0, total 0], total 1667** | The waiting $33.33 upgrade charge drops to $16.66, which pays for the 10 days it was used. |
| 22 | Second early downgrade in the same period | unused [net 14900, tax 0, start 2027-04-01, credited_net 3333], earlier [net 3333, start 2027-04-11], new 4900, bps 0, on 2027-04-21, period_start 2027-04-01, period_end 2027-05-01 | **credits [net 1667, tax 0, total 1667], total 1667** | $149 went to $99, and now to $49. The first credit already covers part of these 10 days, so it is not given twice. |
| 23 | Half-price shipping | lines [kind item, amount 12000, tax_bps 0; kind shipping, amount 1500, tax_bps 0], discounts [bps 5000, covers [shipping]] | **discounts [0; 750], nets [12000; 750], taxes [0; 0], total 12750, due 12750** | A shipping discount touches shipping only. |
| 24 | Part quantity | lines [kind item, quantity 2.5, unit_amount 3333, tax_bps 0], discounts [] | **discounts [0], nets [8333], taxes [0], total 8333, due 8333** | 2.5 hours at $33.33 is 8,332.5 cents, which rounds up. |
| 25 | Second early downgrade after a waiting charge was reduced | unused [net 3333, tax 0, start 2027-04-11, credited_net 1667; net 9900, tax 0, start 2027-04-01], earlier [net 1667, start 2027-04-21], new 4900, bps 0, on 2027-04-26, period_start 2027-04-01, period_end 2027-05-01 | **credits [net 832, tax 0, total 832; net 0, tax 0, total 0], total 832** | Follows example 21. The waiting charge still counts as $33.33, with the $16.67 reduction as an earlier credit. |
| 26 | Half off one subscription until the end of January | lines [kind subscription, subscription K-1, start 2027-02-01, amount 9900, tax_bps 0; kind subscription, subscription K-2, start 2027-01-10, amount 7026, tax_bps 0; kind subscription, subscription K-2, start 2027-02-01, amount 9900, tax_bps 0], discounts [bps 5000, subscription K-2, ends_on 2027-01-31] | **discounts [0; 3513; 0], nets [9900; 3513; 9900], taxes [0; 0; 0], total 23313, due 23313** | The February invoice of a customer who added a second kiosk on January 10. $70.26 is 22 of 31 days of $99.00. The first day of the period decides, not the day of the invoice. |
<!-- examples:end -->

[`examples.json`](examples.json) holds the same cases for the calculator's tests. Check them with:

```bash
python3 docs/django_developer/billing/check_examples.py
```
