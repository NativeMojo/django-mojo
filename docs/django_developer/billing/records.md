# Billing records

> Design contract. Not built yet. See [README.md](README.md).

## Shared rules

- Every record has `id`, `created`, `modified` and a random `uuid`. The standard record endpoints use `id`. Customers, guests, events and providers only ever see the `uuid`.
- Money is a big integer in the smallest unit, in a field ending `_amount`. Database checks keep it within 0 and 1,000,000,000,000.
- `currency` is a three-letter code, fixed once money is recorded.
- `mode` is `test` or `live`. Test and live rows never mix in one invoice, payment, payout or number sequence.
- Every record that can be edited or acted on has a `revision`. It goes up on every change. A write that sends an old revision is refused.
- Foreign keys to financial rows use `PROTECT`. Financial rows are never deleted.
- A unique rule over a field that can be empty uses `nulls_distinct=False` or a partial constraint, because PostgreSQL otherwise allows duplicates.
- Provider keys use `MojoSecrets`. No card or bank number is ever stored.

## Who is billing, and who pays

**BillingProvider**: `slug`, `name`, `kind` (`stripe`, `fake`), `mode`, `is_active`, `account_ref`, `capabilities`, `last_checked_at`. Secrets: `api_key`, `webhook_secret`, `previous_webhook_secret` (kept for a short overlap during rotation).

**IssuerProfile**: `uuid`, `slug`, `legal_name`, `trading_name`, `address`, `email`, `phone`, `logo`, `tax_ids`, `timezone`, `currency`, `provider`, `invoice_prefix`, `credit_prefix`, `terms_days`, `payment_instructions`, `footer`, `upgrade_when`, `change_timing`, `reminder_days`, `card_max_amount`, `autopay_max_amount`, `ach_hold_days`, `second_approval_amount`, `return_origins` (web addresses a payment page may return to), `is_active`.

**NumberSequence**: `issuer`, `mode`, `kind` (`invoice`, `credit_note`), `next_number`. Unique on the first three. Locked last, inside the issue transaction, so numbers have no gaps.

**BillingAccount**: `uuid`, `issuer`, `group` or `user` (exactly one), `name`, `contact_name`, `email`, `extra_emails`, `phone`, `billing_address`, `shipping_address`, `currency`, `mode`, `terms_days`, `po_number`, `tax_ids`, `default_payment_method`, `allow_parent_access`, `customer_can_change_plan`, `customer_can_cancel` (off by default), `on_hold`, `hold_reason`, `status` (`active`, `closed`), `internal_notes`, `revision`. Two partial unique rules: issuer, group, mode and currency, and issuer, user, mode and currency. `parent_access_group` holds the parent the staff member approved.

**AutopayConsent**: `account`, `payment_method`, `max_amount`, `text`, `version`, `given_by`, `given_at`, `ip`, `revoked_at`, `revoke_reason`. Autopay is on only while one is active.

**ProviderCustomer**: `account`, `provider`, `mode`, `provider_ref`. Unique on provider, mode and reference. This row, and never client input, ties a provider's customer to ours.

**TaxExemption**: `account`, `region`, `reason`, `certificate_number`, `certificate_file`, `starts_on`, `expires_on`, `status` (`pending`, `approved`, `rejected`, `expired`), `approved_by`, `approved_at`. Only `approved` rows inside their dates count.

## What is sold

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

**Discount**: `uuid`, `issuer`, `account` (always set), `scope` (`account`, `subscription`, `invoice`), `subscription` or `invoice` when the scope is one of those, `name`, `percent_bps` or `fixed_amount` (exactly one), `currency`, `covers`, `line_refs`, `starts_on`, `ends_on`, `reason`, `created_by`, `is_active`.

**PendingItem**: `account`, `subscription`, `kind`, `description`, `quantity`, `unit_amount`, `currency`, `tax_category`, `accounting_code`, `period_start`, `period_end`, `reference`, `detail`, `invoice` (set once billed), `created_by`. **PendingItemReduction**: `item`, `net_amount`, `period_start`, `period_end`, `change`, `actor`. Holds charges for the next invoice.

**ShippingOption**: `issuer`, `slug`, `name`, `speed` (`standard`, `expedited`), `description`, `amount`, `currency`, `free_over_amount`, `min_days`, `max_days`, `regions`, `tax_category`, `accounting_code`, `is_active`.

## Invoices

**Invoice**: `uuid`, `account`, `issuer`, `mode`, `number` (set at issue), `state`, `kind` (`purchase`, `recurring`, `change`), `currency`, `subtotal_amount`, `discount_amount`, `shipping_amount`, `tax_amount`, `total_amount`, `issued_at`, `due_on`, `period_start`, `period_end`, `billing_key`, `reference`, `po_number`, `bill_to`, `ship_to`, `issued_by_profile`, `shipping_option`, `customer_note`, `internal_notes`, `payment_instructions`, `tax_provider`, `tax_calculation_ref`, `tax_transaction_ref`, `tax_status`, `tax_facts`, `template_version`, `voided_at`, `void_reason`, `rebill_allowed`, `autopay_state` (`allowed`, `held`, `approved`, `blocked`), `autopay_reason`, `autopay_decided_by`, `autopay_decided_at`, `created_by`, `revision`.

- `bill_to`, `ship_to` and `issued_by_profile` are copies frozen at issue.
- `billing_key` is unique per account among invoices that are not void. For a period it is `subscription uuid + period start`, so a repeated daily run cannot bill twice. The daily run also skips a period whose invoice was voided, until staff set `rebill_allowed`, when voiding or later.
- `tax_facts` holds the business and customer tax numbers, place and date of supply, reverse-charge wording and exchange rate where a country needs them.

**InvoiceLine**: `invoice`, `position`, `kind` (`subscription`, `item`, `charge`, `shipping`), `description`, `quantity`, `unit_amount`, `list_amount`, `discount_amount`, `waived_amount` (free shipping), `net_amount`, `tax_amount`, `tax_category`, `tax_breakdown` (place, name, rate, amount), `zero_tax_reason`, `accounting_code`, `period_start`, `period_end`, `billed_days`, `period_days`, `income_timing` (`at_issue`, `over_period`), `income_account`, `deferred_account`, `subscription`, `change`, `reference`, `detail`.

- `net = list - discount - waived`. Totals on the invoice equal the sum of its lines.
- `detail` is a small frozen copy from the project, such as asset tag, SKU and serial number. Customers can see it, so no secrets or internal notes. Limit 4 KB.
- Lines cannot change after issue.

**InvoiceLineDiscount**: `line`, `discount`, `name`, `amount`. Frozen at issue.

**CreditNote**: `uuid`, `invoice`, `number`, `reason`, `customer_note`, `net_amount`, `tax_amount`, `total_amount`, `issued_at`, `tax_reversal_ref`, `created_by`, `approval`. **CreditNoteLine**: `credit_note`, `invoice_line`, `net_amount`, `tax_amount`, `period_start`, `period_end` (the days a forced credit covers).

### Invoice states

| Stored state | Meaning |
|---|---|
| `draft` | Can be edited. No number. Hidden from the customer. |
| `issued` | Final and numbered. |
| `void` | Cancelled with no cleared or pending payment and no open attempt. Keeps its number. |

Shown status is worked out, never stored: `draft`, `void`, `paid`, `processing` (a pending payment covers the balance), `overdue`, `part_paid`, `open`. The first match in that order wins, and `disputed` is a separate flag.

`balance = total - credit notes - active allocations`. An invoice is **paid** only when it is issued and its balance is zero. A zero-total invoice is paid at issue.

## Money received

**PaymentMethod**: `uuid`, `account`, `provider`, `provider_ref`, `kind` (`card`, `us_bank`, `other`), `brand`, `last4`, `exp_month`, `exp_year`, `holder_name`, `status` (`active`, `needs_action`, `removed`), `saved_by`, `saved_at`.

**PaymentAttempt**: `uuid`, `invoice`, `account`, `provider`, `mode`, `amount`, `currency`, `method_kind`, `payment_method`, `source` (`checkout`, `guest_link`, `autopay`, `staff`), `status` (`created`, `action_required`, `submitted`, `succeeded`, `failed`, `canceled`, `unknown`), `provider_ref`, `idempotency_key`, `failure_code`, `failure_message`, `retry_number`, `next_retry_at`, `created_by`. `expires_at`. At most one open attempt per invoice, enforced by the database. `created`, `action_required`, `submitted` and `unknown` are open. `unknown` is resolved by asking the provider, never by charging again.

- `created` and `action_required` attempts end after 30 minutes. Starting a new payment may end one sooner. Either way we first cancel it at the provider and confirm that.
- Voiding, crediting, using credit on, or recording a payment against an invoice first cancels its open attempt the same way. If the attempt is `submitted` or `unknown`, the change is refused with `payment_in_progress`.
- If money still clears for a void or already paid invoice, it becomes `overpayment` credit and raises an incident.

**Payment**: `uuid`, `account`, `attempt`, `mode`, `source` (`provider`, `manual`), `method_kind`, `provider`, `provider_ref`, `amount`, `currency`, `state`, `received_on`, `cleared_at`, `returned_at`, `return_code`, `fee_amount`, `net_amount`, `available_on`, `hold_until`, `returned_amount`, `return_reason`, `payout`, `reference`, `recorded_by`, `approval`. Unique on provider, mode and provider reference.

### Payment states

| State | Meaning | Pays an invoice? |
|---|---|---|
| `pending` | Submitted, for example an ACH debit on its way | No. The invoice shows `processing`. |
| `cleared` | The provider confirms success, or staff record money received | Yes |
| `returned` | The whole amount was taken back by the bank or lost in a dispute | No. The invoice reopens. |
| `failed` | Never succeeded | No |

- Only a fresh read from the provider moves a provider payment. A browser redirect or a webhook body never does.
- `cleared` ACH can still come back. `hold_until` lets a project delay shipping or service. It does not change whether the invoice is paid.
- `returned_amount` records how much was taken back. A part loss leaves the payment `cleared` and reopens only that amount. The state becomes `returned` when it reaches the full amount.
- Provider reads are applied while the payment row is locked.

| Record | Allowed moves |
|---|---|
| Payment | `pending -> cleared`, `failed` or `returned`; `cleared -> returned`; `returned -> cleared` only when a loss is reversed |
| Refund | `submitted -> succeeded`, `failed` or `unknown`; `unknown -> succeeded` or `failed`; `succeeded -> failed` when the bank rejects it later |
| Dispute | `open -> won` or `lost`; `lost -> won` |

A reversed loss lowers `returned_amount` and adds the money back as a new `reversal` entry. History is never edited.

**PaymentAllocation**: `invoice`, `payment` or `credit_entry` (exactly one), `amount`. **AllocationRelease**: `allocation`, `amount`, `reason`, `credit_note`, `created`. Append-only. Active amount is `amount` less its releases.

**CreditEntry**: an append-only account credit ledger. `source` (the entry this one draws from), `account`, `currency`, `amount` (the one signed money field), `kind` (`overpayment`, `credit_note`, `goodwill`, `used`, `released`, `refunded`, `returned`, `reversal`, `correction`), `is_cash`, `payment`, `invoice`, `credit_note`, `refund`, `reason`, `created_by`, `approval`. Every entry that takes credit away names its `source`. Goodwill is used first, then the oldest cash. `is_cash` follows the source and never changes. The balance is the sum. It goes below zero only when a bank takes back money already spent as credit. Then credit cannot be used until staff resolve it.

**Refund**: `uuid`, `payment` (related name `refunds`), `credit_note`, `amount`, `currency`, `reason`, `source` (`staff`, `provider`), `status` (`submitted`, `succeeded`, `failed`, `unknown`), `provider_ref`, `idempotency_key`, `requested_by`, `approval`.

**ApprovalRequest**: `issuer`, `account`, `kind` (`refund`, `manual_payment`, `payment_return`, `goodwill`, `credit_note`, `forced_change`, `limit_change`), `amount`, `currency`, `payload` (frozen input), `reason`, `requested_by`, `requested_by_key`, `status` (`waiting`, `approved`, `rejected`, `expired`, `failed`), `decided_by`, `decided_by_key`, `decided_at`, `expires_at` (7 days), `result_ref`. No money record exists until it is approved. Approval checks everything again under the normal locks before doing the work. A forced change and its credit happen together, priced on the approval day. If that price is higher than the amount approved, a new request is needed.

**Dispute**: `uuid`, `payment`, `provider_ref`, `amount`, `fee_amount`, `reason`, `status` (`open`, `won`, `lost`), `evidence_due_at`, `opened_at`, `closed_at`.

**Payout**: `uuid`, `provider`, `mode`, `provider_ref`, `amount`, `currency`, `status` (`pending`, `paid`, `failed`), `arrives_on`, `trace_ref`. **PayoutItem**: `payout`, `kind` (`payment`, `refund`, `dispute`, `fee`, `adjustment`), the source row, `gross_amount`, `fee_amount`, `net_amount`, `direction`. Items must add up to the payout before it is sent to accounting.

### Money rules

- A payment's `amount = active allocations + unused credit from it + credit from it used elsewhere + refunds + returned - shortfall`. `shortfall` is the negative credit left when a bank takes back money already spent or refunded. This covers `cleared` and `returned` payments. A check runs daily.
- A credit note lowers the invoice first. If the invoice was already paid, the extra is released and becomes account credit: goodwill first, which stays goodwill, then the newest cash.
- A refund spends only unused cash credit from that payment. Goodwill credit can never be paid out as cash.
- New credit from a payment first repays that payment's shortfall. A refund or use of credit can never exceed the smaller of the source's unused credit and the account's balance.
- Creating a refund takes the credit in the same transaction, before the provider is called. A failed refund gives it back.
- A refund is refused before `hold_until` or while the payment has an open dispute.
- A returned amount first takes unused credit from that payment, then its active allocations, newest first. Anything still missing is recorded as negative credit.
- When a loss is reversed, the money first repays the shortfall, then goes back to the invoices the loss reopened, and only then becomes credit.
- Voiding an invoice gives back credit used on it, frees its pending items, cancels its tax record or reverses what is left after credit notes, and queues a reversal for accounting.
- An open dispute flags the invoice. A lost dispute returns that amount and reopens the balance.

## History and accounting

**ProviderEvent**: `provider`, `mode`, `event_ref`, `kind`, `object_ref`, `received_at`, `status` (`received`, `done`, `ignored`, `failed`), `attempts`, `error`. Unique on provider, mode and event reference. A repeat is queued again unless it is `done` or `ignored`. Raw bodies are not kept.

**BillingEvent**: `uuid`, `account`, `kind`, `invoice`, `subscription`, `payment`, `actor`, `actor_api_key`, `actor_kind` (`staff`, `customer`, `guest`, `system`, `provider`), `data`, `created`. Append-only audit trail, and the outbox for project events. `data` lists identifiers and amounts only.

**IdempotencyRecord**: `actor_key`, `operation`, `key`, `fingerprint`, `result_ref`. Unique on the first three.

**GuestLink**: `invoice`, `recipient`, `token_hash`, `expires_at`, `revoked_at`, `last_used_at`, `created_by`.

**Notice**: `account`, `invoice`, `subscription`, `kind`, `recipient`, `due_on`, `status` (`queued`, `sending`, `sent`, `failed`, `unknown`), `provider_ref`. Unique on kind, target, recipient and due date. `unknown` is never sent again automatically.

**AccountingConnection**: `issuer`, `kind` (`quickbooks`, `export`), `company_ref`, `company_name`, `mode`, `status`, `tax_mode`, `clearing_account`, `fee_account`, `default_income_account`, `deferred_account`, `code_map`, `closed_through`, `connected_by`. Secrets: `access_token`, `refresh_token`.

**AccountingLink**: `connection`, `source_kind`, `source_id`, `remote_kind`, `remote_ref`, `remote_version`, `status` (`queued`, `sent`, `failed`, `unknown`, `needs_review`), `error`, `sent_at`. Unique on connection, source and remote kind.

**RevenueRelease**: `invoice_line`, `month`, `amount`, `direction` (`release`, `reverse`), `credit_note`, `status` (`pending`, `sent`), `link`. Unique on line, month, direction and credit note, with an empty credit note counting as a value.
