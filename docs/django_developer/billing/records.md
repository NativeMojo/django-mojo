# Billing records

> Sections and fields marked **Later** are a design contract and do not exist yet. The number is the maestro task that adds them. Everything else is built. See [README.md](README.md).

## Shared rules

- Every record except `NumberSequence` has `id`, `created` and `modified`. Accounts, subscriptions, invoices, credit notes, payments, refunds, disputes, payouts, events, providers, attempts and saved methods also have a random `uuid`. Staff endpoints use `id`. Customers, guests and providers only ever see the `uuid`.
- `mode` is `test` or `live`. Test and live rows never mix in one account, invoice, payment or number sequence.
- Issuers, accounts, plans, subscriptions, invoices, payments, discounts, waiting charges, shipping options, tax exemptions, approval requests, refunds, credits with a refund, disputes, providers, attempts and accounting connections have a `revision`. It goes up on every change. A write that sends an old revision is refused. Creating or issuing an invoice does not change the account's revision, so it does not get in the way of someone recording a payment.
- Foreign keys use `PROTECT`, and nothing is ever deleted except a line taken off a draft. Only links to the person who acted do not protect: `BillingEvent.user`, `InvoiceView.user`, `GuestLink.user`, `AutopayConsent.user`, and `requested_by` and `decided_by` on an approval request. Deleting that person empties them. The stored `actor` still holds the id, for a consent the one on its event. A group or user that has a billing account cannot be deleted either.
- Provider keys use `MojoSecrets`, and no card or bank number is ever stored.
- A unique rule over a field that can be empty uses a partial constraint or `nulls_distinct=False`, because PostgreSQL otherwise allows duplicates.

### Money and currency

- Money is a whole number in the currency's smallest unit, in a field ending `_amount`. That is cents for US dollars and euros. Some currencies have no smaller unit: 3500 in `JPY` is 3,500 yen. A page that shows money must use the currency's own number of decimals.
- Amounts are from 0 to 1,000,000,000,000. A payment, a fixed discount and a credit note are at least 1, and an allocation can be negative. Database checks also stop a balance, a credit or a write-off from going below zero.
- `currency` is a three-letter code in capitals. An account has exactly one, set when it is created and never changed. Its invoices and payments always use it. Billing never converts money.
- A customer billed in two currencies has two accounts, each with its own credit.

## Who is billing, and who pays

**IssuerProfile**, a company that sends invoices: `slug`, `legal_name`, `address`, `email`, `timezone`, `currency`, `invoice_prefix`, `credit_prefix`, `terms_days`, `payment_instructions`, `logo_url`, `brand_color`, `footer`, `second_approval_amount`, `return_origins`, `auto_issue_days`, `customer_can_cancel`, `customer_can_change`, `upgrade_when`, `change_timing`, `card_max_amount`, `bank_debit_max_amount`, `bank_transfer_min_amount`, `bank_hold_days`, `transfer_wait_days`, `tax_provider`, `tax_rates`, `default_tax_category`, `tax_ids`, `ships_from`, `reverse_charge_note`, `tax_exchange_rates`, `reminder_days`, `renewal_notice_days`, `customer_url`, `is_active`, `revision`.

- `timezone` decides the issue date, when an invoice becomes overdue, which day it is for the [billing run](calls.md#the-billing-run), and which days are in an [accounting spreadsheet](accounting.md#the-spreadsheet), where it says what to do after a change.
- `currency` is only the default for new accounts.
- `address` takes `line1`, `line2`, `city`, `region`, `postal_code` and `country`. So does every other address here.
- `second_approval_amount` is the amount from which a second person must approve. Empty means never. See [Second approval](access.md#second-approval).
- `return_origins` lists the web addresses a payment page may send a customer back to, up to 20. While it is empty nobody can pay online, except from a [pay link](calls.md#pay-links-and-printed-bills).
- `logo_url` (`https` only), `brand_color` (such as `#0f766e`) and `footer` are for the page and the printed bill. Each invoice keeps its own copy.
- `auto_issue_days` is how many days an invoice made by the billing run stays a draft, counted from the day it was made. `0` issues it in the same run. Empty means staff issue it.
- `customer_can_cancel` lets customers end their own subscriptions, and `customer_can_change` change them, to a plan with `customer_can_choose`. Both are off by default.
- `upgrade_when` says when a dearer plan starts that a customer chose: when its difference is `paid`, or `now`. `change_timing` is `standard`, or `next_period` to let every change wait. See [Plan changes](pricing.md#plan-changes).
- `card_max_amount`, `bank_debit_max_amount` and `bank_transfer_min_amount` limit [which way a customer may pay online](providers.md#which-way-to-pay-and-how-much). `bank_hold_days` is how long goods wait after a bank payment, and `transfer_wait_days` how long a bill waits for a bank transfer after its due date.
- `reminder_days` are the days of the [reminders](calls.md#reminders), counted from the due date: up to 12 whole numbers from -90 to 365. They are sorted when saved. An empty list sends none.
- `renewal_notice_days` is how long before a [yearly renewal](calls.md#yearly-renewals) the customer is told. Empty means never.
- `customer_url` is your own page where a signed-in customer sees their subscriptions. It must be under one of the `return_origins`. Some [emails](calls.md#customer-emails) have a button to it, and without one they have none.

Its [tax](calls.md#tax) fields. Each counts for what is issued afterwards:

| Field | What it holds |
|---|---|
| `tax_provider` | Empty (no tax), `fixed`, `stripe` or `fake` |
| `tax_rates` | For `fixed`: up to 300 rows. Each has a `region` (a country or a part of one, such as `XX` or `XX-YY`), a `name` to print and a `percent`, text from `0` to `100` with at most four decimals. Optional: a `category`, and `reverse_charge`, `true` where a customer with a confirmed tax number accounts for the tax. A `percent` of 0 needs a `zero_reason`: `no_tax_here`, `product_exempt` or `zero_rated`. |
| `default_tax_category` | For a line without one |
| `tax_ids` | The business's own tax numbers, printed on the bill: up to 5, each with `name` and `value` |
| `ships_from` | The address goods are sent from. Only Stripe uses it. Empty means its head office there. |
| `reverse_charge_note` | Printed when the customer accounts for the tax |
| `tax_exchange_rates` | Up to 50 rows of `country`, `from`, `to` and `rate`. The tax of that country is also printed in the currency `to`. It changes no amount. |

- In `tax_rates` the most exact row counts: region and category, then the region with any category, then the country and category, then the country. Without a row the line has no tax, and `not_registered` says why.

**NumberSequence**: `issuer`, `mode`, `kind` (`invoice`, `credit_note`), `next_number`. Unique on the first three. Locked last, inside the issue transaction, so numbers have no gaps. A number is the issuer's prefix and at least five digits, such as `INV-00001`. Test numbers start with `TEST-`. A number that an [imported](calls.md#an-invoice-that-was-sent-elsewhere) invoice has is passed over.

**BillingAccount**, who pays one issuer in one currency: `uuid`, `issuer`, `group` or `user` (exactly one), `name`, `email`, `extra_emails`, `billing_address`, `shipping_address`, `currency`, `mode`, `terms_days`, `po_number`, `internal_notes`, `credit_amount`, `tax_number`, `tax_number_confirmed`, `hold_reason`, `hold_until`, `default_payment_method`, `revision`.

- One account per issuer, payer, mode and currency.
- `extra_emails` holds up to 20 more addresses for billing email. `accounts.recipients(account)` returns them all without repeats.
- `terms_days` and `po_number` are the defaults for new invoices. Empty `terms_days` uses the issuer's.
- `shipping_address` is where goods go when an invoice with shipping names no `ship_to`. Without one, `billing_address` is used.
- `credit_amount` is the unused money on the account's payments. See [Credit](#credit).
- `tax_number` is the customer's own, with its country letters first. It is printed on every bill from then on. It can change the tax only while `tax_number_confirmed` is on, which staff set with [`confirm_number`](calls.md#built). Changing the number switches that off again.
- Staff also get `unplaced_amount`: money sent by bank transfer that is still at the provider. It is [not credit](providers.md#bank-transfers).
- `default_payment_method` is one of its [saved methods](#money-through-a-provider), or empty.
- With a `hold_reason` it is [on hold](calls.md#an-account-on-hold), until `hold_until` is over. An empty `hold_until` is without an end.
- Later: `contact_name` and `phone`. `allow_parent_access` and `parent_access_group`, the parent the staff member approved, have no task yet.

**AutopayConsent**, a customer's permission to charge the account's default payment method: `account`, `max_amount`, `text`, `starts_on`, `user`, `ip`, `revoked_at`.

- [Autopay](calls.md#autopay) is on while the account has a row without `revoked_at`. The database allows one. A row is only ever ended, never edited: a new limit is a new row.
- `text` is the exact words the customer was shown. `user` is who agreed. It is empty when a group's key did, and the event names the key.
- Invoices due from `starts_on` are charged. A new limit keeps the first day.
- `max_amount` is the largest charge that needs no approval. Empty means no limit.
- It has no endpoint of its own. Staff see `autopay` on the account, and customers use `my/autopay`.

**TaxExemption**, a customer who pays no tax in one place: `account`, `region`, `reason`, `certificate_number`, `certificate_file`, `starts_on`, `expires_on`, `is_active`, `revision`.

- `region` is a country, or a part of one such as `XX-YY`. One for a country covers all its parts. It cannot be changed later. For another place, add another.
- It counts for what is issued from `starts_on` to `expires_on`, both included. Empty `expires_on` means it goes on. With `is_active` off it does not count.
- An issued invoice keeps the tax it had, also when the exemption is added or ends later. Its `tax_facts` name the exemption by its id only, never its number.
- Staff who save one have checked the certificate. Billing does not, and does not warn before one ends.
- `certificate_file` is a [fileman](../fileman/README.md) file. See [who can open it](access.md#tax).

## What is sold

**Plan**, what a customer can subscribe to: `issuer`, `slug` (unique per issuer), `name`, `description`, `interval` (`month`, `year`), `calendar_month`, `tax_category`, `accounting_code`, `customer_can_choose`, `is_active`, `revision`.

- A plan is billed in advance. With `calendar_month` it is billed on the 1st, and only a monthly plan can have it. Without it, a plan is billed on the day of the month or year its subscription started.
- `interval` and `calendar_month` cannot change later. For another rhythm, make another plan.
- `name`, `tax_category` and `accounting_code` are copied to the invoice line. The `tax_category` is copied again each time the tax of a draft is worked out.
- Switched off, it takes no new subscriptions. Those it has go on.
- `customer_can_choose` lets customers move to it themselves. Off by default, so an agreed plan is never offered to others.

**PlanPrice**, what a plan costs from a day on: `plan` (related name `prices`), `currency`, `unit_amount`, `starts_on`.

- Rows are only added. A period costs the price with the latest `starts_on` on or before its first day. Of two for one day, the newer counts. So a price can be set ahead of time, and a mistake is corrected with a second row for the same day.
- A new price never changes an invoice or a draft that exists.

**Subscription**, a plan an account has: `uuid`, `account`, `plan`, `quantity`, `custom_unit_amount`, `state`, `starts_on`, `ends_on`, `period_start`, `period_end`, `bills_on`, `renewal_notice`, `reference`, `detail`, `revision`.

- `custom_unit_amount` is an agreed price, in place of the plan's. It also counts in a part month, and stays when the plan's price goes up. After the start only a [plan change](calls.md#change-a-plan) sets another one, or takes it away.
- `ends_on` is the first day without service. Empty means it goes on.
- `period_start` and `period_end` are the last period billed. For a sign-up that was paid after its first period, `period_end` is the day it started. A period runs from its first day up to, not including, its `period_end`. See [Part periods](pricing.md#part-periods).
- `bills_on` is the day the next period is billed. Billing works it out, and it is all the billing run looks at.
- `renewal_notice` is the event of the last [notice](calls.md#yearly-renewals) before a yearly renewal.
- `reference` is the project's own name for it, such as an asset tag. Customers see it, also on the invoice line. `detail` is a small object, up to 4 KB, copied to the line. Customers see it there.
- Only `reference` and `detail` can be edited. They count for what is billed afterwards.

| Stored `state` | Meaning |
|---|---|
| `pending` | Waits for its first day, or for its first invoice to be paid. The second kind has a `period_start`. |
| `active` | Service is on |
| `ended` | Final. For a new start, subscribe again. |

The `status` people see is the state, or `past_due` when it is active and an issued invoice with one of its lines is overdue. It is worked out each time. A past-due subscription keeps billing. The project decides whether to stop the service or end it.

| Case | `bills_on` |
|---|---|
| A sign-up that is not paid yet, or nothing left to bill before `ends_on` | Empty |
| A `calendar_month` plan | The first 1st on or after the next day that is not billed |
| Any other plan | The next day that is not billed |

A `calendar_month` start typed in late waits for the next 1st, and then takes every missed period along.

**SubscriptionChange**, one request to change or end some of an account's subscriptions: `uuid`, `account`, `by_customer`, `state`, `invoice`, `credit_amount`, `reason`, `revision`. **SubscriptionChangeItem**, what it does to one of them: `change`, `subscription`, `state`, `old_plan`, `old_quantity`, `old_custom_unit_amount`, `old_unit_amount`, `plan`, `quantity`, `custom_unit_amount`, `unit_amount`, `ends`, `old_ends_on`, `starts_on`, `bills_from`, `charge_start`, `charge_end`, `charge_days`, `list_amount`, `discount_amount`, `net_amount`, `discounts`, `bills_on`, `credits`.

| `state` of a change | Meaning |
|---|---|
| `unpaid` | An [offer](pricing.md#upgrades-that-wait-for-payment). Nothing has changed, and it starts when `invoice` is paid. |
| `waiting` | At least one of its subscriptions still has to start |
| `done` | Everything that will start has started |
| `canceled` | Nothing of it ever started |

- The rows are the history of a subscription's terms. The plan, quantity and agreed price of a day are those of the last row with `bills_from` on or before it. The subscription itself has the terms the customer has now.
- `starts_on` is the day the service changes, and `bills_from` the first day that is billed as an ordinary period on the new terms. A dearer plan in the middle of a paid month has the two apart, and `net_amount` is the difference for the days between.
- `bills_on` is the day that difference goes on a bill, and empty when it has, or when there is none.
- `credits` is what a lower plan gave back, and from what.
- At most one row of a subscription is `waiting`, and one `unpaid`. The database refuses more.

**Discount**, a discount an account keeps: `account`, `subscription`, `name`, `percent_bps` or `fixed_amount` (exactly one), `covers`, `starts_on`, `ends_on`, `next_invoice_only`, `used_on`, `reason`, `is_active`, `revision`.

- Every new draft of the account takes a copy of the discounts in force that day, in the issuer's time zone. On an invoice from the billing run that day is the billing date. So ending a discount later changes no draft and no invoice.
- `percent_bps` is hundredths of a percent, so `1000` is 10%.
- `covers` is a list of line kinds. Empty means `item` and `subscription`.
- `starts_on` and `ends_on` are the first and the last day it applies. Either can be empty. The last day can only be made sooner. For a longer discount, add a new one.
- With `next_invoice_only` it waits, and goes on the next invoice created with `include_pending`. `used_on` names that invoice. Voiding the invoice, or taking the discount off the draft, lets it wait again. So does issuing an invoice on which it took nothing off.
- A discount for one invoice can also be added straight to a draft. That one lives only on the draft and has no row here.
- With `subscription` it covers only the lines of that subscription, and only periods whose first day is inside its dates. It takes a percentage, and no `covers`. See [Discounts](pricing.md#discounts).
- A discount that names single lines has no task yet.

**PendingItem**, a charge that waits for the next invoice: `account`, `description`, `quantity`, `unit_amount`, `tax_category`, `accounting_code`, `detail`, `reason`, `line`, `is_active`, `revision`.

- The next invoice created with `include_pending` takes every waiting charge, each as a line of kind `charge`. `line` then names that line. Without `include_pending` they keep waiting, so an unrelated order never picks them up.
- Voiding the invoice, or taking the line off the draft, puts the charge back to waiting.
- A removed charge keeps its row, with `is_active` off, and is never billed.

**ShippingOption**, a way to ship and how it is priced: `issuer`, `slug` (unique per issuer), `name`, `speed` (`standard`, `expedited`), `description`, `currency`, `rule` (`flat`, `quantity`, `weight`, `quoted`), `amount`, `unit_amount`, `free_over_amount`, `min_days`, `max_days`, `regions`, `tax_category`, `accounting_code`, `is_active`, `revision`.

- The [rule](pricing.md#shipping) decides the price. An option serves only accounts in its own `currency`, which is the issuer's unless another is sent.
- `regions` lists where it ships: `US` for a country, `US-CA` for a part of one. Empty means everywhere. Otherwise the address needs the two-letter `country`, and for a part also its code in `region`.
- A draft keeps its own copy. So changing an option, or switching it off, changes no draft and no invoice.

## Invoices

**Invoice**: `uuid`, `account`, `issuer`, `mode`, `currency`, `state`, `number` (set at issue), `subtotal_amount`, `discount_amount`, `shipping_amount`, `tax_amount`, `total_amount`, `balance_amount`, `written_off_amount`, `credited_amount`, `pending_amount`, `discounts`, `shipping`, `ship_to`, `issued_on`, `due_on`, `supplied_on`, `reference`, `po_number`, `bill_to`, `issued_by_profile`, `customer_note`, `internal_notes`, `payment_instructions`, `back_url`, `back_label`, `recurring_on`, `autopay_state`, `replaces`, `is_disputed`, `remind_from`, `remind_on`, `template_version`, `tax_status`, `tax_problem`, `tax_warning`, `tax_provider`, `tax_fingerprint`, `tax_tried_at`, `tax_facts`, `pay_by`, `revision`.

- `total_amount = subtotal_amount - discount_amount + shipping_amount + tax_amount`. `subtotal_amount` is the full price of every line but shipping, and `discount_amount` is what discounts take off those lines. `shipping_amount` is what shipping costs after its own discount.
- `discounts` and `shipping` are the draft's own copies of each discount and of the shipping option. Each discount has a `key` (its number on this invoice), `discount` (the id of the account's discount, or empty when it was given to this invoice only), `name`, `percent_bps`, `fixed_amount`, `covers` and `reason`. Only staff see these two fields.
- `ship_to` is where the goods go.
- `reference` is the project's own name for what was sold, such as an order number. Customers can see it.
- `bill_to` and `issued_by_profile` are copies of the customer's and the issuer's details, their tax numbers included, frozen at issue.
- `issued_on` is the date in the issuer's time zone. `due_on` is the date sent with the invoice or with `issue`, or else `issued_on` plus the payment terms. An [imported](calls.md#an-invoice-that-was-sent-elsewhere) invoice has the number and both days it was sent with. Once the import is undone, its `number` is empty.
- Only `reference`, `po_number`, `customer_note`, `internal_notes` and `payment_instructions` are plain edits. Lines, discounts, shipping and `ship_to` change through [calls](calls.md#built). Both are possible on a draft only.
- `back_url` and `back_label` are the [way back](calls.md#a-way-back-to-your-pages) from the page of a pay link. Only `create_invoice` and `import_issued` set them, an updated bill keeps those of the first one, and no graph has them.
- `balance_amount`, `written_off_amount`, `credited_amount` and `pending_amount` are stored, so lists can filter and sort on them.
- `pending_amount` is money on its way through a provider. It lowers no balance until it arrives.
- `recurring_on` is the billing date, on an invoice that subscriptions made. One invoice covers every subscription of the account due that day. It is empty on any other invoice.
- `autopay_state` says how [autopay](calls.md#autopay) stands: empty (nothing in the way), `held` (waits for the customer's approval), `approved`, or `failed` (no more tries).
- `remind_on` is the day of the next [reminder](calls.md#reminders), and `remind_from` the day they are counted from. An invoice without a `remind_from`, such as an [imported](calls.md#an-invoice-that-was-sent-elsewhere) one, has none.
- `pay_by` is set while the bill is an [offer](pricing.md#upgrades-that-wait-for-payment): the last moment somebody can pay it. It is empty again once it is paid or over.
- `replaces` is the issued invoice whose place this one takes, or has taken. See [An updated bill](calls.md#an-updated-bill).
- `is_disputed` is set while the customer's bank has an open [dispute](providers.md#when-a-bank-takes-money-back) about a payment that is or was on it. It changes no status and no balance.
- `template_version` is the [template](calls.md#pay-links-and-printed-bills) it was issued with, so it always prints the same.
- `tax_status` and `tax_problem` say [how the tax of a draft stands](calls.md#when-there-is-no-answer). An issued invoice has `ready`, or nothing when no tax was added. The database refuses any other.
- `tax_warning` means that a line has no tax because the business is not registered in that place, or the tax service does not know it. It stays on the issued invoice, for staff only.
- `supplied_on` is the tax date: what was sent when the draft was made, or else the day of issue.
- `tax_provider` is the service that worked it out. `tax_fingerprint` is of what it was asked, and `tax_tried_at` when. The last two are in no reply.
- `tax_facts` holds `parts`, one for each calculation (`key`, `region`, `calculation_ref`, `calculated_at`, and the ids `provider` and `exemption`), `notes` to print, and `converted`, the tax in a second currency (`country`, `currency`, `rate`, `amount`).
- Later: `voided_at`, `void_reason`, `created_by` (today the `BillingEvent` rows say who, when and why).

**InvoiceLine**: `invoice`, `position`, `kind`, `title`, `description`, `plan`, `change_item`, `quantity` (up to four decimals, above zero), `unit_amount`, `list_amount`, `discount_amount`, `waived_amount`, `net_amount`, `discounts`, `tax_category`, `tax_amount`, `taxable_amount`, `tax_name`, `tax_percent`, `zero_tax_reason`, `tax_part`, `tax_line_ref`, `accounting_code`, `detail`, `subscription`, `period_start`, `period_end`, `is_void`.

- `plan` is what a subscription line was billed for, and `title` its name without the reference and the days. Lines with the same `title`, `unit_amount` and days can be shown as one row with a count. `change_item` is set instead of `subscription` when the line is the difference that a [dearer plan](pricing.md#plan-changes) costs.
- `kind` is `item` (the default), `subscription`, `charge` or `shipping`. It decides which discounts reach the line. A `shipping` line comes only from a shipping option, or with an imported invoice.
- `subscription`, `period_start` and `period_end` say which subscription a line is for, and its first day and the first day after it. Only billing fills them in. They are empty on any other line.
- `is_void` is set when the invoice is voided. The database allows one line per subscription and `period_start` that is not void, so no period is ever billed twice.
- `list_amount` is `quantity x unit_amount`, rounded once per line with halves up. For a [part period](pricing.md#part-periods) it is the share of that for the days used. `waived_amount` is shipping that became free. `net_amount = list_amount - discount_amount - waived_amount`. The invoice total is the sum of the net amounts and the tax.
- `discounts` says which discount took what: `key`, `name` and `amount`.
- `tax_category` says what is sold, in the words of the [tax service](calls.md#where-a-line-is-taxed). Empty takes the issuer's.
- `tax_amount` comes on top of `net_amount`. `taxable_amount` is the part of `net_amount` that is taxed, and `tax_percent` all rates on it together, as text such as `8.25`. `tax_name` is what the tax is called. A line without tax has a [`zero_tax_reason`](calls.md#where-a-line-is-taxed).
- `tax_part` and `tax_line_ref` find the line in the calculation of the tax service.
- `accounting_code` is free text that says where the business books the line. See [where it comes from](accounting.md#accounting-codes). Only staff see it.
- `detail` is a small frozen copy from the project, such as asset tag, SKU and serial number. Customers can see it, so no secrets or internal notes. Limit 4 KB.
- Lines never change after issue. On a draft, the shipping line is always the last one and is made again on every change, so its `id` changes.
- Later: `income_timing` (`at_issue`, `over_period`), `income_account`, `deferred_account` (#14840).

### Credit notes

A credit note is the only way to reduce an issued invoice. It is never edited.

**CreditNote**: `uuid`, `account`, `issuer`, `invoice`, `mode`, `currency`, `number`, `tax_amount`, `total_amount`, `reason`, `customer_note`, `issued_on`. **CreditNoteLine**: `credit_note`, `invoice_line`, `net_amount`, `tax_amount`.

- It credits part of some lines, or all that is left on every line. No line is credited beyond its `net_amount`.
- What you ask for is before tax. The tax of it is given back on top, at the [original rate](pricing.md#tax), and `total_amount` is both.
- `number` comes from its own sequence, such as `CN-00001`. `issued_on` is the date in the issuer's time zone.
- It first lowers what the invoice still owes, a written-off part included. If more than that was credited, the rest was already paid. That money comes off the invoice: first from a payment that is [short](#money-that-goes-back) of money, up to what it is short of. The rest becomes the account's credit, goodwill first, then the newest payment.
- An invoice with a credit note cannot be voided. Credit the rest instead.
- When [an updated bill](calls.md#an-updated-bill) takes its place, the invoice is credited in full and the money moves to the new one.
- Customers see the number, date, amount and `customer_note`. `reason` is for staff.

### Invoice states

| Stored `state` | Meaning |
|---|---|
| `draft` | Can be edited. No number, owes nothing. Hidden from the customer. |
| `issued` | Final and numbered. |
| `void` | Cancelled. Keeps its number and owes nothing. A draft can be voided too, and never gets a number. An import that was undone is void and has lost its number. |

`status` is what people see. It is worked out each time, never stored. The first match wins:

| `status` | When |
|---|---|
| `draft`, `void` | The state |
| `credited` | Credit notes cover the whole total, which is above zero. It never counts as paid. |
| `paid` | No balance and nothing written off. A zero-total invoice is paid at issue. |
| `written_off` | No balance, but some of it was written off. It never counts as paid. Customers see `closed`. |
| `processing` | A payment on its way through a provider covers the whole balance |
| `overdue` | There is a balance and `due_on` has passed in the issuer's time zone |
| `part_paid` | There is a balance and some money has arrived |
| `open` | There is a balance and no money has arrived |

`balance_amount = total_amount - credited_amount - money applied - written_off_amount`. `paid_amount` in replies is the money applied, from payments and credit, goodwill included.

Filter lists on the stored fields, not on `status`. For example `state=issued&balance_amount__gt=0` lists what is owed, and `due_on__lt=<date>` narrows it to what is late.

### Writing off

`write_off` stops expecting the rest of the balance. The invoice stays issued. If money arrives later, it can still be recorded against the invoice and shrinks the write-off. So does a credit note. If that later payment is returned, its part is owed again, not written off again.

## Money received

**Payment**: `uuid`, `account`, `method_kind` (`bank`, `card`, `check`, `cash`, `other`, `goodwill`), `amount`, `unused_amount`, `refunded_amount`, `returned_amount`, `shortfall_amount`, `currency`, `state`, `reference`, `received_on`, `hold_until`, `attempt`, `provider_ref`, `paid_with`, `brand`, `last4`, `revision`.

- One payment can pay several invoices of the same account.
- `reference` is staff only, for example a check number.
- `attempt` and `provider_ref` are set only on money that came [through a provider](#money-through-a-provider). `provider_ref` is what the provider calls the payment. `card` is used only for such a payment.
- `paid_with`, `brand` and `last4` say what the customer paid with, also when they saved nothing. `paid_with` is `card`, `bank_debit` or `bank_transfer`: unlike `method_kind`, it tells a debit from a transfer. `brand` is the card's brand or the bank's name, as the provider writes it (`visa`), and `last4` the last four digits. A bank transfer has neither. What the provider does not say is empty, and so is all of it on a payment that staff recorded or that is older than these fields. Nothing else of a card or bank account is stored.
- `hold_until` says the money may still come back. The invoice counts as paid, but `funds_cleared` stays false until then. It is set when the payment is recorded and cannot be changed. To correct it, return the payment and record it again. An online bank payment gets it from the issuer's `bank_hold_days`.
- `refunded_amount`, `returned_amount` and `shortfall_amount` are explained [below](#money-that-goes-back).
- Billing does not refuse a second payment that looks like the first, because two equal transfers on one day are normal. The request ID stops the same request from counting twice.
- Who recorded a payment is on its `BillingEvent`.

| `state` | Meaning | Pays an invoice? |
|---|---|---|
| `cleared` | Money was received: recorded by staff or an integration, or confirmed by a provider | Yes |
| `returned` | All of it is gone, and at least a part was taken back, for example a bounced check or a bank debit that came back. Only a dispute that is won makes it `cleared` again. | No. Every invoice it paid opens again. |

**PaymentAllocation**: `payment`, `invoice`, `amount`, `kind`, `dispute`. Money moved between a payment and an invoice. `dispute` is set when a bank moved it.

- Rows are only added, never edited. `amount` is signed: a negative row takes money back.
- `kind` is `payment` when the money was assigned as it was recorded, and `credit` when it was left over and used later, or moved to an [updated bill](calls.md#an-updated-bill). Money taken back carries the kind it was given with. Voiding an invoice gives back `credit` money and is refused while `payment` money is on it. For an updated bill it is refused with either.

### Credit

Credit is the money left on an account's payments after their invoices are paid. There is no separate credit record.

- `Payment.unused_amount` is the payment's amount less what is allocated and what went back. It is never below 0.
- `BillingAccount.credit_amount` is the sum of its payments' `unused_amount`. It cannot go below zero.
- Using credit takes from the oldest payment first, by `received_on`.
- When a payment is returned, invoices paid with credit from it open again too.
- Goodwill is credit the business gives. It is a payment with `method_kind` `goodwill` and works like any other unused payment, but nobody paid it. So its event is `credit.granted`, not `payment.cleared`, and it needs a reason. Returning it takes it back, with the event `credit.taken_back`.

### Balances

`balance_amount`, `unused_amount`, `shortfall_amount` and `credit_amount` are stored, but `services/ledger.py` always recomputes them from the allocation rows, credit notes, refunds and disputes, under one lock on the account. So are `credited_amount`, `refunded_amount` and `returned_amount`. They are never added to or subtracted from, so they cannot drift.

`written_off_amount` is the exception. `write_off` adds to it, later money or a credit note shrinks it, and voiding clears it. It cannot be rebuilt from the allocation rows.

### Money that goes back

`unused_amount - shortfall_amount = amount - allocations - refunded_amount - returned_amount`. One of the two on the left is always 0. This holds for every payment, in every state.

- `refunded_amount` is what the business sent back: its refunds, without the failed ones.
- `returned_amount` is what a bank took back: the `taken_amount` of its disputes. After staff return a payment it is the whole amount.
- `shortfall_amount` is what the payment lacks of what its invoices got. That happens when more was sent back than it had left, also when a bank takes back what was refunded before. A credit note takes from such a payment first.

Taking money back uses what the payment has left, then its allocations, newest first. What is missing after that is the shortfall. When a dispute is won, each invoice gets back what that dispute took from it, as far as it still owes that or it was written off. The rest comes off the shortfall, and then it is credit.

**Refund**, money sent back from an online payment: `uuid`, `account`, `payment`, `amount`, `currency`, `reason`, `source` (`staff`, `provider`), `status`, `provider_ref`, `failure_code`, `credit_refund`, `revision`. `source` says whether it was [sent from billing](providers.md#refunds) or [made at the provider](providers.md#money-sent-back-at-the-provider). Our `uuid` goes to the provider with it, so a refund is known again even when our own call got no answer. One without it was made there.

| `status` | Meaning |
|---|---|
| `created` | The provider has not confirmed it |
| `submitted` | On its way |
| `action_required` | The customer must fill in the provider's form first, for example to get a bank transfer back |
| `succeeded` | Sent. For some weeks it can still fail. |
| `failed` | It did not arrive, and the money is back on the payment |

The money is off the payment in every status but `failed`.

**CreditRefund**, a credit note and the refund of its money [in one step](calls.md#credit-and-refund-in-one-step): `account`, `invoice`, `currency`, `lines`, `credit_amount`, `refund_amount`, `reason`, `customer_note`, `state`, `credit_note`, `revision`. Its refunds point to it with `credit_refund`.

- `lines` and the two amounts are what was asked for and approved. They never change.
- `state` is `waiting`, `credited`, `canceled` or `closed`. Staff see `status`, which also says how the refund is doing:

| `status` | Meaning |
|---|---|
| `waiting` | For the goods. Nothing has moved. |
| `refunding` | Credited, and the refund is on its way |
| `refunded` | Done |
| `refund_failed` | Credited, but the money of at least one payment did not go. It can be tried again. |
| `canceled` | Dropped while it waited |
| `closed` | Its refund failed and nobody tries again. What was not sent stayed credit, or was paid back in another way. |

**Dispute**, money that a customer's bank took back or may take back: `uuid`, `provider`, `account`, `payment`, `provider_ref`, `kind` (`dispute`, `return`), `amount`, `taken_amount`, `currency`, `reason`, `status` (`open`, `won`, `lost`), `due_at`, `opened_at`, `closed_at`, `revision`.

- `kind` is `dispute` for a card payment the customer disputes, and `return` for a bank debit or transfer that came back, which is always `lost`.
- `amount` is what it is about. `taken_amount` is what is gone now: 0 while the bank only asks, and 0 again after a win.
- `due_at` is the last moment to answer, at the provider.
- `payment` is empty when nobody knows yet [which payment](providers.md#when-a-bank-takes-money-back) a returned bank transfer had paid. One transfer that had paid several has a row for each, with the same `provider_ref`.

**Payout**, money the provider sends to the business: `uuid`, `provider`, `provider_ref`, `amount` (below zero when it takes money), `currency`, `status` (`pending`, `paid`, `failed`), `arrives_on`, `contents` (`waiting`, `complete`, `mismatch`, `not_listed`). **PayoutItem**: `payout`, `provider_ref`, `kind` (`payment`, `refund`, `return`, `fee`, `other`), `payment`, `gross_amount`, `fee_amount`, `net_amount`. Only the [daily check](providers.md#the-daily-check) writes them.

- `contents` says whether the items are here: `waiting` not yet, `complete` all of them, and they add up, `mismatch` they do not, `not_listed` never, because somebody made the payout by hand at the provider.
- An item's `gross_amount` less its `fee_amount` is its `net_amount`, and those add up to the payout. Below zero the money left the business.
- `kind` is `payment` also for the money that leaves again when a bank debit fails. `return` is a dispute, or one that was won. `fee` is a fee of its own, not for one payment. `other` is anything else.
- `payment` is ours, and empty for a sale that billing did not make.

## Second approval

**ApprovalRequest**, a call that waits for a second person: `issuer`, `account` (empty for a limit change), `invoice` or `payment` when the call is about one, `kind`, `values`, `amount`, `refund_amount`, `currency`, `reason`, `state`, `expires_at`, `requested_by`, `requested_actor`, `decided_by`, `decided_actor`, `decided_at`, `decision_reason`, `error`, `result_id`, `request_key`, `fingerprint`, `revision`.

- `kind` is `manual_payment`, `goodwill`, `payment_return`, `refund`, `credit_note`, `credit_refund`, `discount`, `pending_item`, `invoice_issue`, `subscription_change` or `limit_change`. [Second approval](access.md#second-approval) says when each one waits.
- `values` is the input of the call. Nothing has moved and no money record exists yet. Approving runs the call again with this input, and checks everything again.
- `amount` is empty for a percent discount and a limit change. `refund_amount` is only set for a `credit_refund`: `amount` is what is credited then, and `refund_amount` what is sent back.
- `result_id` is the id of what the call made or changed: a payment, refund, credit note, credit with a refund, discount, waiting charge, invoice or issuer.
- `request_key` and `fingerprint` make a retry find the same request. Neither is ever returned or searchable.
- A `subscription_change` and its credit happen together, priced on the day it is approved. Each day there is less left to give back, so a lower amount is accepted. A higher one needs a new request.

| `status` | Meaning |
|---|---|
| `waiting` | Nobody has decided yet |
| `approved` | Done |
| `rejected` | Refused, or taken back by whoever asked |
| `failed` | Approved, but it was no longer possible or its amount had changed. `error` says why. Nothing moved. |
| `expired` | Nobody decided within 7 days |

`expired` is worked out from `expires_at` each time and never stored. The stored `state` stays `waiting`.

## Money through a provider

[providers.md](providers.md) explains how these work together, and what each attempt status means.

**BillingProvider**, an issuer's account at a payment provider: `uuid`, `issuer`, `kind`, `mode`, `is_active`, `account_ref`, `public_key`, `revision`. Secrets: `api_key`, `webhook_secret`.

- At most one active row per issuer and `mode`. A row has no group.
- `kind` names a [provider](providers.md) billing knows: `fake` or `stripe`.
- `account_ref` is the account the keys belong to at the provider. It is filled in when they are saved.
- `public_key` lets a project's page show the provider's [form](providers.md#a-payment-form-in-the-projects-page). It is not a secret. Only `set_keys` changes it.
- `checked_through` is how far the [daily check](providers.md#the-daily-check) has come, and empty before the first one.
- [Tax](calls.md#tax-interface) uses the keys of these rows too, also of one that is switched off.

**ProviderCustomer**, what a provider calls one of our accounts: `account`, `provider`, `is_guest`, `provider_ref`, `unplaced_amount`, `checked_at`, `revision`. An account has one of its own at a provider, and one for guests, who pay from a [pay link](calls.md#pay-links-and-printed-bills). So a guest never sees anything of the account. `unplaced_amount` is money sent by bank transfer that [no payment took](providers.md#bank-transfers). This row, and never client input, ties a provider's customer to ours. It has no endpoint.

**PaymentMethod**, a card or bank account the provider keeps: `uuid`, `account`, `provider`, `provider_ref`, `kind` (`card`, `bank`, `other`), `brand`, `last4`, `exp_month`, `exp_year`, `status` (`active`, `needs_action`, `removed`). `removed` is final.

**PaymentAttempt**, one try at paying an invoice: `uuid`, `account`, `invoice`, `provider`, `payment_method` (empty for a page), `customer` (whom the provider was asked to charge), `amount`, `currency`, `status`, `provider_ref`, `failure_code`, `source`, `instructions_url`, `received_amount`, `paid_with`, `brand`, `last4`, `expires_at`, `checked_at`, `revision`.

- An attempt is not money. A `Payment` is made only when the provider confirms it, and names the attempt.
- `status` is `created`, `action_required`, `submitted`, `unknown` or `held` while it is open, then `succeeded`, `failed` or `canceled`. At most one attempt per invoice is open, enforced by the database.
- `source` is `autopay` when [autopay](calls.md#autopay) made it, `guest` when it was started from a [pay link](calls.md#pay-links-and-printed-bills), `staff` when staff [used a bank transfer](providers.md#bank-transfers) that had arrived, and otherwise empty.
- `instructions_url` is set for a bank transfer: the provider's page with the bank details. `received_amount` is what arrived of it so far.
- `paid_with`, `brand` and `last4` are those of the [payment](#money-received). They are here first, once the provider knows them, so they can be shown while a bank debit is on its way, and after one that failed.
- `expires_at` is 30 minutes after it was made, 24 hours for autopay, and some days after the due date for a bank transfer. `checked_at` is when the provider was last asked.
- Money that arrives for a void or already paid invoice stays on the `Payment` as credit, and files an incident.

**ProviderEvent**, a signed webhook: `provider`, `event_ref`, `kind`, `object_kind`, `object_ref`, `status` (`received`, `done`, `ignored`, `held`), `error`. Unique on provider and event reference. It only says what to read again, so its body is not kept.

## History and accounting

**BillingEvent**: `uuid`, `issuer`, `account`, `invoice`, `payment`, `kind`, `user`, `actor`, `reason`, `data`, `request_key`, `fingerprint`, `sent_at`, `created`. One row for every write.

- It is the audit trail: what happened, when, why, and who did it. `user` is the person. `actor` also names the API key and the kind of sign-in. A plain group key has no `user`.
- `data` holds amounts, record ids, or the names of the fields that were edited. A change to a draft also keeps `values`, what was asked for: the line, the discount, or the shipping choice with its `ship_to`. Nothing else in it holds a name, an address or a note.
- Staff also get `actor_name`: the name of `user`, or `API key <id>`. It is empty when billing itself acted, and for a person who was erased. An approval request has `requested_by_name` and `decided_by_name` in the same way.
- When the issuer has an approval limit, `data.limit_amount` is what this call adds to the [day's total](access.md#second-approval). An issued invoice also has `data.lower_amount`, the part of it that lets the customer pay less. After an approval, `data.approval` is the id of the request, and `user` is whoever approved it.
- It is also the receipt for a retry. `request_key` is the caller's request ID, unique per account, and `fingerprint` is a hash of what was asked. Neither is ever returned or searchable.
- What a provider reports is written by `system`, without a `user`.
- `sent_at` is when every handler finished: the project's own, and billing's [email](calls.md#customer-emails) when it is on. It is set at once when nobody listens for that kind.
- [Events for projects](calls.md#events-for-projects) lists every kind.

**GuestLink**, a [pay link](calls.md#pay-links-and-printed-bills) to one invoice: `invoice`, `recipient`, `token_hash`, `can_pay`, `expires_at`, `revoked_at`, `user`, `actor`. No REST access.

- `recipient` is the address the link was sent to, and empty when someone passed it on by hand.
- `can_pay` is off on a link that is only for printing.
- `user` and `actor` are who asked for it, when the call was told. The view of a printed page takes its name from them.

**InvoiceView**, one time that someone [opened an invoice](calls.md#who-opened-an-invoice): `invoice`, `way` (`customer`, `link`, `print`, `staff`), `user`, `actor`, `link`, `recipient`, `ip`, `user_agent`. `created` is when. It is not an event: a `BillingEvent` is about a change.

- Every look is a row of its own. Nothing is counted together or changed later.
- `actor` says how the caller signed in, as on an event. It is empty on a `link`, because nobody signs in to one.
- `recipient` is the address the link was emailed to, so a forwarded email still shows the first one. It is empty on a link that someone passed on by hand.
- Staff see `actor_name`: the person, `API key <id>`, or else the `recipient`. It is empty when nobody knows. A key that is linked to a person shows that person, and the key is in `actor`.
- `user_agent` is the text the browser sends about itself, up to 500 characters, and `ip` is cut at 45. `link` is never returned or searchable.

**Notice**, one email about one event to one address: `event`, `account`, `invoice`, `recipient`, `sent_at`. Unique on event and recipient. Written before the [email](calls.md#customer-emails) goes out, and only by billing.

- `sent_at` is when the mail service took it. Without it nobody knows whether the email arrived, so it is never sent again by itself. Staff see `status` `sent` or `unknown`.
- `invoice` is empty on a receipt for several invoices, or for none, and on a refund when the invoice is void.
- `kind` is worked out from the event: `invoice`, `receipt`, `payment_failed` or `refund`.

**TaxRecord**, a sale, or a reversal of one, that a [tax service](calls.md#what-the-tax-service-is-told) must be told: `invoice`, `credit_note`, `provider`, `part`, `kind` (`sale`, `reversal`), `reference`, `calculation_ref`, `remote_ref`, `posted_at`, `status` (`waiting`, `recorded`, `failed`), `error`, `tried_at`. `reference` is unique.

- It is written in the transaction that issues, credits or voids the invoice, one for each part. Only billing writes it. A voided invoice has a reversal without a `credit_note`.
- `posted_at` is when it counts: the moment of issue for a sale, what the service answered for a reversal, and empty until then.
- `remote_ref` is what the service calls it.

**AccountingConnection**, an issuer's books in one [accounting system](accounting.md#a-connection): `issuer`, `kind` (today only `fake`, for tests), `mode`, `starts_on`, `is_active`, `revision`.

- One for each issuer, `kind` and `mode`, also while it is off. Only `starts_on` and `is_active` can be edited.
- Later, #14839: `company_ref`, `company_name`, `tax_mode`, `clearing_account`, `fee_account`, `default_income_account`, `code_map`, `closed_through`, `connected_by`, and the secrets `access_token` and `refresh_token`.

**AccountingLink**, one document at one connection: `connection`, `event`, `status` (`unknown`, `sent`, `failed`), `remote_ref`, `error`, `tried_at`.

- One for each connection and event. That is what [sends a document once](accounting.md#how-a-document-is-sent-once).
- `unknown` is being sent, or had no answer. `failed` was refused and waits for a person. A document without a link was never tried.
- `tried_at` is the last try, and for `sent` when it was sent.
- An [imported invoice](accounting.md#an-imported-invoice) is never sent. Its link is `sent` once the invoice was found there, and `remote_ref` is that one.
- Later, #14839: the status `needs_review`.

**RevenueRelease** (Later, #14840): `invoice_line`, `month`, `amount`, `direction` (`release`, `reverse`), `credit_note`, `status` (`pending`, `sent`), `link`. Unique on line, month, direction and credit note, with an empty credit note counting as a value. With it come `income_timing`, `income_account` and `deferred_account`.
