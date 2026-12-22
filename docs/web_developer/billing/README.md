# Billing REST API

Billing accounts, invoices, recorded payments and account credit. Rules are in the [developer pages](../../django_developer/billing/README.md).

**What exists now**

| For | Endpoints |
|---|---|
| Staff and integrations | [`issuer`, `account`, `invoice`, `payment`, `event`](#record-endpoints) |
| Customers, read only | [`my/accounts`, `my/invoices`, `my/invoice/<uuid>`](#customer-endpoints) |

Everything marked **Later** is a design contract and does not exist yet.

## Basics

- Money is a whole number in the currency's smallest unit, always sent with `currency`. That is cents for US dollars and euros, but not every currency has a smaller unit: `3500` in `JPY` is 3,500 yen. Show it with the currency's own number of decimals.
- Only an issuer, and an account when it is created, accept a `currency`. Changing an issuer's affects new accounts only. Invoices and payments use their account's.
- Dates are `YYYY-MM-DD`. Send `hold_until` as ISO 8601 text with a time zone, such as `2026-12-15T00:00:00Z`. In replies it has the same format as `created` and `modified`, the usual django-mojo one.
- Staff records use the numeric `id`, like every other django-mojo model: `<endpoint>/<id>`, with `id` in each row. This fits `defineModel` in portal-mojo. Customers and guests only ever see `uuid`.
- Creating an invoice, recording a payment and every action need an `idempotency_key` (a UUID, new for each thing the person does). Repeating it returns the same record and does nothing more. In an action it goes inside the action's value. Creating an account or an issuer takes none: a repeat answers `already_exists`.
- Edits need `expected_revision`, the `revision` you loaded. A stale one returns 409 `record_changed`: reload and show the person what changed. In an action it also goes inside the value. When recording a payment it is the **account's** revision.
- Success is `{"status": true, "data": {...}}`. Lists add `count`, `start` and `size`.
- Errors are `{"status": false, "error": "plain message", "code": <HTTP status>}`. A refusal with a billing reason also has `error_code`, listed below. Ordinary framework refusals, such as a missing permission, have only `code`.
- Later: an action that needs a second person returns 200 with `data.approval` (`id`, `expires_at`). Nothing has moved yet.

| HTTP | `error_code` | Meaning |
|---|---|---|
| 400 | `invalid_field` | A value is missing, wrong or unknown. `error` says which. |
| 400 | `idempotency_key_required` | Send a request ID |
| 404 | `not_found` | On customer endpoints, also used for another customer's record. On a payment, an invoice that is not on that account. |
| 409 | `record_changed` | Someone else changed it. Reload. |
| 409 | `idempotency_conflict` | This request ID was used for something else |
| 409 | `wrong_state` | Not possible any more, for example editing an issued invoice |
| 409 | `already_exists` | This payer already has an account, or the issuer `slug` is taken |
| 422 | `over_limit` | More than the invoice owes, the payment has left, or the credit |

Later: `not_supported` (400), `payment_in_progress`, `hold_active`, `dispute_open` (409), `tax_unavailable`, `address_incomplete`, `card_declined` (422).

Without an `error_code`: 400 and 404 from the framework itself (such as a missing record on a record endpoint), 401 or 403 (not signed in, or no permission), 429 (too many requests) and 440 (sign in again).

### Integrating with an API key

Give the group's API key the billing permissions the integration needs, and call the same endpoints with `Authorization: apikey <token>`. The key reaches its own group's accounts and those of the groups below it.

| The integration needs to | Permission |
|---|---|
| Read accounts, invoices and payments | `view_billing` |
| Create accounts, create and issue invoices | `manage_billing` |
| Record payments and returns | `record_payments` |

For example, bill for an order and record the money received for it:

```
POST /api/billing/invoice
{"group": 12, "account": 34, "idempotency_key": "<uuid 1>", "reference": "ORDER-7",
 "lines": [{"description": "Setup", "quantity": 1, "unit_amount": 50000}]}

POST /api/billing/invoice/56
{"group": 12, "issue": {"idempotency_key": "<uuid 2>", "expected_revision": 1}}

GET /api/billing/account/34

POST /api/billing/payment
{"group": 12, "account": 34, "expected_revision": 1, "idempotency_key": "<uuid 3>",
 "amount": 50000, "method_kind": "bank", "received_on": "2026-12-01", "invoices": [{"invoice": 56}]}
```

Business-wide records, such as issuers, need a global permission, so a group key cannot list them. The business gives the integrator the issuer's `slug`, which the key sends when it creates an account. It is needed only when there is more than one active issuer. Later the same goes for plans and shipping options.

## Customer endpoints

Needs a signed-in person, or a group API key that holds the permission. The server finds the accounts. A `group` parameter never adds one.

| Endpoint | Purpose |
|---|---|
| `GET /api/billing/my/accounts` | Accounts this person can use |
| `GET /api/billing/my/invoices` | Issued and void invoices, newest first. `account=<uuid>` narrows it to one account. |
| `GET /api/billing/my/invoice/<uuid>` | One invoice or receipt |

- All three need `view_account_billing` on the caller's own membership of the group, or on the group's API key. A person's own account needs no permission. Staff permissions do not open these endpoints. A caller with nothing to see gets an empty list.
- Being a member of a parent group does not show a child group's bills. Add the person to the child group.
- Only `start`, `size` (at most 100, default 10) and `account` are read. `graph`, `sort`, `search`, filters and `download_format` have no effect.

### What customers see

This is the complete list. Anything else is staff only.

- **Account**: `uuid`, `name`, `mode`, `currency`, `credit_amount`
- **Invoice in a list**: `uuid`, `number`, `status`, `mode`, `currency`, `total_amount`, `balance_amount`, `issued_on`, `due_on`, `revision`
- **Full invoice**: the list fields plus `subtotal_amount`, `paid_amount`, `po_number`, `reference`, `bill_to` (`name`, `address`, `email`), `issuer` (`name`, `address`, `email`, `timezone`), `customer_note`, `payment_instructions`, `lines`, `payments`
- **Line**: `description`, `quantity`, `unit_amount`, `net_amount`, `detail`
- **Payment on an invoice**: `uuid`, `status`, `amount` (what it pays on this invoice), `currency`, `method_kind`, `received_on`. They add up to `paid_amount`. A returned payment is not listed.

| `status` | Show it as |
|---|---|
| `open` | To pay |
| `part_paid` | Partly paid |
| `overdue` | Overdue |
| `paid` | Paid |
| `closed` | Closed. Nothing more to pay, but it was not fully paid. |
| `void` | Cancelled |

An invoice with `mode` `test` is not a real bill. Mark it clearly.

### Later customer endpoints

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /api/billing/my/overview?account=` | `view_account_billing` | Balance, next invoice, plans |
| `GET /api/billing/my/subscriptions?account=` | `view_account_billing` | Plans |
| `GET /api/billing/my/methods?account=` | `view_account_billing` | Masked saved methods |
| `POST /api/billing/my/pay/<uuid>` | `pay_account_billing` | Start a payment. Body: `method_kind` or `method`, optional `amount` to pay part, except on an upgrade invoice. |
| `GET /api/billing/my/payment/<uuid>` | `view_account_billing` | Poll one payment |
| `POST /api/billing/my/approve_charge/<uuid>` | `pay_account_billing` | Allow an automatic charge that was held |
| `POST /api/billing/my/use_credit/<uuid>` | `pay_account_billing` | Use account credit |
| `POST /api/billing/my/save_method` | `pay_account_billing` | Start saving a method |
| `POST /api/billing/my/default_method/<uuid>` | `pay_account_billing` | Choose the default method |
| `POST /api/billing/my/remove_method/<uuid>` | `pay_account_billing` | Remove a method |
| `POST /api/billing/my/autopay` | `pay_account_billing` | `enabled`, `method`, `max_amount`, `consent_version` |
| `POST /api/billing/my/preview_change/<uuid>` | `change_account_plan` | Cost and date of a plan change |
| `POST /api/billing/my/change/<uuid>` | `change_account_plan` | Make the change |
| `POST /api/billing/my/cancel_change/<uuid>` | `change_account_plan` | Drop a waiting change |
| `GET /api/billing/my/covered` | `view_account_billing` in the child group | Plans a parent organization pays for |
| `POST /api/billing/my/cancel/<uuid>` | `change_account_plan` | End the plan at period end |

Later fields:

- **Account**: `can` (`view`, `pay`, `change_plan`, `cancel`), `autopay`, `autopay_max_amount`
- **Overview**: `balance_amount`, `overdue_amount`, `credit_amount`, `currency`, `next_invoice` (`date`, `estimated_amount`), `subscriptions`
- **Invoice in a list**: `disputed`, and the `status` `processing`
- **Full invoice**: `needs_approval` (an automatic charge is held), `discount_amount`, `shipping_amount`, `tax_amount`, `credited_amount`, `period_start`, `period_end`, `ship_to`, the issuer's tax numbers and logo, `shipping_name`, `tax_notes`, `credit_notes`
- **Line**: `kind`, `list_amount`, `discount_amount`, `waived_amount`, `tax_amount`, `taxes` (name, rate, amount), `zero_tax_reason`, `period_start`, `period_end`
- **Payment**: `last4`
- **Credit note**: `number`, `issued_on`, `total_amount`, `customer_note`
- **Subscription**: `uuid`, `plan` (`uuid`, `name`, `interval`), `quantity`, `unit_amount`, `currency`, `status`, `period_start`, `period_end`, `ends_on`, `scheduled_change` (`plan`, `quantity`, `effective_on`, `invoice`, `expires_at`), `revision`
- **Covered plan**: `plan` (`name`), `status`, `billed_to` (always "Your parent organization")
- **Payment method**: `uuid`, `kind`, `brand`, `last4`, `exp_month`, `exp_year`, `is_default`, `needs_action`

`POST my/pay` returns `payment`, `provider`, `publishable_key` and a short-lived `client_token`. When the provider hosts the page it returns `redirect_url` instead. Coming back from the provider proves nothing. Poll `my/payment/<uuid>` until it is `cleared`, `pending` or `failed`.

## Pay-by-link endpoints

Later.

No sign-in. The page reads the token from the URL fragment and sends it in the body.

| Endpoint | Body | Returns |
|---|---|---|
| `POST /api/billing/guest/invoice` | `token` | The full invoice shape without `uuid`, `payments[].uuid` and `payments[].last4` |
| `POST /api/billing/guest/pay` | `token`, `method_kind`, `idempotency_key` | The same as `my/pay`. Always the full balance. |
| `POST /api/billing/guest/payment` | `token`, `payment` | That payment's status, only if it began from this link |

## Record endpoints

These are standard django-mojo endpoints: `GET /api/billing/<record>` lists, `GET /api/billing/<record>/<id>` reads, `POST` to the list creates, and `POST /api/billing/<record>/<id>` edits or runs one action. Paging, sorting, filters and graphs work as in [Core](../core/README.md).

A permission held globally covers every account. One held on a group, by a member or an API key, covers that group's accounts and those below it. A member whose permission is on a group sends `group` when creating. An API key lists its own group unless it sends the `group` of one below it.

| Record | Read | Create and edit | Actions |
|---|---|---|---|
| `account` | `view_billing`, `manage_billing`, `record_payments` | `manage_billing` | None |
| `invoice` | `view_billing`, `manage_billing`, `record_payments` | `manage_billing`, edits on drafts only | `issue`, `void`, `write_off`, `use_credit`: `manage_billing` |
| `payment` | `view_billing`, `manage_billing`, `record_payments` | Create only, `record_payments` | `return_payment`: `record_payments` |
| `event` | `view_billing`, `manage_billing` | None | None |
| `issuer` | `view_billing`, `manage_billing` or `configure_billing`, global | `configure_billing`, global | None |

`billing` alone opens none of these. Nothing can be deleted.

### Accounts and issuers

`POST account` takes `group` or `user` (not both), `name`, and optionally `issuer` (its `slug`, needed when more than one is active), `currency`, `mode` (`live` or `test`), `email`, `extra_emails`, `billing_address`, `terms_days`, `po_number` and `internal_notes`. An unknown field is refused. One payer has one account per issuer, mode and currency.

`POST account/<id>` edits `name`, `email`, `extra_emails`, `billing_address`, `terms_days`, `po_number` and `internal_notes`, with `expected_revision`.

`POST issuer` needs `slug` and `legal_name`. It also takes `address`, `email`, `timezone`, `currency`, `invoice_prefix`, `credit_prefix`, `terms_days`, `payment_instructions` and `is_active`. Without them, `timezone` is `UTC`, `currency` is `USD`, `invoice_prefix` is `INV-`, `credit_prefix` is `CN-`, `terms_days` is 30 and `is_active` is true. `POST issuer/<id>` edits the same fields, with `expected_revision`. Here an unknown field is ignored, not refused.

An address takes `line1`, `line2`, `city`, `region`, `postal_code` and `country`, and is replaced as a whole. `null` clears an optional field. On an issuer, a `null` `timezone`, `currency`, prefix or `terms_days` goes back to its default. Send an empty prefix for no prefix.

### Invoices

`POST invoice` creates a draft. It takes `account`, `idempotency_key` and `lines`, and optionally `reference`, `po_number`, `due_on`, `customer_note`, `internal_notes` and `payment_instructions`. Each line has `description`, `quantity`, `unit_amount` and `detail`. An unknown field is refused.

`POST invoice/<id>` with `expected_revision` edits `reference`, `po_number`, `customer_note`, `internal_notes` and `payment_instructions` of a draft. To change the lines, void the draft and create a new one.

| Action | Value, besides `idempotency_key` and `expected_revision` | Result |
|---|---|---|
| `issue` | Optional `due_on`, not before today in the issuer's time zone | Dated, numbered and final. Blank `payment_instructions` are filled from the issuer's. |
| `void` | `reason` | Cancelled. Refused while a payment is on it. Credit used on it goes back. |
| `write_off` | `reason` | The rest of the balance is no longer expected |
| `use_credit` | Optional `amount` | Paid from the account's credit, as much as possible without `amount` |

One invoice also has its `lines`, and one invoice or payment has its `allocations`: `invoice_id`, `payment_id`, `amount` and `kind` (`payment`, or `credit` for money left over earlier). A negative `amount` is money taken back.

Rows carry `state` (`draft`, `issued`, `void`) and `status` (`draft`, `open`, `part_paid`, `overdue`, `paid`, `written_off`, `void`), plus `total_amount`, `paid_amount`, `balance_amount` and `written_off_amount`. `status` and `paid_amount` are worked out for each reply, so lists cannot filter on them. Use `state=issued&balance_amount__gt=0` for what is owed, and add `due_on__lt=<today>` for what is overdue.

### Payments

`POST payment` records money already received. It takes `account`, `expected_revision` (the account's), `idempotency_key`, `amount`, `method_kind` (`bank`, `check`, `cash`, `other`) and `received_on`, and optionally `reference`, `hold_until` and `invoices`.

- `invoices` is a list of `{"invoice": <id>, "amount": <n>}`, paid in that order. Without `amount` an invoice takes what it still owes, or what the payment has left.
- What is not assigned stays as the account's credit: `unused_amount` on the payment, `credit_amount` on the account.
- `hold_until` is for money that may still come back. The invoice shows `paid`, but the project should wait before shipping. It cannot be changed later.
- An unknown field is refused, so a misspelled `hold_until` cannot be missed.

`POST payment/<id>` with `{"return_payment": {"idempotency_key": "...", "expected_revision": 2, "reason": "Bounced"}}` takes the whole payment back. `expected_revision` is the payment's own `revision`, which starts at 2. Every invoice it paid opens again, including any paid with credit from it.

### Edits and actions

- An action is posted to the record as one key, as above. Send one action at a time and no other fields with it, except `group`. A reason is up to 500 characters. An unknown field inside the action is refused.
- An action returns the whole record as it is now, so a portal can update its row from the reply.
- In a plain edit, a blocked or unknown field is ignored, as on every django-mojo endpoint.
- Recording or returning a payment, and creating or changing an issuer, ask a signed-in person for a recent login (440). API keys are not asked.

### Events

`event` is the history of every change. A list row has `kind`, `created`, `user_id` and `reason`. One event, or a list with `graph=default`, names that id `user`, and adds `actor` (names the API key when one was used) and `data`. Filter it with `account`, `invoice` or `payment`.

These replies hold internal notes and staff names, so never show them to customers.

### Later records and actions

| Record | Read | Create and edit | Actions |
|---|---|---|---|
| `account` | | | `hold`, `release_hold`, `close`, `stop_autopay`, `set_parent_access`: `manage_billing`. `grant_credit`: `record_payments`. |
| `invoice` | | | `add_line`, `remove_line`, `add_discount`, `send`, `credit`, `rebill`, `create_link`, `revoke_links`: `manage_billing` |
| `subscription` | `view_billing` | Create only, `manage_billing` | `change` (with `preview`), `force_change`, `cancel_change`, `cancel`: `manage_billing` |
| `discount` | `view_billing` | Create only, `manage_billing` | `end`: `manage_billing` |
| `pending_item` | `view_billing` | Create only, `manage_billing` | `remove`: `manage_billing` |
| `payment` | | | `refund`: `refund_payments`. `return_payment` stays for manual payments only. |
| `tax_exemption` | `view_billing` | Create only, `manage_billing` | `approve`, `reject`: `manage_billing` |
| `approval` | `view_billing` | None | `approve`, `reject`: `approve_money`, and not whoever asked |
| `credit_note`, `attempt`, `refund`, `dispute`, `notice` | `view_billing` | None | None |
| `plan` | `view_billing`, global | `manage_billing`, global | `add_price`: `manage_billing`, global |
| `shipping_option` | `view_billing`, global | `manage_billing`, global | None |
| `payout`, `accounting_link` | `view_billing`, global | None | None |
| `issuer` | | | `change_approval_limit`: `configure_billing`, global |
| `provider`, `accounting` | `configure_billing`, global | `configure_billing`, global | `set_keys` (provider) and `connect`, `disconnect` (accounting): `configure_billing`, global |

`manage_billing` can also read wherever `view_billing` can. Refunds, goodwill credit, approvals and the later `configure_billing` changes also ask for a recent login. Someone who can refund but not read should also be given `view_billing` to find the payment.

Two later endpoints are not records:

| Endpoint | Permission |
|---|---|
| `GET /api/billing/summary` | `view_billing` |
| `POST /api/billing/preview` | `manage_billing` |

Staff can stop autopay but never start it, and cannot choose a customer's payment method.

Later replies add provider references, fees, payout, notice history and accounting state. They never include provider secrets, link tokens or their hashes, `client_token`, consent address or full tax certificates. A certificate file opens through a separate, logged download.

## Webhooks

Later.

`POST /api/billing/webhook/<provider uuid>` is for the provider only. It needs a valid signature on the raw body, answers quickly and does its work in a job.
