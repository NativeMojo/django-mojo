# Billing REST API (design contract, not built yet)

**These endpoints do not exist yet.** This page fixes their shape so the server and portal-mojo pages can be built together. Rules are in the [developer contract](../../django_developer/billing/README.md).

## Basics

- Money is a whole number in the smallest unit, always sent with `currency`.
- Dates are `YYYY-MM-DD`. A period excludes its end date.
- Staff records use the numeric `id`, like every other django-mojo model: `<endpoint>/<id>`, with `id` in each row. This fits `defineModel` in portal-mojo. Customers and guests only ever see `uuid`.
- Writes that create something or move money need an `idempotency_key` (a UUID). Repeating it returns the first result. In an action it goes inside the action's value.
- Edits need `expected_revision`. A stale one returns 409 `record_changed`. In an action it also goes inside the value.
- Success is `{"status": true, "data": {...}}`. Lists add `count`, `start` and `size`.
- Errors are `{"status": false, "error": "plain message", "code": <HTTP status>}`. A refusal with a billing reason also has `error_code`, listed below. Ordinary framework refusals, such as a missing permission, have only `code`.
- An action that needs a second person returns 200 with `data.approval` (`id`, `expires_at`). Nothing has moved yet.

| HTTP | `error_code` |
|---|---|
| 400 | `invalid_field`, `not_supported`, `idempotency_key_required` |
| 404 | `not_found` on customer and guest endpoints (also used for another customer's record) |
| 409 | `record_changed`, `idempotency_conflict`, `payment_in_progress`, `wrong_state`, `hold_active`, `dispute_open` |
| 422 | `tax_unavailable`, `address_incomplete`, `over_limit`, `card_declined` |

Without an `error_code`: 400 and 404 from the framework itself (such as a missing record on a record endpoint), 401 or 403 (not signed in, or no permission), 429 (too many requests) and 440 (sign in again).

### Integrating with an API key

Give the group's API key the billing permissions the integration needs, and call the same endpoints with `Authorization: apikey <token>`. The key reaches its own group's accounts and those of the groups below it. For example, `view_billing` reads invoices and `manage_billing` creates and issues them. Business-wide records, such as plans, provider keys and payouts, need a global permission, so a group key cannot list them. The business gives the integrator the plan or shipping option `slug`, and the key sends that when it creates a subscription or invoice.

## Customer endpoints

Needs a signed-in person, or a group API key that holds the permission. The server finds the accounts. A `group` parameter never adds one.

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /api/billing/my/accounts` | any customer permission | Accounts this person can use |
| `GET /api/billing/my/overview?account=` | `view_account_billing` | Balance, next invoice, plans |
| `GET /api/billing/my/invoices?account=` | `view_account_billing` | Issued and void invoices |
| `GET /api/billing/my/invoice/<uuid>` | `view_account_billing` | One invoice or receipt |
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

### What customers see

This is the complete list. It is a fixed graph, so `?graph=` and filters have no effect here. Anything else is staff only.

- **Account**: `uuid`, `name`, `currency`, `can` (`view`, `pay`, `change_plan`, `cancel`), `autopay`, `autopay_max_amount`, `credit_amount`
- **Overview**: `balance_amount`, `overdue_amount`, `credit_amount`, `currency`, `next_invoice` (`date`, `estimated_amount`), `subscriptions`
- **Invoice in a list**: `uuid`, `number`, `status`, `disputed`, `currency`, `total_amount`, `balance_amount`, `issued_on`, `due_on`, `revision`
- **Full invoice**: the list fields plus `needs_approval` (an automatic charge is held), `subtotal_amount`, `discount_amount`, `shipping_amount`, `tax_amount`, `credited_amount`, `paid_amount`, `period_start`, `period_end`, `po_number`, `reference`, `bill_to`, `ship_to`, `issuer` (name, address, email, tax numbers, logo), `shipping_name`, `tax_notes`, `customer_note`, `payment_instructions`, `lines`, `payments`, `credit_notes`
- **Line**: `kind`, `description`, `quantity`, `unit_amount`, `list_amount`, `discount_amount`, `waived_amount`, `net_amount`, `tax_amount`, `taxes` (name, rate, amount), `zero_tax_reason`, `period_start`, `period_end`, `detail`
- **Payment**: `uuid`, `status`, `amount`, `currency`, `method_kind`, `last4`, `received_on`
- **Credit note**: `number`, `issued_on`, `total_amount`, `customer_note`
- **Subscription**: `uuid`, `plan` (`uuid`, `name`, `interval`), `quantity`, `unit_amount`, `currency`, `status`, `period_start`, `period_end`, `ends_on`, `scheduled_change` (`plan`, `quantity`, `effective_on`, `invoice`, `expires_at`), `revision`
- **Covered plan**: `plan` (`name`), `status`, `billed_to` (always "Your parent organization")
- **Payment method**: `uuid`, `kind`, `brand`, `last4`, `exp_month`, `exp_year`, `is_default`, `needs_action`

`POST my/pay` returns `payment`, `provider`, `publishable_key` and a short-lived `client_token`. When the provider hosts the page it returns `redirect_url` instead. Coming back from the provider proves nothing. Poll `my/payment/<uuid>` until it is `cleared`, `pending` or `failed`.

## Pay-by-link endpoints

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
| `account` | `view_billing` | `manage_billing` | `hold`, `release_hold`, `close`, `stop_autopay`, `set_parent_access`: `manage_billing`. `grant_credit`: `record_payments`. |
| `invoice` | `view_billing` | `manage_billing`, drafts only | `add_line`, `remove_line`, `add_discount`, `issue`, `send`, `credit`, `use_credit`, `void`, `rebill`, `create_link`, `revoke_links`: `manage_billing`. `record_payment`: `record_payments`. |
| `subscription` | `view_billing` | Create only, `manage_billing` | `change` (with `preview`), `force_change`, `cancel_change`, `cancel`: `manage_billing` |
| `discount` | `view_billing` | Create only, `manage_billing` | `end`: `manage_billing` |
| `pending_item` | `view_billing` | Create only, `manage_billing` | `remove`: `manage_billing` |
| `payment` | `view_billing` | None | `refund`: `refund_payments`. `return_payment`: `record_payments`, manual payments only. |
| `tax_exemption` | `view_billing` | Create only, `manage_billing` | `approve`, `reject`: `manage_billing` |
| `approval` | `view_billing` | None | `approve`, `reject`: `approve_money`, and not whoever asked |
| `credit_note`, `attempt`, `refund`, `dispute`, `notice`, `event` | `view_billing` | None | None |
| `plan` | `view_billing`, global | `manage_billing`, global | `add_price`: `manage_billing`, global |
| `shipping_option` | `view_billing`, global | `manage_billing`, global | None |
| `payout`, `accounting_link` | `view_billing`, global | None | None |
| `issuer` | `configure_billing`, global | `configure_billing`, global | `change_approval_limit`: `configure_billing`, global |
| `provider`, `accounting` | `configure_billing`, global | `configure_billing`, global | `set_keys` (provider) and `connect`, `disconnect` (accounting): `configure_billing`, global |

`manage_billing` can also read wherever `view_billing` can. So can `billing`, which allows reading only.

An action is posted to the record as one key, for example `POST /api/billing/payment/42` with `{"refund": {"amount": 500, "reason": "Damaged", "idempotency_key": "..."}}`. Send one action at a time and no other fields with it. An unknown field is refused, not ignored. Someone who can refund but not read should also be given `view_billing` to find the payment.

Refunds, recording or returning payments, granting credit, approvals and `configure_billing` changes ask a signed-in person for a recent login (440). API keys are not asked.

Two endpoints are not records:

| Endpoint | Permission |
|---|---|
| `GET /api/billing/summary` | `view_billing` |
| `POST /api/billing/preview` | `manage_billing` |

Staff can stop autopay but never start it, and cannot choose a customer's payment method.

These responses add internal notes, people, provider references, fees, payout, notice history and accounting state. They never include provider secrets, link tokens or their hashes, `client_token`, consent address or full tax certificates. A certificate file opens through a separate, logged download.

## Webhooks

`POST /api/billing/webhook/<provider uuid>` is for the provider only. It needs a valid signature on the raw body, answers quickly and does its work in a job.
