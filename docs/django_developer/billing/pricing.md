# Billing pricing rules

> Parts marked **Later** are a design contract. The number is the maestro task that adds them. Everything else is built. `services/pricing.py` can already work out monthly income, but nothing uses it for that yet. See [README.md](README.md).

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
- A discount is not an agreed price. For a customer who pays 89.00 in place of 99.00, agree on a `custom_unit_amount` when the subscription starts, or later with a [plan change](#plan-changes).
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
- The price is the one in force on the first day of the period: the subscription's agreed price (`custom_unit_amount`), or else the plan's. A new price never changes a period that is on a bill, or one in which a [change of plan](#plan-changes) was charged or credited. When that bill is voided, see [Billing a period again](calls.md#billing-a-period-again). An agreed price is shared out over a part month in the same way.
- The line says so: `Kiosk plan: K-1042 (22 of 31 days)`. A whole period has only `Kiosk plan: K-1042`, the plan's name and the subscription's `reference`.
- Ending a subscription gives nothing back for days that were billed. Staff can [credit](records.md#credit-notes) them.

## Plan changes

How to make one is in [calls.md](calls.md#change-a-plan).

| Change | When it starts | What is charged |
|---|---|---|
| A dearer plan, more seats or a higher price | Now | One line for the price difference over the days left |
| A cheaper plan, fewer seats, or the same price | With the next period | Nothing now |
| Monthly to yearly | When the paid month ends | The full yearly price then |
| Yearly to monthly | When the paid year ends | The monthly price then |
| Ending | When the paid period ends | Nothing |
| Staff end one with `when="now"` | Today | Nothing, and nothing is given back. [Credit](records.md#credit-notes) the days left if that was agreed. |
| Staff lower a plan early (`when="now"`) | Now | A credit note, never a negative line |

- What counts is the price per period before discounts, seats included.
- The old price is what the period costs now: what it was billed at, or the price of the last change in it. When it is not billed yet, that is the price on its first day. An agreed price counts too. A price that the plan gets after the bill does not count, also when it is for the same day. A lower one for that day does once a credit note on the line gave the difference back: that is how a wrong price on a paid bill is corrected. More seats alone cost what the others do in this period, also when the plan's price rose since.
- **Going back costs what was paid.** When a change goes back to a plan that the subscription had earlier in this period, one costs what it last cost there, until the next period. That is what the period was billed at, or the price that the change to that plan had, whether the plan's price rose or fell since. A period whose bill was corrected with a credit note has the corrected price. The next period has the new price. So taking back a wrong upgrade the same day with `when="now"` costs the customer nothing, and after some days only the difference for those days. See [the examples](#going-back-in-the-same-period).
  - **An upgrade that started counts** at its price, also when the difference is not billed yet or that bill is not paid yet. The customer owes it either way.
  - **An [offer](#upgrades-that-wait-for-payment) that never started does not count,** because nobody paid it. That plan costs what it does on the day it is chosen.
  - **An upgrade that was taken back does not count any more.** The rest of it was given back, so to choose that plan again is a new upgrade, at the price of that day. That is so once the subscription moved to less than that plan last cost in total: to a lower price for one seat, or back to a plan that it had before the upgrade. Fewer seats alone do not end the price of the upgrade, and neither does taking back a later one.
  - **The plan that this period was billed for always counts,** at what one last cost there, also after a lower plan.
  - To correct the wrong price of an upgrade, correct the plan's price, take the upgrade back and do it again. After a lower plan by mistake, send the old price as `custom_unit_amount` if the plan's price has changed since the upgrade. That is an agreed price, so it stays after this period. To have the plan's price from the next bill, send `custom_unit_amount` as `None` after that, with `when="next_period"`.
  - It is the same for an agreed price. That is over with the change of plan, so the next period has the plan's price unless staff send the agreed one again.
  - When staff changed or ended an agreed price before the wrong upgrade, it costs what it did after that.
  - Any other plan, and an agreed price that it did not have in this period, cost what they do today. So does the plan's own price when staff end an agreed price, unless it had the plan's own price there before and that is still paid.
  - In a part of a month that is not billed yet, each part has the price of its first day, so going back there costs the price of that day.
- A change of seats keeps an agreed price. A change of plan drops it, unless staff send a new one.
- The day of the change belongs to the new plan.
- The difference is a share of the whole month or year: `difference * days left / days in the month or year`. When only a part of the month was billed, the days left are those of that part.
- **A monthly difference goes on the next bill, a yearly one on a bill of its own the same day.** The amount is worked out once, on the day of the change, and kept. A discount or a price that comes later does not touch it.
- Days that are not billed yet need no difference. A plan with `calendar_month` that began in the middle of a month is billed for each part at its own price. After an [offer](#upgrades-that-wait-for-payment) was paid for those days, a dearer plan has a difference as usual, and a lower one waits for the next period.
- A percent discount in force on that day also covers the difference, one of that subscription included. A fixed discount does not.
- After a move between monthly and yearly, a fixed or time-limited discount made before it no longer covers that subscription. It goes on for the others of the account. A percentage without an end stays. When it gets an end after the move, it runs until that day.
- After such a move, periods count from the day it started. So they do when a plan leaves the 1st of the month for days of its own.
- A subscription has at most one change that waits. A new one takes its place.
- An issuer with `change_timing` as `next_period` lets every change wait for the next period, unless staff send `when="now"`.

### Upgrades that wait for payment

When a customer chooses a dearer plan and the issuer's `upgrade_when` is `paid`, which is the default, the request is an **offer**. The difference is billed at once, and everything in the request starts when that bill is paid. With `now` it starts at once, as for staff.

- Only a card can pay it, in one payment for the full amount, so that nobody pays for days spent waiting. Someone who pays by bank asks staff.
- It ends after 24 hours, or before the first of its subscriptions gets another period, starts or ends. Its payment must be started at least 30 minutes before that. Then its bill is voided. So it is when the offer is undone, or another change takes its place. The bill is due on the day the offer ends, so it is never overdue.
- When the provider does not answer at that moment, nobody knows whether it was paid. Then the next period of its subscriptions, and an end or a change that waits for that day, stay open until an hourly [billing run](calls.md#the-billing-run) gets the answer. Service goes on, and the account's other subscriptions are billed as usual. What waited gets a bill of its own. So a fixed discount is on both, and waiting charges and a one-time discount go on the first. A payment that is held for a person to look at does not make them wait.
- When no card can pay it, because the amount is above the issuer's `card_max_amount` or below what the provider takes, or because less than 30 minutes are left before the offer would end, it starts with the next period and there is no bill.
- What waited before, such as an end or a cheaper plan, stays until the offer is paid.
- When staff void or credit the bill, the offer is over.
- Money that arrives after the end does not start it. The bill is credited in full, and the money is the account's credit.
- [Autopay](calls.md#autopay) never charges it. The bills after it are not held as unusual, because the customer agreed to that price. Their own limit still counts.

## Credits

These rules are for staff who lower a plan before its period ends. Any other credit note is described in [records.md](records.md#credit-notes).

- **Every** line that covers the days left counts: the period's own line, the differences that were billed, and those that wait for the next bill. What was given back before for the same days counts against them. A credit that staff gave on such a line for another reason lowers what was paid for all its days. An offer that was not paid counts for nothing.
- `credit = unused net on those lines - earlier credits for those days - new net for those days`, never below zero. All figures are after percent discounts.
- **Back to a plan that is [still paid](#plan-changes), with the seats and the price it had there before,** only what came after that is given back: `credit = unused net of the differences since then - what was given back since then for those days`. What was paid until then stays, with its discounts, a fixed one too, and with what staff credited for another reason.
- A difference that waits is reduced first. It keeps its amount, and the change that reduced it keeps by how much. Then come the billed differences, the newest first, and then the period's own line.
- A line gives back no more than is left of it.
- The tax that goes with it is given back as for every [credit](#tax).
- The period must be on an issued bill. While that is a draft, or after it was voided, the change is refused and names the bill. It can still wait for the next period.
- A move between monthly and yearly cannot be made early.

### Going back in the same period

A plan is billed at 99.00 on April 1. On April 5 its price changes. On April 11 staff move the subscription to a plan of 149.00 by mistake, which costs 33.33 for the 20 days left.

| The new price | Taken back on April 11 | April costs | Taken back on April 17 | April costs | May costs |
|---|---|---|---|---|---|
| 129.00 | 33.33 back | 99.00 | 23.33 back | 109.00 | 129.00 |
| 159.00 | 33.33 back | 99.00 | 23.33 back | 109.00 | 159.00 |
| 69.00 | 33.33 back | 99.00 | 23.33 back | 109.00 | 69.00 |

A lower price gives nothing back for April, as for everybody else who was billed 99.00. What April costs more than 99.00 is on the bill of May 1.

It is the same after an upgrade on purpose. The plan of 99.00 is billed on April 1. On April 5 the subscription moves to a plan of 129.00, which costs 26.00 for the 26 days left. On April 8 the price of that plan changes. On April 11 staff move it to the plan of 149.00 by mistake, which costs 13.33, and take that back.

| The new price of the 129.00 plan | Taken back on April 11 | April costs | Taken back on April 14 | April costs | May costs |
|---|---|---|---|---|---|
| 139.00 | 13.33 back | 125.00 | 11.33 back | 127.00 | 139.00 |
| 119.00 | 13.33 back | 125.00 | 11.33 back | 127.00 | 119.00 |

Up, back and up again only costs the days. The plan of 99.00 is billed on April 1. On April 5 the subscription moves to the plan of 129.00, which costs 26.00. On April 8 it goes back, which gives back 23.00 for the 23 days left. On April 16 it moves up again. The plan costs 139.00 by then, so the 15 days left cost 20.00. April costs 122.00: 4 days at 99.00, 3 at 129.00, 8 at 99.00 and 15 at 139.00, each for its share of the month. All of it on one day costs nothing but the last step.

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
