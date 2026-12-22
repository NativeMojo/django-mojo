# Billing REST API

Billing accounts, invoices, discounts, shipping, credit notes, recorded payments and account credit. Rules are in the [developer pages](../../django_developer/billing/README.md).

**What exists now**

| For | Endpoints |
|---|---|
| Staff and integrations | [`issuer`, `account`, `invoice`, `payment`, `discount`, `pending_item`, `shipping_option`, `credit_note`, `approval`, `event`](#record-endpoints) and [`preview`](#preview) |
| Customers, read only | [`my/accounts`, `my/invoices`, `my/invoice/<uuid>`](#customer-endpoints) |

Everything marked **Later** is a design contract and does not exist yet.

## Basics

- Money is a whole number in the currency's smallest unit, always sent with `currency`. That is cents for US dollars and euros, but not every currency has a smaller unit: `3500` in `JPY` is 3,500 yen. Show it with the number of decimals ISO 4217 gives the currency. Keep that in a small table of your own: `Intl` in the browser shows none for some currencies that have two, such as `HUF` and `IDR`.
- Only an issuer, a shipping option, and an account when it is created, accept a `currency`. Changing an issuer's affects new accounts only. Everything else uses its account's.
- Dates are `YYYY-MM-DD`. Send `hold_until` as ISO 8601 text with a time zone, such as `2026-12-15T00:00:00Z`. In replies it has the same format as `created` and `modified`, the usual django-mojo one.
- Staff records use the numeric `id`, like every other django-mojo model: `<endpoint>/<id>`, with `id` in each row. This fits `defineModel` in portal-mojo. Customers and guests only ever see `uuid`.
- Creating an invoice, a discount or a waiting charge, recording a payment and every action need an `idempotency_key` (a UUID, new for each thing the person does). Repeating it returns the same record and does nothing more. In an action it goes inside the action's value. Creating an account, an issuer or a shipping option takes none: a repeat answers `already_exists`.
- Edits need `expected_revision`, the `revision` you loaded. A stale one returns 409 `record_changed`: reload and show the person what changed. In an action it also goes inside the value. When recording a payment it is the **account's** revision.
- Success is `{"status": true, "data": {...}}`. Lists add `count`, `start` and `size`.
- Errors are `{"status": false, "error": "plain message", "code": <HTTP status>}`. A refusal with a billing reason also has `error_code`, listed below. Ordinary framework refusals, such as a missing permission, have only `code`.
- A call that needs a second person also answers 200, but `data` holds only `approval`, never the record or its `id`. Nothing has moved yet. Look for `data.approval` before you use `data` as a row. See [Second approval](#second-approval).

| HTTP | `error_code` | Meaning |
|---|---|---|
| 400 | `invalid_field` | A value is missing, wrong or unknown. `error` says which. |
| 400 | `idempotency_key_required` | Send a request ID |
| 403 | `own_request` | Someone else must approve this request |
| 404 | `not_found` | On customer endpoints, also used for another customer's record. On a payment, an invoice that is not on that account. On an invoice, a line, discount or shipping option that is not there. |
| 409 | `record_changed` | Someone else changed it. Reload. |
| 409 | `idempotency_conflict` | This request ID was used for something else |
| 409 | `wrong_state` | Not possible any more, for example editing an issued invoice, voiding one that has a credit note, or approving a rejected request |
| 409 | `already_exists` | This payer already has an account, or the `slug` of an issuer or shipping option is taken |
| 422 | `over_limit` | More than the invoice owes, the payment has left, the credit, or what is left to credit on a line |

Later: `not_supported` (400), `payment_in_progress`, `hold_active`, `dispute_open` (409), `tax_unavailable`, `address_incomplete`, `card_declined` (422).

Without an `error_code`: 400 and 404 from the framework itself (such as a missing record on a record endpoint), 401 or 403 (not signed in, or no permission), 429 (too many requests) and 440 (sign in again).

### Integrating with an API key

Give the group's API key the billing permissions the integration needs, and call the same endpoints with `Authorization: apikey <token>`. The key reaches its own group's accounts and those of the groups below it.

| The integration needs to | Permission |
|---|---|
| Read accounts, invoices, payments, discounts and credit notes | `view_billing` |
| Create accounts, price, create and issue invoices, give discounts and credit notes | `manage_billing` |
| Record payments, returns and goodwill | `record_payments` |
| Approve or reject what waits for a second person | `approve_money` |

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

If the business has set an approval limit, a large payment can answer with `data.approval` instead. Keep the request ID: sending the same call again later returns the payment once someone has approved it.

Business-wide records, such as issuers and shipping options, need a global permission, so a group key cannot list them. The business gives the integrator each `slug`. The key sends the issuer's when it creates an account, which is needed only when there is more than one active issuer. It sends a shipping option's in `shipping`, and `preview` tells it the price. Later the same goes for plans.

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
- **Full invoice**: the list fields plus `subtotal_amount`, `discount_amount`, `shipping_amount`, `credited_amount`, `paid_amount`, `po_number`, `reference`, `bill_to` (`name`, `address`, `email`), `ship_to` (an address, or `{}`), `shipping_name` (empty without shipping), `issuer` (`name`, `address`, `email`, `timezone`), `customer_note`, `payment_instructions`, `lines`, `payments`, `credit_notes`
- **Line**: `kind`, `description`, `quantity`, `unit_amount`, `list_amount`, `discount_amount`, `waived_amount`, `net_amount`, `detail`
- **Credit note**: `number`, `issued_on`, `total_amount`, `customer_note`
- **Payment on an invoice**: `uuid`, `status`, `amount` (what it pays on this invoice), `currency`, `method_kind`, `received_on`. They add up to `paid_amount`. A returned payment is not listed. `method_kind` `goodwill` is credit from the business. Do not show it as money the customer paid.

| `status` | Show it as |
|---|---|
| `open` | To pay |
| `part_paid` | Partly paid |
| `overdue` | Overdue |
| `paid` | Paid |
| `credited` | Credited. The whole amount was cancelled by credit notes. |
| `closed` | Closed. Nothing more to pay, but it was not fully paid. |
| `void` | Cancelled |

The amounts add up like this: `subtotal_amount - discount_amount + shipping_amount = total_amount`, and `balance_amount = total_amount - credited_amount - paid_amount`, less anything the business has written off. A void invoice owes nothing. A `waived_amount` above zero is shipping that became free.

An invoice with `mode` `test` is not a real bill. Mark it clearly.

### Later customer endpoints

A `POST` here sends `idempotency_key` at the top level of the body, because there is no action around it. A plan change also sends the subscription's `expected_revision` there.

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /api/billing/my/overview?account=` | `view_account_billing` | Balance, next invoice, plans |
| `GET /api/billing/my/subscriptions?account=` | `view_account_billing` | Plans |
| `GET /api/billing/my/methods?account=` | `view_account_billing` | Masked saved methods |
| `POST /api/billing/my/pay/<uuid>` | `pay_account_billing` | Start a payment. Body: `method_kind` or `method`, optional `amount` to pay part, except on an upgrade invoice. |
| `GET /api/billing/my/payment/<uuid>` | `view_account_billing` | Poll one payment |
| `POST /api/billing/my/approve_charge/<uuid>` | `pay_account_billing` | Allow an automatic charge that was held |
| `POST /api/billing/my/use_credit/<uuid>` | `pay_account_billing` | Use account credit |
| `POST /api/billing/my/save_method` | `pay_account_billing` | Start saving a method. Body: `account` (its `uuid`), because one person can have several. |
| `POST /api/billing/my/default_method/<uuid>` | `pay_account_billing` | Choose the default method |
| `POST /api/billing/my/remove_method/<uuid>` | `pay_account_billing` | Remove a method |
| `POST /api/billing/my/autopay` | `pay_account_billing` | Body: `account` (its `uuid`), `enabled`, `method`, `max_amount`, `consent_version` |
| `POST /api/billing/my/preview_change/<uuid>` | `change_account_plan` | Cost and date of a plan change |
| `POST /api/billing/my/change/<uuid>` | `change_account_plan` | Make the change |
| `POST /api/billing/my/cancel_change/<uuid>` | `change_account_plan` | Drop a waiting change |
| `GET /api/billing/my/covered` | `view_account_billing` in the child group | Plans a parent organization pays for |
| `POST /api/billing/my/cancel/<uuid>` | `change_account_plan` | End the plan at period end |

Later fields:

- **Account**: `can` (`view`, `pay`, `change_plan`, `cancel`), `autopay`, `autopay_max_amount`
- **Overview**: `balance_amount`, `overdue_amount`, `credit_amount`, `currency`, `next_invoice` (`date`, `estimated_amount`), `subscriptions`
- **Invoice in a list**: `disputed`, and the `status` `processing`
- **Full invoice**: `needs_approval` (an automatic charge is held), `tax_amount`, `period_start`, `period_end`, the issuer's tax numbers and logo, `tax_notes`
- **Line**: `tax_amount`, `taxes` (name, rate, amount), `zero_tax_reason`, `period_start`, `period_end`
- **Payment**: `last4`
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
| `invoice` | `view_billing`, `manage_billing`, `record_payments` | `manage_billing`, edits on drafts only | `issue`, `void`, `credit`, `write_off`, `use_credit`, `add_line`, `remove_line`, `add_discount`, `remove_discount`, `set_shipping`: `manage_billing` |
| `payment` | `view_billing`, `manage_billing`, `record_payments` | Create only, `record_payments` | `return_payment`: `record_payments` |
| `discount` | `view_billing`, `manage_billing` | Create only, `manage_billing` | `end`: `manage_billing` |
| `pending_item` | `view_billing`, `manage_billing` | Create only, `manage_billing` | `remove`: `manage_billing` |
| `credit_note` | `view_billing`, `manage_billing` | None. The invoice's `credit` makes one. | None |
| `approval` | `view_billing`, `manage_billing`, `record_payments`, `approve_money` | None | `approve`, `reject`: `approve_money` |
| `event` | `view_billing`, `manage_billing` | None | None |
| `issuer` | `view_billing`, `manage_billing` or `configure_billing`, global | `configure_billing`, global | None |
| `shipping_option` | `view_billing`, `manage_billing`, global | `manage_billing`, global | None |

`billing` alone opens none of these. Nothing can be deleted.

### Accounts and issuers

**`account`**. One payer has one account per issuer, mode and currency. A create refuses an unknown field.

| Field | Create | Edit | Notes |
|---|---|---|---|
| `group` or `user` | One of them | No | Who pays |
| `name` | Required | Yes | |
| `issuer` | Optional | No | Its `slug`. Needed when more than one is active. |
| `currency`, `mode` | Optional | No | The issuer's currency and `live`, unless you send others. `mode` is `live` or `test`. |
| `email`, `extra_emails` | Optional | Yes | `extra_emails` is a list of up to 20 |
| `billing_address`, `shipping_address` | Optional | Yes | |
| `terms_days`, `po_number` | Optional | Yes | Defaults for new invoices |
| `internal_notes` | Optional | Yes | Staff only |
| `credit_amount` | | | Read only. Money and goodwill not used yet. |

**`issuer`**. Here an unknown field is ignored, not refused. All fields can be edited.

| Field | Default | Notes |
|---|---|---|
| `slug`, `legal_name` | Required | |
| `address`, `email`, `payment_instructions` | Empty | |
| `timezone`, `currency` | `UTC`, `USD` | |
| `invoice_prefix`, `credit_prefix` | `INV-`, `CN-` | Send an empty text for no prefix |
| `terms_days` | 30 | |
| `second_approval_amount` | Empty | From this amount a second person must approve. Empty is never. Raising or removing it [waits](#second-approval), and must be the only change in the edit. |
| `is_active` | `true` | |

Edits need `expected_revision`. An address takes `line1`, `line2`, `city`, `region`, `postal_code` and `country`, and is replaced as a whole. `null` clears an optional field. On an issuer, a `null` `timezone`, `currency`, prefix or `terms_days` goes back to its default.

### Invoices

`POST invoice` creates a draft. An unknown field is refused.

```
POST /api/billing/invoice
{"account": 34, "idempotency_key": "<uuid>", "include_pending": true,
 "lines": [{"description": "Reader", "quantity": 1, "unit_amount": 12000}],
 "discounts": [{"name": "Sorry", "fixed_amount": 2000, "reason": "Late delivery"}],
 "shipping": {"option": "ground"}}
```

| Field | Create | Notes |
|---|---|---|
| `account`, `idempotency_key` | Required | |
| `lines` | Required, unless `include_pending` finds a charge | See the line fields below |
| `discounts` | Optional | For this invoice only. Each takes `name`, `reason`, `percent_bps` or `fixed_amount`, and optionally `covers`, as on a [discount](#discounts-and-waiting-charges). The account's own discounts are always added. |
| `shipping` | Optional | `option` is the `slug` of a shipping option. One priced by weight also needs `weight`, and a quoted one needs `amount`. |
| `ship_to` | Optional | An address. With `shipping` and no `ship_to`, the account's `shipping_address` is used, or else its `billing_address`. |
| `include_pending` | Optional, `false` | Also bill every waiting charge, and use discounts kept for the next invoice |
| `reference`, `po_number`, `customer_note`, `internal_notes`, `payment_instructions` | Optional | The only fields a plain edit can change, on a draft, with `expected_revision` |
| `due_on` | Optional | `issue` can set it too |

Read only:

| Field | Notes |
|---|---|
| `state` | `draft`, `issued`, `void` |
| `status` | `draft`, `open`, `part_paid`, `overdue`, `paid`, `credited`, `written_off`, `void` |
| `number`, `issued_on`, `bill_to`, `issued_by_profile` | Set at issue |
| `subtotal_amount` | The full price of every line but shipping |
| `discount_amount` | What discounts take off those lines |
| `shipping_amount` | Shipping, after its own discount |
| `total_amount` | `subtotal_amount - discount_amount + shipping_amount` |
| `credited_amount`, `written_off_amount` | No longer expected |
| `paid_amount` | Paid, from payments, credit and goodwill |
| `balance_amount` | What is still owed |
| `discounts` | In a reply each also has its `key` on this invoice, and `discount`, the id of the account's discount or `null` |
| `shipping` | The option as it was when chosen: `option`, `name`, `rule`, prices and days. `{}` without shipping. |
| `lines`, `allocations`, `credit_notes` | On one invoice, not in a list |

`status` and `paid_amount` are worked out for each reply, so lists cannot filter on them. Use `state=issued&balance_amount__gt=0` for what is owed, and add `due_on__lt=<today>` for what is overdue.

An allocation is money on an invoice, listed on the invoice and on the payment: `invoice_id`, `payment_id`, `amount` and `kind` (`payment`, or `credit` for money left over earlier). A negative `amount` is money taken back.

**Lines**

| Field | You send | Notes |
|---|---|---|
| `description` | Optional | |
| `quantity`, `unit_amount` | Required | `quantity` is above zero with up to four decimals. `unit_amount` cannot be negative: use a discount. |
| `kind` | Optional | `item` (the default), `subscription` or `charge`. `shipping` comes from the shipping option. |
| `tax_category` | Optional | Free text, only stored for now |
| `detail` | Optional | An object of at most 4 KB. Customers see it. |
| `list_amount`, `discount_amount`, `waived_amount`, `net_amount` | No | `net_amount` is the first less the other two. `waived_amount` is shipping that became free. |
| `discounts` | No | Which discount took what: `key`, `name`, `amount` |
| `id`, `position` | No | The shipping line is always last, and gets a new `id` whenever the draft changes |

**Actions.** Each value also needs `idempotency_key` and `expected_revision`. The reply is the invoice, or `data.approval` where it says so.

| Action | Value | Result |
|---|---|---|
| `add_line` | The line fields, and `reason`. Here `kind` is `charge` unless you send another. | A draft with one more line |
| `remove_line` | `line`, its `id` | A waiting charge goes back to waiting |
| `add_discount` | `name`, `percent_bps` or `fixed_amount`, `reason`, optional `covers` | A discount for this draft only |
| `remove_discount` | `discount`, its `key` | Also takes off one that came from the account, on this draft only |
| `set_shipping` | `option`, or `null` for no shipping. Optional `ship_to`, and `weight` or `amount` as above. | With an `option` and no `ship_to`, the draft keeps its address. Without an `option`, the address is cleared unless you send one. |
| `issue` | Optional `due_on`, not before today in the issuer's time zone | Dated, numbered and final. The amounts stay as on the draft. Blank `payment_instructions` are filled from the issuer's. A draft without lines is refused. Can wait for approval. |
| `credit` | `reason`, optional `customer_note` and `lines` | A [credit note](#credit-notes). Can wait for approval. |
| `void` | `reason` | Cancelled. Refused while a payment is on it, or when it has a credit note. Credit used on it goes back, and waiting charges and discounts wait again. |
| `write_off` | `reason` | The rest of the balance is no longer expected |
| `use_credit` | Optional `amount` | Paid from the account's credit, as much as possible without `amount` |

The first five work on a draft only and price it again.

### Preview

`POST preview` takes `account`, `lines`, `discounts`, `shipping`, `ship_to` and `include_pending`, as `POST invoice` does, and saves nothing. It needs `manage_billing` on the account, and no request ID.

`data` is a plain object: `currency`, `subtotal_amount`, `discount_amount`, `shipping_amount`, `total_amount`, `discounts`, `shipping`, `ship_to` and `lines`. The lines have no `id`. Creating the invoice with the same body charges the same, unless something changed in between.

### Discounts and waiting charges

**`discount`** is a discount an account keeps. New drafts take a copy, so ending it changes no draft and no invoice.

| Field | Create | Notes |
|---|---|---|
| `account`, `idempotency_key`, `name`, `reason` | Required | |
| `percent_bps` or `fixed_amount` | One of them | `percent_bps` is hundredths of a percent, from 1 to 10000: `1000` is 10% |
| `covers` | Optional | A list of line kinds: `item`, `subscription`, `charge`, or `shipping` alone. Empty means `item` and `subscription`. |
| `starts_on`, `ends_on` | Optional | The first and last day it applies |
| `next_invoice_only` | Optional, `false` | It waits for one invoice made with `include_pending`. If that invoice is issued and the discount took nothing off, it waits for the next one. |
| `used_on_id`, `is_active` | No | The invoice that used it, and whether it was ended |

`{"end": {"idempotency_key": "...", "expected_revision": 1, "reason": "Deal is over"}}` ends it at once. With `ends_on` it stops after that day, and `is_active` stays `true`. `ends_on` can only come sooner than the day the discount has.

**`pending_item`** is a charge that waits for the next invoice made with `include_pending`. It becomes a line of kind `charge`.

| Field | Create | Notes |
|---|---|---|
| `account`, `idempotency_key`, `description`, `unit_amount`, `reason` | Required | |
| `quantity` | Optional, 1 | |
| `tax_category`, `detail` | Optional | As on a line |
| `line_id`, `is_active` | No | The line that billed it, and `false` once removed |

`{"remove": {"idempotency_key": "...", "expected_revision": 1, "reason": "Forgiven"}}` takes it off before it is billed. List what is waiting with `is_active=true&line__isnull=true`.

Creating either one can wait for approval. A percent discount always does when the issuer has a limit. Customers never see the name or `reason` of a discount, or the `reason` of a charge.

### Shipping options

| Field | Create | Notes |
|---|---|---|
| `issuer` | Optional | Its `slug`. Needed when more than one is active. Cannot be edited. |
| `slug`, `name` | Required | `slug` is unique for the issuer |
| `rule` | `flat` | `flat`: `amount`. `quantity`: `amount` plus `unit_amount` for each item. `weight`: `amount` plus `unit_amount` for each unit of weight. `quoted`: the price is sent with the invoice. |
| `amount`, `unit_amount` | 0 | |
| `free_over_amount` | Empty | Shipping is free when the items, after discounts, reach this |
| `currency` | The issuer's | Only accounts in this currency can use it |
| `regions` | `[]`, everywhere | Such as `["US", "CA-ON"]`. The address then needs a matching `country`, and `region` for a part. |
| `speed` | `standard` | Or `expedited` |
| `description`, `min_days`, `max_days`, `tax_category` | Empty | |
| `is_active` | `true` | |

All but `issuer` can be edited, with `expected_revision`. An unknown field is ignored. Invoices keep the copy they were given. Customers see only the `name`, as `shipping_name`.

### Credit notes

A credit note is the only way to reduce an issued invoice.

```
POST /api/billing/invoice/56
{"credit": {"idempotency_key": "<uuid>", "expected_revision": 2, "reason": "Arrived damaged",
            "customer_note": "Sorry about the dent.", "lines": [{"line": 71, "amount": 3000}]}}
```

- `line` is the line's `id`, each line once. Without `amount` it takes what is left on that line. Without `lines` it takes all that is left on the invoice.
- What the invoice still owes goes down first. If it was already paid, the money becomes the account's credit, goodwill first.
- The reply is the invoice, with the new one in `credit_notes`. When everything is credited its `status` is `credited`, not `paid`.

| Field of `credit_note` | Notes |
|---|---|
| `number`, `issued_on`, `total_amount`, `currency`, `mode` | Numbered in its own series, such as `CN-00001` |
| `account_id`, `invoice_id` | |
| `reason` | Staff only |
| `customer_note` | Shown to the customer. On one credit note, not in a list. |
| `lines` | `invoice_line_id` and `net_amount`. On one credit note, not in a list. |

### Second approval

When the issuer has a `second_approval_amount`, these can wait for someone else: recording or returning a payment, goodwill, `credit`, `issue`, creating a discount or a waiting charge, and raising the limit itself. The [exact rules](../../django_developer/billing/access.md#second-approval) are in the developer pages. The reply is then:

```json
{"status": true, "data": {"approval": {
  "id": 9, "revision": 1, "status": "waiting", "kind": "manual_payment", "amount": 500000,
  "currency": "USD", "expires_at": 1798561825, "requested_by_id": 4, "issuer_id": 1,
  "account_id": 34, "invoice_id": null, "payment_id": null}}}
```

- Show that it waits, and keep the request ID. The same call with the same ID returns this request while it waits, and the record itself once it is approved. After it was rejected, failed or expired, the ID still returns that request. Ask again with a new one. An issuer edit has no request ID: the same edit finds the waiting request.
- To decide, post `{"approve": {...}}` or `{"reject": {..., "reason": "..."}}` to `approval/<id>`, with `idempotency_key` and the request's own `expected_revision`. The reply is the approval, not the money record.
- **`approve` can answer 200 without doing it.** Read `status`: `approved`, with the new or changed record in `result_id`, or `failed`, with the reason in `error`. Nothing moved when it failed.
- Whoever asked gets 403 `own_request` on `approve`, and so does anyone who created or changed that draft when it is about an `issue`. Whoever asked can still `reject` it to take it back, if they have `approve_money`.
- List what waits with `state=waiting`. A request older than 7 days still has that `state`, but shows `status` `expired`.

| Field of `approval` | Notes |
|---|---|
| `status` | `waiting`, `approved`, `rejected`, `failed`, `expired` |
| `kind` | `manual_payment`, `goodwill`, `payment_return`, `credit_note`, `discount`, `pending_item`, `invoice_issue`, `limit_change` |
| `amount`, `currency` | `amount` is `null` for a percent discount and a limit change |
| `account_id`, `invoice_id`, `payment_id` | What it is about |
| `requested_by_id`, `expires_at` | |
| `reason`, `decided_by_id`, `decided_at` | Not in `data.approval` |
| `values`, `requested_actor`, `decided_actor`, `decision_reason`, `error`, `result_id` | On one approval only. `values` is what was asked for. |

### Payments

`POST payment` records money already received. It takes `account`, `expected_revision` (the account's), `idempotency_key`, `amount`, `method_kind` (`bank`, `check`, `cash`, `other`, `goodwill`) and `received_on`, and optionally `reference`, `hold_until`, `invoices` and `reason`. It can wait for [approval](#second-approval).

- `invoices` is a list of `{"invoice": <id>, "amount": <n>}`, paid in that order. Without `amount` an invoice takes what it still owes, or what the payment has left.
- What is not assigned stays as the account's credit: `unused_amount` on the payment, `credit_amount` on the account.
- `goodwill` is credit the business gives, and needs a `reason`. Nobody paid it, so leave it out of totals of money received. Its event is `credit.granted`, and `credit.taken_back` when it is returned.
- `reason` is kept on the event, not on the payment.
- `hold_until` is for money that may still come back. The invoice shows `paid`, but the project should wait before shipping. It cannot be changed later.
- An unknown field is refused, so a misspelled `hold_until` cannot be missed.

`POST payment/<id>` with `{"return_payment": {"idempotency_key": "...", "expected_revision": 2, "reason": "Bounced"}}` takes the whole payment back. `expected_revision` is the payment's own `revision`, which starts at 2. Every invoice it paid opens again, including any paid with credit from it. This can wait for approval too.

| Read only | Notes |
|---|---|
| `state` | `cleared` or `returned` |
| `unused_amount` | What is left of it as credit |
| `currency` | The account's |
| `allocations` | On one payment, not in a list |

### Edits and actions

- An action is posted to the record as one key, as above. Send one action at a time and no other fields with it, except `group`. A reason is up to 500 characters. An unknown field inside the action is refused.
- An action returns the whole record as it is now, so a portal can update its row from the reply. The exception is `data.approval`.
- In a plain edit, a blocked or unknown field is ignored, as on every django-mojo endpoint.
- Recording or returning a payment, approving or rejecting, and creating or changing an issuer ask a signed-in person for a recent login (440). API keys are not asked.

### Events

`event` is the history of every change. A list row has `kind`, `created`, `user_id` and `reason`. One event, or a list with `graph=default`, names that id `user`, and adds `actor` (names the API key when one was used) and `data`. Filter it with `account`, `invoice` or `payment`. A discount, waiting charge, shipping option, credit note or approval is named by its id in `data`.

These replies hold internal notes and staff names, so never show them to customers.

### Later records and actions

| Record | Read | Create and edit | Actions |
|---|---|---|---|
| `account` | | | `hold`, `release_hold`, `close`, `stop_autopay`, `set_parent_access`: `manage_billing` |
| `invoice` | | | `send`, `rebill`, `create_link`, `revoke_links`: `manage_billing` |
| `subscription` | `view_billing` | Create only, `manage_billing` | `change` (with `preview`), `force_change`, `cancel_change`, `cancel`: `manage_billing` |
| `payment` | | | `refund`: `refund_payments`. `return_payment` stays for manual payments only. |
| `tax_exemption` | `view_billing` | Create only, `manage_billing` | `approve`, `reject`: `manage_billing` |
| `attempt`, `refund`, `dispute`, `notice` | `view_billing` | None | None |
| `plan` | `view_billing`, global | `manage_billing`, global | `add_price`: `manage_billing`, global |
| `payout`, `accounting_link` | `view_billing`, global | None | None |
| `provider`, `accounting` | `configure_billing`, global | `configure_billing`, global | `set_keys` (provider) and `connect`, `disconnect` (accounting): `configure_billing`, global |

`manage_billing` can also read wherever `view_billing` can. Refunds and the later `configure_billing` changes also ask for a recent login. Someone who can refund but not read should also be given `view_billing` to find the payment.

`GET /api/billing/summary`, also later, is not a record. It needs `view_billing`.

Staff can stop autopay but never start it, and cannot choose a customer's payment method.

Later replies add provider references, fees, payout, `tax_status` on an invoice, notice history and accounting state. They never include provider secrets, link tokens or their hashes, `client_token`, consent address or full tax certificates. A certificate file opens through a separate, logged download.

## Webhooks

Later.

`POST /api/billing/webhook/<provider uuid>` is for the provider only. It needs a valid signature on the raw body, answers quickly and does its work in a job.
