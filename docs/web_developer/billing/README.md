# Billing REST API (design contract, not built yet)

**These endpoints do not exist yet.** This page fixes their shape so the server and portal-mojo pages can be built together. Rules are in the [developer contract](../../django_developer/billing/README.md).

## Basics

- Money is a whole number in the smallest unit, always sent with `currency`.
- Dates are `YYYY-MM-DD`. A period excludes its end date.
- Records are addressed by `uuid`. The word `id` below always means that value.
- Writes that create something or move money need an `idempotency_key` (a UUID). Repeating it returns the first result.
- Edits need `expected_revision`. A stale one returns 409 `record_changed`.
- Success is `{"status": true, "data": {...}}`. Lists add `count`, `start` and `size`.
- Errors are `{"status": false, "error": "plain message", "code": <HTTP status>, "error_code": "code"}`. Billing handlers build this themselves, because the framework's own errors have no `error_code`. Sign-in is checked before permission, so a signed-out caller gets 401.
- Every signed-in endpoint needs a person's own session. API keys, group tokens and connected apps get 403 `person_required`.
- A staff action that needs a second person returns 202 with `approval` (`id`, `expires_at`). Nothing has moved yet.

| HTTP | `error_code` |
|---|---|
| 400 | `invalid_field`, `not_supported`, `idempotency_key_required` |
| 401 | `sign_in_required` |
| 403 | `not_allowed`, `person_required` |
| 404 | `not_found` (also used for another customer's record) |
| 409 | `record_changed`, `idempotency_conflict`, `payment_in_progress`, `wrong_state`, `hold_active`, `dispute_open` |
| 422 | `tax_unavailable`, `address_incomplete`, `over_limit`, `card_declined` |
| 429 | `too_many_requests` |
| 440 | `reauth_required` |

## Customer endpoints

Needs a signed-in person. The server finds their accounts. A `group` parameter is ignored.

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

This is the complete list. Anything else is staff only.

- **Account**: `id`, `name`, `currency`, `can` (`view`, `pay`, `change_plan`, `cancel`), `autopay`, `autopay_max_amount`, `credit_amount`
- **Overview**: `balance_amount`, `overdue_amount`, `credit_amount`, `currency`, `next_invoice` (`date`, `estimated_amount`), `subscriptions`
- **Invoice in a list**: `id`, `number`, `status`, `disputed`, `currency`, `total_amount`, `balance_amount`, `issued_on`, `due_on`, `revision`
- **Full invoice**: the list fields plus `needs_approval` (an automatic charge is held), `subtotal_amount`, `discount_amount`, `shipping_amount`, `tax_amount`, `credited_amount`, `paid_amount`, `period_start`, `period_end`, `po_number`, `reference`, `bill_to`, `ship_to`, `issuer` (name, address, email, tax numbers, logo), `shipping_name`, `tax_notes`, `customer_note`, `payment_instructions`, `lines`, `payments`, `credit_notes`
- **Line**: `kind`, `description`, `quantity`, `unit_amount`, `list_amount`, `discount_amount`, `waived_amount`, `net_amount`, `tax_amount`, `taxes` (name, rate, amount), `zero_tax_reason`, `period_start`, `period_end`, `detail`
- **Payment**: `id`, `status`, `amount`, `currency`, `method_kind`, `last4`, `received_on`
- **Credit note**: `number`, `issued_on`, `total_amount`, `customer_note`
- **Subscription**: `id`, `plan` (`id`, `name`, `interval`), `quantity`, `unit_amount`, `currency`, `status`, `period_start`, `period_end`, `ends_on`, `scheduled_change` (`plan`, `quantity`, `effective_on`, `invoice`, `expires_at`), `revision`
- **Covered plan**: `plan` (`name`), `status`, `billed_to` (always "Your parent organization")
- **Payment method**: `id`, `kind`, `brand`, `last4`, `exp_month`, `exp_year`, `is_default`, `needs_action`

`POST my/pay` returns `payment`, `provider`, `publishable_key` and a short-lived `client_token`. When the provider hosts the page it returns `redirect_url` instead. Coming back from the provider proves nothing. Poll `my/payment/<uuid>` until it is `cleared`, `pending` or `failed`.

## Pay-by-link endpoints

No sign-in. The page reads the token from the URL fragment and sends it in the body.

| Endpoint | Body | Returns |
|---|---|---|
| `POST /api/billing/guest/invoice` | `token` | The full invoice shape without `id`, `payments[].id` and `payments[].last4` |
| `POST /api/billing/guest/pay` | `token`, `method_kind`, `idempotency_key` | The same as `my/pay`. Always the full balance. |
| `POST /api/billing/guest/payment` | `token`, `payment` | That payment's status, only if it began from this link |

## Staff endpoints

Permissions must be held globally. A copy held inside a group does nothing. Every one needs a person's own session.

| Endpoint | Permission |
|---|---|
| `GET /api/billing/admin/summary` | `view_billing` |
| `GET /api/billing/admin/<resource>` and `/<resource>/<uuid>` | `view_billing` |
| `POST /api/billing/admin/preview` | `manage_billing` |
| `POST /api/billing/admin/<resource>` and `/<resource>/<uuid>` for `account`, `plan`, `discount`, `pending_item`, `shipping_option`, `subscription`, `invoice` | `manage_billing` |
| `POST /api/billing/admin/tax_exemption` and `/tax_exemption/<uuid>` with `approve` or `reject` | `manage_billing` |
| `POST /api/billing/admin/record_payment/<invoice uuid>` | `record_payments` |
| `POST /api/billing/admin/return_payment/<payment uuid>` | `record_payments`, manual payments only |
| `POST /api/billing/admin/grant_credit/<account uuid>` | `record_payments` |
| `POST /api/billing/admin/refund/<payment uuid>` | `refund_payments` |
| `POST /api/billing/admin/approval/<uuid>` with `approve` or `reject` | `approve_money`, and not the person who asked |
| `GET` and `POST /api/billing/admin/issuer`, `/provider`, `/accounting` | `configure_billing` |

`<resource>` here stands for separate fixed routes, not one wildcard. The readable ones are `account`, `plan`, `discount`, `pending_item`, `shipping_option`, `subscription`, `invoice`, `credit_note`, `payment`, `attempt`, `refund`, `dispute`, `payout`, `tax_exemption`, `approval`, `notice`, `event` and `accounting_link`.

Actions are posted to the record as one key:

- **invoice**: `add_line`, `remove_line`, `add_discount`, `issue`, `send`, `credit`, `use_credit`, `void`, `rebill`, `create_link`, `revoke_links`
- **subscription**: `change` (with `preview`), `force_change`, `cancel_change`, `cancel`
- **account**: `hold`, `release_hold`, `close`, `stop_autopay`, `set_parent_access`
- **plan**: `add_price`
- **pending_item**: `remove`
- **discount**: `end`

Staff can stop autopay but never start it, and cannot choose a customer's payment method.

Staff responses add internal notes, people, provider references, fees, payout, notice history and accounting state. They never include provider secrets, link tokens or their hashes, `client_token`, consent address or full tax certificates. A certificate file opens through a separate, logged download.

## Webhooks

`POST /api/billing/webhook/<provider uuid>` is for the provider only. It needs a valid signature on the raw body, answers quickly and does its work in a job.
