# Billing records

> Sections and fields marked **Later** are a design contract and do not exist yet. The number is the maestro task that adds them. Everything else is built. See [README.md](README.md).

## Shared rules

- Every record except `NumberSequence` has `id`, `created` and `modified`. Accounts, invoices, credit notes, payments and events also have a random `uuid`. Staff endpoints use `id`. Customers, guests and providers only ever see the `uuid`.
- `mode` is `test` or `live`. Test and live rows never mix in one account, invoice, payment or number sequence.
- Issuers, accounts, invoices, payments, discounts, waiting charges, shipping options and approval requests have a `revision`. It goes up on every change. A write that sends an old revision is refused. Creating or issuing an invoice does not change the account's revision, so it does not get in the way of someone recording a payment.
- Foreign keys use `PROTECT`, and nothing is ever deleted except a line taken off a draft. Only links to the person who acted do not protect: `BillingEvent.user`, and `requested_by` and `decided_by` on an approval request. Deleting that person empties them, and the `actor` stored beside them still holds the id. A group or user that has a billing account cannot be deleted either.
- Later records follow two more rules. A unique rule over a field that can be empty uses `nulls_distinct=False` or a partial constraint, because PostgreSQL otherwise allows duplicates. Provider keys use `MojoSecrets`, and no card or bank number is ever stored.

### Money and currency

- Money is a whole number in the currency's smallest unit, in a field ending `_amount`. That is cents for US dollars and euros. Some currencies have no smaller unit: 3500 in `JPY` is 3,500 yen. A page that shows money must use the currency's own number of decimals.
- Amounts are from 0 to 1,000,000,000,000. A payment, a fixed discount and a credit note are at least 1, and an allocation can be negative. Database checks also stop a balance, a credit or a write-off from going below zero.
- `currency` is a three-letter code in capitals. An account has exactly one, set when it is created and never changed. Its invoices and payments always use it. Billing never converts money.
- A customer billed in two currencies has two accounts, each with its own credit.

## Who is billing, and who pays

**BillingProvider** (Later, #14831): `slug`, `name`, `kind` (`stripe`, `fake`), `mode`, `is_active`, `account_ref`, `capabilities`, `last_checked_at`. Secrets: `api_key`, `webhook_secret`, `previous_webhook_secret` (kept for a short overlap during rotation).

**IssuerProfile**, a company that sends invoices: `slug`, `legal_name`, `address`, `email`, `timezone`, `currency`, `invoice_prefix`, `credit_prefix`, `terms_days`, `payment_instructions`, `second_approval_amount`, `is_active`, `revision`.

- `timezone` decides the issue date and when an invoice becomes overdue.
- `currency` is only the default for new accounts.
- `address` takes `line1`, `line2`, `city`, `region`, `postal_code` and `country`. So does every other address here.
- `second_approval_amount` is the amount from which a second person must approve. Empty means never. See [Second approval](access.md#second-approval).
- Later: `trading_name`, `phone`, `logo`, `footer`, `tax_ids` (#14832), `provider`, `card_max_amount`, `autopay_max_amount`, `ach_hold_days`, `return_origins` (web addresses a payment page may return to, #14831), `upgrade_when`, `change_timing`, `reminder_days` (#14834).

**NumberSequence**: `issuer`, `mode`, `kind` (`invoice`, `credit_note`), `next_number`. Unique on the first three. Locked last, inside the issue transaction, so numbers have no gaps. A number is the issuer's prefix and at least five digits, such as `INV-00001`. Test numbers start with `TEST-`.

**BillingAccount**, who pays one issuer in one currency: `uuid`, `issuer`, `group` or `user` (exactly one), `name`, `email`, `extra_emails`, `billing_address`, `shipping_address`, `currency`, `mode`, `terms_days`, `po_number`, `internal_notes`, `credit_amount`, `revision`.

- One account per issuer, payer, mode and currency.
- `extra_emails` holds up to 20 more addresses for billing email. `accounts.recipients(account)` returns them all without repeats.
- `terms_days` and `po_number` are the defaults for new invoices. Empty `terms_days` uses the issuer's.
- `shipping_address` is where goods go when an invoice with shipping names no `ship_to`. Without one, `billing_address` is used.
- `credit_amount` is the unused money on the account's payments. See [Credit](#credit).
- Later: `contact_name`, `phone`, `tax_ids` (#14832), `default_payment_method` (#14831), `customer_can_change_plan`, `customer_can_cancel` (off by default), `on_hold`, `hold_reason`, `status` (`active`, `closed`) (#14834). `allow_parent_access` and `parent_access_group`, the parent the staff member approved, have no task yet.

**AutopayConsent** (Later, #14831): `account`, `payment_method`, `max_amount`, `text`, `version`, `given_by`, `given_at`, `ip`, `revoked_at`, `revoke_reason`. Autopay is on only while one is active.

**ProviderCustomer** (Later, #14831): `account`, `provider`, `mode`, `provider_ref`. Unique on provider, mode and reference. This row, and never client input, ties a provider's customer to ours.

**TaxExemption** (Later, #14832): `account`, `region`, `reason`, `certificate_number`, `certificate_file`, `starts_on`, `expires_on`, `status` (`pending`, `approved`, `rejected`, `expired`), `approved_by`, `approved_at`. Only `approved` rows inside their dates count.

## What is sold

Discounts, waiting charges and shipping options are built. The rest is later, #14834.

**Plan**: `uuid`, `issuer`, `slug`, `family`, `name`, `description`, `interval` (`month`, `year`), `tax_category`, `accounting_code`, `is_public`, `is_active`, `metadata`.

**PlanPrice**: `plan`, `currency`, `unit_amount`, `starts_on`. Append-only. The newest row on or before the period start applies.

**Subscription**: `uuid`, `account`, `plan`, `quantity`, `custom_unit_amount`, `status` (`pending`, `active`, `past_due`, `ended`), `beneficiary_group` (a child group the payer covers), `starts_on`, `period_start`, `period_end`, `anchor_day`, `ends_on`, `cancel_at_period_end`, `ended_at`, `end_reason`, `reference`, `detail`, `revision`.

| Subscription move | When |
|---|---|
| `pending -> active` | The start date arrives |
| `active -> past_due` | One of its period invoices becomes overdue |
| `past_due -> active` | None of its period invoices is overdue |
| `pending`, `active` or `past_due -> ended` | The end date arrives, or staff end it. Final. |

A past-due subscription keeps billing. The project decides whether to end or suspend it.

**SubscriptionChange**: `subscription`, `from_plan`, `to_plan`, `from_quantity`, `to_quantity`, `kind` (`upgrade`, `downgrade`, `interval`, `forced`), `effective_on`, `status` (`awaiting_payment`, `scheduled`, `applied`, `canceled`), `invoice`, `credit_note`, `expires_at`, `requested_by`. At most one waiting change per subscription.

**Discount**, a discount an account keeps: `account`, `name`, `percent_bps` or `fixed_amount` (exactly one), `covers`, `starts_on`, `ends_on`, `next_invoice_only`, `used_on`, `reason`, `is_active`, `revision`.

- Every new draft of the account takes a copy of the discounts in force that day, in the issuer's time zone. So ending a discount later changes no draft and no invoice.
- `percent_bps` is hundredths of a percent, so `1000` is 10%.
- `covers` is a list of line kinds. Empty means `item` and `subscription`.
- `starts_on` and `ends_on` are the first and the last day it applies. Either can be empty. The last day can only be made sooner. For a longer discount, add a new one.
- With `next_invoice_only` it waits, and goes on the next invoice created with `include_pending`. `used_on` names that invoice. Voiding the invoice, or taking the discount off the draft, lets it wait again. So does issuing an invoice on which it took nothing off.
- A discount for one invoice can also be added straight to a draft. That one lives only on the draft and has no row here.
- Later, #14834: a discount for one subscription, and one that names its lines.

**PendingItem**, a charge that waits for the next invoice: `account`, `description`, `quantity`, `unit_amount`, `tax_category`, `detail`, `reason`, `line`, `is_active`, `revision`.

- The next invoice created with `include_pending` takes every waiting charge, each as a line of kind `charge`. `line` then names that line. Without `include_pending` they keep waiting, so an unrelated order never picks them up.
- Voiding the invoice, or taking the line off the draft, puts the charge back to waiting.
- A removed charge keeps its row, with `is_active` off, and is never billed.
- Later, #14834: `subscription`, `kind`, `period_start`, `period_end` and `reference`, and **PendingItemReduction** (`item`, `net_amount`, `period_start`, `period_end`, `change`, `actor`).

**ShippingOption**, a way to ship and how it is priced: `issuer`, `slug` (unique per issuer), `name`, `speed` (`standard`, `expedited`), `description`, `currency`, `rule` (`flat`, `quantity`, `weight`, `quoted`), `amount`, `unit_amount`, `free_over_amount`, `min_days`, `max_days`, `regions`, `tax_category`, `is_active`, `revision`.

- The [rule](pricing.md#shipping) decides the price. An option serves only accounts in its own `currency`, which is the issuer's unless another is sent.
- `regions` lists where it ships: `US` for a country, `US-CA` for a part of one. Empty means everywhere. Otherwise the address needs the two-letter `country`, and for a part also its code in `region`.
- A draft keeps its own copy. So changing an option, or switching it off, changes no draft and no invoice.
- Later: `accounting_code` (#14838).

## Invoices

**Invoice**: `uuid`, `account`, `issuer`, `mode`, `currency`, `state`, `number` (set at issue), `subtotal_amount`, `discount_amount`, `shipping_amount`, `total_amount`, `balance_amount`, `written_off_amount`, `credited_amount`, `discounts`, `shipping`, `ship_to`, `issued_on`, `due_on`, `reference`, `po_number`, `bill_to`, `issued_by_profile`, `customer_note`, `internal_notes`, `payment_instructions`, `revision`.

- `total_amount = subtotal_amount - discount_amount + shipping_amount`. `subtotal_amount` is the full price of every line but shipping, and `discount_amount` is what discounts take off those lines. `shipping_amount` is what shipping costs after its own discount.
- `discounts` and `shipping` are the draft's own copies of each discount and of the shipping option. Each discount has a `key` (its number on this invoice), `discount` (the id of the account's discount, or empty when it was given to this invoice only), `name`, `percent_bps`, `fixed_amount`, `covers` and `reason`. Only staff see these two fields.
- `ship_to` is where the goods go.
- `reference` is the project's own name for what was sold, such as an order number. Customers can see it.
- `bill_to` and `issued_by_profile` are copies of the customer's and the issuer's details, frozen at issue.
- `issued_on` is the date in the issuer's time zone. `due_on` is the date sent with the invoice or with `issue`, or else `issued_on` plus the payment terms.
- Only `reference`, `po_number`, `customer_note`, `internal_notes` and `payment_instructions` are plain edits. Lines, discounts, shipping and `ship_to` change through [calls](calls.md#built). Both are possible on a draft only.
- `balance_amount`, `written_off_amount` and `credited_amount` are stored, so lists can filter and sort on them.
- Later: `kind` (`purchase`, `recurring`, `change`), `period_start`, `period_end`, `billing_key`, `rebill_allowed`, `voided_at`, `void_reason`, `created_by` (today the `BillingEvent` rows say who, when and why), `tax_amount`, `tax_provider`, `tax_calculation_ref`, `tax_transaction_ref`, `tax_status`, `tax_facts` (#14832), `template_version` (#14836), `autopay_state` (`allowed`, `held`, `approved`, `blocked`), `autopay_reason`, `autopay_decided_by`, `autopay_decided_at` (#14831).
- Later, #14834: `billing_key` is unique per account among invoices that are not void. For a period it is `subscription uuid + period start`, so a repeated daily run cannot bill twice. The daily run also skips a period whose invoice was voided, until staff set `rebill_allowed`, when voiding or later.
- Later, #14832: `tax_facts` holds the business and customer tax numbers, place and date of supply, reverse-charge wording and exchange rate where a country needs them.

**InvoiceLine**: `invoice`, `position`, `kind`, `description`, `quantity` (up to four decimals, above zero), `unit_amount`, `list_amount`, `discount_amount`, `waived_amount`, `net_amount`, `discounts`, `tax_category`, `detail`.

- `kind` is `item` (the default), `subscription`, `charge` or `shipping`. It decides which discounts reach the line. A `shipping` line comes only from a shipping option.
- `list_amount` is `quantity x unit_amount`, rounded once per line with halves up. `waived_amount` is shipping that became free. `net_amount = list_amount - discount_amount - waived_amount`. The invoice total is the sum of the net amounts.
- `discounts` says which discount took what: `key`, `name` and `amount`.
- `tax_category` is free text from the project. Nothing reads it yet (#14832).
- `detail` is a small frozen copy from the project, such as asset tag, SKU and serial number. Customers can see it, so no secrets or internal notes. Limit 4 KB.
- Lines never change after issue. On a draft, the shipping line is always the last one and is made again on every change, so its `id` changes.
- Later: `tax_amount`, `tax_breakdown` (place, name, rate, amount), `zero_tax_reason`, `accounting_code`, `period_start`, `period_end`, `billed_days`, `period_days`, `income_timing` (`at_issue`, `over_period`), `income_account`, `deferred_account`, `subscription`, `change`, `reference`.

### Credit notes

A credit note is the only way to reduce an issued invoice. It is never edited.

**CreditNote**: `uuid`, `account`, `issuer`, `invoice`, `mode`, `currency`, `number`, `total_amount`, `reason`, `customer_note`, `issued_on`. **CreditNoteLine**: `credit_note`, `invoice_line`, `net_amount`.

- It credits part of some lines, or all that is left on every line. No line is credited beyond its `net_amount`.
- `number` comes from its own sequence, such as `CN-00001`. `issued_on` is the date in the issuer's time zone.
- It first lowers what the invoice still owes, a written-off part included. If more than that was credited, the rest was already paid. That money comes off the invoice and becomes the account's credit: goodwill first, then the newest payment.
- An invoice with a credit note cannot be voided. Credit the rest instead.
- Customers see the number, date, amount and `customer_note`. `reason` is for staff.
- Later: `tax_amount` and `tax_reversal_ref` (#14832), and `period_start` and `period_end` on a line, the days a forced credit covers (#14834).

### Invoice states

| Stored `state` | Meaning |
|---|---|
| `draft` | Can be edited. No number, owes nothing. Hidden from the customer. |
| `issued` | Final and numbered. |
| `void` | Cancelled. Keeps its number and owes nothing. A draft can be voided too, and never gets a number. |

`status` is what people see. It is worked out each time, never stored. The first match wins:

| `status` | When |
|---|---|
| `draft`, `void` | The state |
| `credited` | Credit notes cover the whole total, which is above zero. It never counts as paid. |
| `paid` | No balance and nothing written off. A zero-total invoice is paid at issue. |
| `written_off` | No balance, but some of it was written off. It never counts as paid. Customers see `closed`. |
| `overdue` | There is a balance and `due_on` has passed in the issuer's time zone |
| `part_paid` | There is a balance and some money has arrived |
| `open` | There is a balance and no money has arrived |

`balance_amount = total_amount - credited_amount - money applied - written_off_amount`. `paid_amount` in replies is the money applied, from payments and credit, goodwill included.

Filter lists on the stored fields, not on `status`. For example `state=issued&balance_amount__gt=0` lists what is owed, and `due_on__lt=<date>` narrows it to what is late.

Later: `processing` (a pending payment covers the balance) sits between `paid` and `overdue` (#14831), and `disputed` is a separate flag (#14833).

### Writing off

`write_off` stops expecting the rest of the balance. The invoice stays issued. If money arrives later, it can still be recorded against the invoice and shrinks the write-off. So does a credit note. If that later payment is returned, its part is owed again, not written off again.

## Money received

**Payment**: `uuid`, `account`, `method_kind` (`bank`, `check`, `cash`, `other`, `goodwill`), `amount`, `unused_amount`, `currency`, `state`, `reference`, `received_on`, `hold_until`, `revision`.

- One payment can pay several invoices of the same account.
- `reference` is staff only, for example a check number.
- `hold_until` says the money may still come back. The invoice counts as paid, but `funds_cleared` stays false until then. It is set when the payment is recorded and cannot be changed. To correct it, return the payment and record it again.
- Billing does not refuse a second payment that looks like the first, because two equal transfers on one day are normal. The request ID stops the same request from counting twice.
- Later: `attempt`, `mode`, `source` (`provider`, `manual`), `provider`, `provider_ref`, `cleared_at`, `available_on`, `fee_amount`, `net_amount`, `payout` (#14831), `returned_amount`, `returned_at`, `return_code`, `return_reason` (#14833), `recorded_by` (today on the `BillingEvent`). Unique on provider, mode and provider reference.

| `state` | Meaning | Pays an invoice? |
|---|---|---|
| `cleared` | Staff or an integration recorded money received | Yes |
| `returned` | The whole amount was taken back, for example a bounced check. Final. | No. Every invoice it paid opens again. |

**PaymentAllocation**: `payment`, `invoice`, `amount`, `kind`. Money moved between a payment and an invoice.

- Rows are only added, never edited. `amount` is signed: a negative row takes money back.
- `kind` is `payment` when the money was assigned as it was recorded, and `credit` when it was left over and used later. Money taken back carries the kind it was given with. Voiding an invoice gives back `credit` money and is refused while `payment` money is on it.

### Credit

Credit is the money left on an account's payments after their invoices are paid. There is no separate credit record.

- `Payment.unused_amount` is the payment's amount less what is allocated. It is 0 once returned.
- `BillingAccount.credit_amount` is the sum of its payments' `unused_amount`. It cannot go below zero.
- Using credit takes from the oldest payment first, by `received_on`.
- When a payment is returned, invoices paid with credit from it open again too.
- Goodwill is credit the business gives. It is a payment with `method_kind` `goodwill` and works like any other unused payment, but nobody paid it. So its event is `credit.granted`, not `payment.cleared`, and it needs a reason. Returning it takes it back, with the event `credit.taken_back`.

### Balances

`balance_amount`, `unused_amount` and `credit_amount` are stored, but `services/ledger.py` always recomputes them from the allocation rows and credit notes, under one lock on the account. So is `credited_amount`. They are never added to or subtracted from, so they cannot drift.

`written_off_amount` is the exception. `write_off` adds to it, later money or a credit note shrinks it, and voiding clears it. It cannot be rebuilt from the allocation rows.

## Second approval

**ApprovalRequest**, a call that waits for a second person: `issuer`, `account` (empty for a limit change), `invoice` or `payment` when the call is about one, `kind`, `values`, `amount`, `currency`, `reason`, `state`, `expires_at`, `requested_by`, `requested_actor`, `decided_by`, `decided_actor`, `decided_at`, `decision_reason`, `error`, `result_id`, `request_key`, `fingerprint`, `revision`.

- `kind` is `manual_payment`, `goodwill`, `payment_return`, `credit_note`, `discount`, `pending_item`, `invoice_issue` or `limit_change`. [Second approval](access.md#second-approval) says when each one waits.
- `values` is the input of the call. Nothing has moved and no money record exists yet. Approving runs the call again with this input, and checks everything again.
- `amount` is empty for a percent discount and a limit change.
- `result_id` is the id of what the call made or changed: a payment, credit note, discount, waiting charge, invoice or issuer.
- `request_key` and `fingerprint` make a retry find the same request. Neither is ever returned or searchable.
- Later: the kinds `refund` (#14833) and `forced_change` (#14834). A forced change and its credit happen together, priced on the approval day. If that price is higher than the amount approved, a new request is needed.

| `status` | Meaning |
|---|---|
| `waiting` | Nobody has decided yet |
| `approved` | Done |
| `rejected` | Refused, or taken back by whoever asked |
| `failed` | Approved, but it was no longer possible or its amount had changed. `error` says why. Nothing moved. |
| `expired` | Nobody decided within 7 days |

`expired` is worked out from `expires_at` each time and never stored. The stored `state` stays `waiting`.

## Money through a provider

Later. Attempts, saved methods and provider payments are #14831. Refunds, disputes and part returns are #14833.

**PaymentMethod**: `uuid`, `account`, `provider`, `provider_ref`, `kind` (`card`, `us_bank`, `other`), `brand`, `last4`, `exp_month`, `exp_year`, `holder_name`, `status` (`active`, `needs_action`, `removed`), `saved_by`, `saved_at`.

**PaymentAttempt**: `uuid`, `invoice`, `account`, `provider`, `mode`, `amount`, `currency`, `method_kind`, `payment_method`, `source` (`checkout`, `guest_link`, `autopay`, `staff`), `status` (`created`, `action_required`, `submitted`, `succeeded`, `failed`, `canceled`, `unknown`), `provider_ref`, `idempotency_key`, `failure_code`, `failure_message`, `retry_number`, `next_retry_at`, `created_by`. `expires_at`. At most one open attempt per invoice, enforced by the database. `created`, `action_required`, `submitted` and `unknown` are open. `unknown` is resolved by asking the provider, never by charging again.

- `created` and `action_required` attempts end after 30 minutes. Starting a new payment may end one sooner. Either way we first cancel it at the provider and confirm that.
- Voiding, crediting, using credit on, or recording a payment against an invoice first cancels its open attempt the same way. If the attempt is `submitted` or `unknown`, the change is refused with `payment_in_progress`.
- If money still clears for a void or already paid invoice, it stays on the payment as credit and raises an incident.

### States of a provider payment

| State | Meaning | Pays an invoice? |
|---|---|---|
| `pending` | Submitted, for example an ACH debit on its way | No. The invoice shows `processing`. |
| `cleared` | The provider confirms success | Yes |
| `returned` | The whole amount was taken back by the bank or lost in a dispute | No. The invoice reopens. |
| `failed` | Never succeeded | No |

- Only a fresh read from the provider moves a provider payment. A browser redirect or a webhook body never does.
- `cleared` ACH can still come back. `hold_until` lets a project delay shipping or service. It does not change whether the invoice is paid.
- `returned_amount` records how much was taken back. A part loss leaves the payment `cleared` and reopens only that amount. The state becomes `returned` when it reaches the full amount.
- Provider reads are applied under the account lock.

| Record | Allowed moves |
|---|---|
| Payment | `pending -> cleared`, `failed` or `returned`; `cleared -> returned`; `returned -> cleared` only when a loss is reversed |
| Refund | `submitted -> succeeded`, `failed` or `unknown`; `unknown -> succeeded` or `failed`; `succeeded -> failed` when the bank rejects it later |
| Dispute | `open -> won` or `lost`; `lost -> won` |

A reversed loss lowers `returned_amount` and puts the money back with new allocation rows. History is never edited.

**Refund**: `uuid`, `payment` (related name `refunds`), `credit_note`, `amount`, `currency`, `reason`, `source` (`staff`, `provider`), `status` (`submitted`, `succeeded`, `failed`, `unknown`), `provider_ref`, `idempotency_key`, `requested_by`, `approval`.

**Dispute**: `uuid`, `payment`, `provider_ref`, `amount`, `fee_amount`, `reason`, `status` (`open`, `won`, `lost`), `evidence_due_at`, `opened_at`, `closed_at`.

**Payout**: `uuid`, `provider`, `mode`, `provider_ref`, `amount`, `currency`, `status` (`pending`, `paid`, `failed`), `arrives_on`, `trace_ref`. **PayoutItem**: `payout`, `kind` (`payment`, `refund`, `dispute`, `fee`, `adjustment`), the source row, `gross_amount`, `fee_amount`, `net_amount`, `direction`. Items must add up to the payout before it is sent to accounting.

### Money rules for these parts

- A payment's `amount = net allocations + unused_amount + refunds + returned - shortfall`. `shortfall` is what is missing when a bank takes back money already refunded. This covers `cleared` and `returned` payments. A check runs daily.
- A refund spends only unused money from that payment. A goodwill payment can never be paid out as cash.
- New unused money on a payment first repays that payment's shortfall. A refund can never exceed the smaller of the payment's unused money and the account's credit.
- Creating a refund takes the money in the same transaction, before the provider is called. A failed refund gives it back.
- A refund is refused before `hold_until` or while the payment has an open dispute.
- A part return first takes unused money from that payment, then its allocations, newest first. Anything still missing is recorded as a shortfall.
- When a loss is reversed, the money first repays the shortfall, then goes back to the invoices the loss reopened, and only then becomes credit.
- Voiding an invoice also cancels its tax record and queues a reversal for accounting.
- An open dispute flags the invoice. A lost dispute returns that amount and reopens the balance.

## History and accounting

**ProviderEvent** (Later, #14831): `provider`, `mode`, `event_ref`, `kind`, `object_ref`, `received_at`, `status` (`received`, `done`, `ignored`, `failed`), `attempts`, `error`. Unique on provider, mode and event reference. A repeat is queued again unless it is `done` or `ignored`. Raw bodies are not kept.

**BillingEvent**: `uuid`, `issuer`, `account`, `invoice`, `payment`, `kind`, `user`, `actor`, `reason`, `data`, `request_key`, `fingerprint`, `created`. One row for every write.

- It is the audit trail: what happened, when, why, and who did it. `user` is the person. `actor` also names the API key and the kind of sign-in. A plain group key has no `user`.
- `data` holds amounts, record ids, or the names of the fields that were edited. A change to a draft also keeps `values`, what was asked for: the line, the discount, or the shipping choice with its `ship_to`. Nothing else in it holds a name, an address or a note.
- When the issuer has an approval limit, `data.limit_amount` is what this call adds to the day's total. After an approval, `data.approval` is the id of the request, and `user` is whoever approved it.
- It is also the receipt for a retry. `request_key` is the caller's request ID, unique per account, and `fingerprint` is a hash of what was asked. Neither is ever returned or searchable.
- Kinds today: `issuer.created`, `issuer.updated`, `account.created`, `account.updated`, `shipping_option.created`, `shipping_option.updated`, `invoice.created`, `invoice.updated`, `invoice.line_added`, `invoice.line_removed`, `invoice.discount_added`, `invoice.discount_removed`, `invoice.shipping_set`, `invoice.issued`, `invoice.credit_used`, `invoice.written_off`, `invoice.voided`, `credit_note.issued`, `discount.created`, `discount.ended`, `pending_item.created`, `pending_item.removed`, `payment.cleared`, `payment.returned`, `credit.granted`, `credit.taken_back`, `approval.requested`, `approval.approved`, `approval.rejected`, `approval.failed`.
- Later, #14831: the same rows are the outbox for [project events](calls.md#events-for-projects). Rows written before that must be marked as delivered first.

**GuestLink** (Later, #14836): `invoice`, `recipient`, `token_hash`, `expires_at`, `revoked_at`, `last_used_at`, `created_by`.

**Notice** (Later, #14836): `account`, `invoice`, `subscription`, `kind`, `recipient`, `due_on`, `status` (`queued`, `sending`, `sent`, `failed`, `unknown`), `provider_ref`. Unique on kind, target, recipient and due date. `unknown` is never sent again automatically.

**AccountingConnection** (Later, #14838): `issuer`, `kind` (`quickbooks`, `export`), `company_ref`, `company_name`, `mode`, `status`, `tax_mode`, `clearing_account`, `fee_account`, `default_income_account`, `deferred_account`, `code_map`, `closed_through`, `connected_by`. Secrets: `access_token`, `refresh_token`.

**AccountingLink** (Later, #14838): `connection`, `source_kind`, `source_id`, `remote_kind`, `remote_ref`, `remote_version`, `status` (`queued`, `sent`, `failed`, `unknown`, `needs_review`), `error`, `sent_at`. Unique on connection, source and remote kind.

**RevenueRelease** (Later, #14838): `invoice_line`, `month`, `amount`, `direction` (`release`, `reverse`), `credit_note`, `status` (`pending`, `sent`), `link`. Unique on line, month, direction and credit note, with an empty credit note counting as a value.
