# Billing access and security

> Design contract. Not built yet. See [README.md](README.md).

## Billing is an ordinary django-mojo app

The billing app protects its own records. The framework knows nothing about billing: no billing names, permissions or checks go into `mojo/helpers`, `mojo/decorators`, `mojo/models`, `mojo/apps/account` or the Assistant. If a billing rule seems to need a framework change, change the rule.

- Permissions work as they do everywhere else. A permission held globally covers every account. A permission held on a group covers that group's accounts, and those of the groups below it, as `RestMeta` already decides.
- **Group API keys are how a third party integrates.** Give the key the billing permissions it needs. It can then do that work through the same REST endpoints, for its own group's accounts and those of the groups below it.
- Personal API keys and connected OAuth apps follow the normal framework rules.

### Permissions

| Permission | Allows |
|---|---|
| `view_billing` | Read accounts, invoices, payments and the other records below |
| `manage_billing` | Accounts, drafts, issue, credit notes, void, subscriptions, discounts |
| `record_payments` | Record or correct money received outside a provider, and grant credit |
| `refund_payments` | Send money back |
| `approve_money` | Second approval of refunds, manual payments and credits |
| `configure_billing` | Provider keys, issuer profile, tax and accounting connections |

- `billing` is accepted for reading only. Some projects already give it to group members for their own pages, so it must not start allowing changes when billing is switched on. This is a deliberate exception to the usual rule that a category permission covers both.
- `manage_billing` can also read, because staff must be able to read what they change. The other four are never implied and do not include reading, except that `configure_billing` reads the issuer, provider and accounting records it changes.

### Who can grant them

The normal framework rules decide. A project tightens them with the settings the framework already has: `USER_PERMS_PROTECTION`, `MEMBER_PERMS_PROTECTION` and `APIKEY_PERMS_PROTECTION`.

**Set these before turning billing on.** An account belongs to the paying customer's group. A project whose customers manage their own members or keys must decide who may grant `manage_billing`, `record_payments`, `refund_payments` and `approve_money` in those groups.

- In `MEMBER_PERMS_PROTECTION` and `APIKEY_PERMS_PROTECTION`, `"record_payments": "sys.manage_billing"` asks for the granter's global `manage_billing`.
- In `USER_PERMS_PROTECTION`, write the plain name: `"record_payments": "manage_billing"`.
- To give a customer's or partner's key a protected permission, staff need global `manage_users` or `manage_groups`, or must be a member of that group (or one above it) and also meet the requirement.

## REST

Records are served by the standard handler. The path is the app name, then the record:

```python
@md.URL('payment')
@md.URL('payment/<int:pk>')
@md.uses_model_security(Payment)
@billing_errors
def on_payment(request, pk=None):
    return Payment.on_rest_request(request, pk)
```

`billing_errors` belongs to the billing app. See [Errors](#errors).

- `VIEW_PERMS`, `SAVE_PERMS` and `CREATE_PERMS` are always filled in. The framework treats an empty list as open.
- `BillingAccount` is scoped by its own `group`. Records under it set `GROUP_FIELD`, for example `"account__group"`. An account that belongs to a user has no group, so only a global permission reaches it.
- Records of the business itself have no group: issuer, provider, plan, shipping option, payout, accounting connection. The framework therefore needs a global permission for them, and group keys cannot reach them.
- `CAN_DELETE` and `CAN_BATCH` are `False` everywhere. `CAN_CREATE` and `CAN_UPDATE` are `False` unless the table in the [REST API](../../web_developer/billing/README.md) lists a create, edit or action. A record with an action needs `CAN_UPDATE = True`, because the framework checks it before running the action.
- `DENY_AI = True`. The Assistant does not use billing records.
- `LOG_CHANGES` stays off, because it writes field values to the log. Billing writes its own `BillingEvent`.

`summary` and `preview` are not records, so they check for themselves. `preview` checks the named account the same way a create does. `summary` adds up only the accounts the caller can read.

### Fields

- `RestMeta.GRAPHS` decides what is returned. `list`, `basic` and `default` hold only what `view_billing` may see. Anything more sensitive goes in a separately named graph with `GRAPH_PERMISSIONS`.
- Set `FORMATS` on every model that can be exported. A spreadsheet export otherwise uses the `basic` or `default` fields.
- Secrets, token hashes, consent addresses and certificate numbers are in both `NO_SHOW_FIELDS` and `SENSITIVE_FIELDS`, so they can be neither read nor searched. They are never listed in a graph or in `FORMATS`.
- `NO_SAVE_FIELDS` lists every field that is not meant to be edited, including `group`, `account`, `mode`, `state`, `status`, `revision` and all money fields. A test fails when a model field is neither on that list nor on the short list of editable fields, so a new field is never editable by accident.
- The framework calls a `set_<name>` method for any matching key in the request, so a billing model has one only for an editable field. Models that use `MojoSecrets` inherit `set_secret` and `set_secrets`, so they list `secret`, `secrets` and `mojo_secrets` in `NO_SAVE_FIELDS`. Provider keys change only through their action.

### Changes

A small base class in the billing app overrides `on_rest_save` for existing records. It sorts the request first:

1. **One action.** The body holds exactly one key from `POST_SAVE_ACTIONS`, plus request keys such as `group` or `graph`. It runs without saving the loaded row.
2. **A field edit.** Every key must be an editable field, plus `expected_revision`. The base class locks the row, reads it again, compares the revision, then saves.
3. **Anything else** is refused with `invalid_field`, including `files`, a mix of both, or two actions. The framework would otherwise ignore an unknown key and save the whole loaded row, which could undo a payment update made a moment earlier.

Creating goes through the billing calls, not a plain save. `Invoice`, `Subscription`, `Discount`, `PendingItem`, `BillingAccount` and `TaxExemption` override `create_from_request` to do this. The framework's create check only knows the group in the request, so the override must also check the named account: `BillingAccount.rest_check_permission_or_raise(request, "CREATE_PERMS", account)`, where `CREATE_PERMS` is `["manage_billing"]`. Call it on `BillingAccount`, not on the record being created. For a new account, pass an unsaved `BillingAccount` with the requested group. A key can name only accounts it can reach, public plans and active shipping options. Plans and shipping options are named by `slug`, because a key cannot list them.

### Actions and who may run them

`SAVE_PERMS` opens the door to the record. It lists every permission that one of its actions needs. Each action then checks its own:

```python
class Payment(BillingRecord):
    class RestMeta(BillingRecord.RestMeta):
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "billing"]
        SAVE_PERMS = ["refund_payments", "record_payments"]
        CREATE_PERMS = ["manage_billing"]  # never empty, though CAN_CREATE is off
        REFUND_PERMS = ["refund_payments"]
        RETURN_PERMS = ["record_payments"]
        POST_SAVE_ACTIONS = ["refund", "return_payment"]
        CAN_CREATE = False
        CAN_DELETE = False

    def on_action_refund(self, value):
        self.rest_check_permission_or_raise(self.active_request, "REFUND_PERMS", self)
        ...
```

This is an excerpt. `GRAPHS` and `NO_SAVE_FIELDS` are left out, but every model must have both. `RestMeta` extends the base class's, or shared settings such as `DENY_AI` are lost.

- `rest_check_permission_or_raise` applies the normal rules for global permissions, members and group keys. The named list must exist and must not be empty, because a missing list counts as open. A test checks every action.
- Every field of `Payment` is in `NO_SAVE_FIELDS`. So someone with only `refund_payments` can refund, and can change nothing else.
- Where `SAVE_PERMS` is wider than `manage_billing`, the base class also requires `EDIT_PERMS = ["manage_billing"]` for a field edit, and `CREATE_PERMS` is set separately. This applies to `Invoice` (`record_payment`) and `BillingAccount` (`grant_credit`).
- An invoice can be edited only while it is a draft. Once issued, no field can change.
- An action returns the full reply, `{"status": True, "data": {...}}`, because the framework sends it as it is. `data` is a small result, not the record, because the caller may not have permission to read it. Actions that need `manage_billing` may return nothing. The framework then sends the refreshed record, so the action must refresh `self` first.
- No action shares a name with an entry in `NO_SAVE_FIELDS`. The framework skips blocked names first, so the action would silently do nothing. A test checks this. `Refund.payment` uses the related name `refunds` for the same reason.
- `idempotency_key` and `expected_revision` go inside the action's value.

### Recent login

Refunds, recording or returning payments, granting credit, approvals and `configure_billing` changes ask for a recent login. This uses the framework's own step-up check: `@md.requires_fresh_auth(seconds=900)` on a route, or `fresh_auth.require_fresh(request, 900)` inside an action. API keys pass it, and a project can switch it off, both as the framework already works.

### Second approval

- At or above `second_approval_amount`, a refund, manual payment, manual return, goodwill credit, credit note or forced plan change becomes an `ApprovalRequest`. Nothing moves until someone else with `approve_money` approves it.
- The limit applies to the total per account over 24 hours, so splitting does not avoid it. Waiting requests count.
- Raising or removing the limit also needs a second person. Lowering it does not.
- The requester can never approve their own request, even as a superuser. A key linked to a person counts as that person. An unlinked key counts as itself.

### Errors

Standard refusals from the framework are unchanged: `error` and `code`, where `code` is the HTTP status. Refusals with a billing reason also carry `error_code`. The billing app raises `BillingError`, a `MojoException` of its own. Its `billing_errors` decorator, used on billing routes only, turns that into `{"status": False, "error": ..., "code": ..., "error_code": ...}`. No framework change is needed.

### What stays custom

| Part | Why |
|---|---|
| Starting a payment | It talks to the provider and returns a short-lived token |
| Pay-by-link | There is no signed-in caller |
| Provider webhooks | The signature is on the raw body |
| Price preview | It saves nothing and has no record |
| `idempotency_key`, `expected_revision` | The framework has no equivalent, and repeating a money request must be safe |

## Customer pages

These are for a customer looking at their own account. They use thin handlers of their own.

| Permission on the group | Allows |
|---|---|
| `view_account_billing` | See invoices, receipts, plans and masked payment methods |
| `pay_account_billing` | Pay, and manage saved methods and autopay |
| `change_account_plan` | Change plan or seats when the account allows it. Cancel when `customer_can_cancel` is on. |

- The server finds the accounts from the caller: the active groups a person is a direct member of, or the group an API key belongs to. It never takes an account from a `group` parameter. Someone in several groups picks from the accounts already found for them.
- A group API key with one of these permissions can use these endpoints too.
- For a personal account, only that user has access, with all three abilities.
- Each handler returns one **fixed** graph with `to_dict("customer")`, or `queryset_to_dict(rows, "customer")` for a list. It never passes a customer request to `on_rest_get` or `on_rest_list`, because those follow the caller's own `graph` and filters.
- The customer graph shows `uuid`, never the numeric `id`, and lists no raw foreign key. A test checks that every customer graph exists, because the serializer falls back to `default` when one is missing.
- An unknown account and someone else's account give the same 404.
- Changing a saved method, autopay or a plan asks for a recent login and emails the billing contact.

## Parent and child groups

These rules are for the customer pages. The staff permissions above follow the framework instead, where a permission held on a parent group also covers the groups below it.

1. An invoice belongs to one paying account. On the customer pages, only that account's own members and keys can see it.
2. Being a member of a **child** group never shows the parent's billing.
3. Being a member of a **parent** group does not show a child's billing unless `allow_parent_access` is on for the child's account. Only staff can turn it on, for one named parent. It is off by default.
4. When it is on, the person still needs the customer permission on their direct membership of a parent. That parent must be the approved one and still be above the child. A disabled group anywhere in the chain blocks it.
5. When a parent pays for a child, the invoice belongs to the parent. The subscription names the child as `beneficiary_group`. Members of the child with `view_account_billing` see the plan name and "Billed to your parent organization", with no amount or payer name.
6. Moving a group turns `allow_parent_access` off for that group **and every group below it**, and records an event for each.

The customer handlers read the person's own membership row, or the key's own permissions, and do not use `Group.user_has_permission`, which accepts global permissions and always walks up to parents. A key counts as a direct member of its own group.

## Pay-by-link

- The link shows and pays **one** issued invoice. It never shows other invoices, saved methods or account details beyond that invoice.
- The token has 256 random bits. Only its hash is stored. It expires, can be revoked, and stops when the invoice is void. After payment it shows the receipt until it expires.
- The token travels in the URL fragment and is posted in the request body, so it stays out of server logs, referrers and analytics.
- Pages send `Referrer-Policy: no-referrer`, `Cache-Control: no-store` and a policy that blocks framing.
- Requests are rate limited by address and by token. Every bad, expired or revoked token gives the same answer.
- A guest cannot save a payment method or turn on autopay.
- Changing the billing email revokes unpaid links sent to the old address.

## Payments and providers

- The browser never sends a currency, provider or account reference. A signed-in customer may ask to pay part of an invoice, and the server requires more than zero and no more than the balance. Guests and autopay always pay the full balance.
- Card and bank details go straight to the provider's hosted fields.
- Return addresses must be on the issuer's allowed list. No open redirects.
- Test keys are refused in `live` rows, and live keys in `test` rows. The provider's account id is confirmed when keys are saved and on every daily check.
- Keys can be replaced but never read back. Error text shown to users never includes a raw provider response.
- Autopay consent text, version, person, time and address are kept.

## Output and stored data

- Customer responses come from one fixed `customer` graph per record. It matches the lists in the [REST API](../../web_developer/billing/README.md), and the caller cannot choose another.
- Customers never see internal notes, staff names, manual payment references, provider references, fees, payouts, delivery history, other accounts or accounting codes.
- Descriptions, names and `detail` are plain text and escaped on pages, in email and in printed invoices. Logos come from the project's own file storage.
- Spreadsheet exports put an apostrophe before any text cell that starts with `=`, `+`, `-`, `@`, tab or return.
- Email subjects contain the invoice number and business name only.
- Logs and incidents contain record ids, never names, addresses, tokens or provider bodies. The framework copies request bodies into error incidents, so a project that turns billing on lists the billing path in the existing `MOJO_SENSITIVE_BODY_PATHS` setting. Billing warns at startup when it is missing, and never puts a token or address in an error message or log line itself. With the setting on, a test posts a guest token to a failing endpoint and checks that no incident stores it.
- Erasing a person removes contact details from the account. Issued invoices are kept for the legal retention period.

## Accounting connection

- Connecting QuickBooks uses a one-time `state` tied to the staff person's session and issuer, and an exact return address. The company name is shown for confirmation before anything is sent.
- Connecting a different company later is refused while earlier links exist.
- Sync is one way. Nothing read from QuickBooks can change an invoice, payment or permission.

## Security review

Reviewed on 2026-12-21 by a separate read-only agent that did not write the design. It checked the pages against framework source. It did not test Stripe, QuickBooks, legal or bank-network rules.

| # | Severity | Finding | Settled by |
|---|---|---|---|
| 5 | High | Second approval had no record or calls | `ApprovalRequest`, `approve`, `reject` and a required `actor` |
| 6 | High | Monthly paid upgrades contradicted the next-invoice rule | Paid upgrades are always invoiced at once |
| 7 | High | Waiting upgrades had no end or price rule | Clear-at-once methods, 24-hour limit, no reminders |
| 8 | High | Open payments could overcharge or lock an invoice | Cancel and confirm first, 30-minute limit |
| 9 | High | Payment balance rule left out used credit | Rule corrected, each entry names its source |
| 10 | High | Goodwill could become cash | Goodwill is released first and stays goodwill |
| 11 | High | Refunds could be paid twice | Credit taken when the refund is created. Blocked during holds and disputes. |
| 12 | High | Part disputes and reversals did not fit | `returned_amount` and allowed-move tables |
| 13 | High | Autopay could charge again after a lost dispute | Consent ends, stricter bank retry |
| 14 | High | Parent access could be bypassed | Direct membership only, named parent, reset for all groups below |
| 15 | High | Void lost revenue, credit and tax reversal | Void rules and `rebill` added |
| 16 | High | Early downgrade after an upgrade overcharged | All covering lines counted. Examples 21 and 22. |
| 17 | Medium | Webhook matching rejected valid refunds and payouts | Matched by type, dashboard refunds imported |
| 18 | Medium | Pages disagreed on browser amounts | Part payment allowed within limits |
| 19 | Medium | Fields were missing for stated rules | Added |
| 20 | Medium | REST actions had no matching call | Added |
| 21 | Medium | Unique rules failed on empty values | Rule stated for all records |
| 22 | Medium | Discount could be lost on free shipping | Shipping discounts are separate. Example 23. |
| 23 | Medium | Custom prices, plan states and staff autopay were undefined | Rules and table added |
| 24 | Medium | Dispute accounting rules conflicted | Cash side always posts |
| 25 | Medium | Framework defaults were not stated | Model, logging, error and lookup rules added |

### Second pass

The same reviewer checked the fixes. At the time, 17 of the 25 were settled. These were the remaining gaps.

| # | Severity | Finding | Settled by |
|---|---|---|---|
| 28 | High | A shortfall could be followed by a second refund | New credit repays the shortfall first. Refunds are capped by the account balance. |
| 29 | High | The payment rule had no stated scope or reversal order | Both stated |
| 30 | High | Our own refund could be imported twice | Refunds carry our `uuid` |
| 31 | Medium | Void after a credit note reversed too much, and `rebill` was not stored | Only what is left is reversed. Field added. |
| 32 | Medium | A part-paid upgrade could not end | One full payment only, and offers end hourly |
| 33 | Medium | A repeated early downgrade was wrong after a reduced waiting charge | Reductions are recorded. Example 25. |
| 34 | Medium | Forced changes had no approval path or length rule | `forced_change` added. Monthly to annual cannot be forced. |
| 35 | Medium | Automatic-charge decisions were not stored | `autopay_state` added |
| 36 | Medium | Some REST actions still had no call | Calls added |
| 38 | Low | An old approval field and overwritten release history remained | Field replaced, `AllocationRelease` added |

A final pass found no critical or high problems left. This was a review of the text, not of working code.

### Changed after the review

Ian's decision, 2026-12-21: billing protects itself and the framework is not changed for it. Findings 1 to 4, 26, 27 and 37 asked for billing rules inside the framework, so they are withdrawn and removed from the tables above. What replaced them:

| Before | Now |
|---|---|
| Billing permissions blocked on members and group API keys | Normal framework rules. Keys are how a third party integrates. |
| Built-in limits on who can grant them | The project's existing `*_PERMS_PROTECTION` settings |
| API keys and OAuth apps refused on every endpoint | Normal framework rules |
| Billing's own login check | The framework's step-up check |
| Billing rules for changing staff logins | Left to the account app |
| Hand-written staff handlers, field lists and lookups | Standard `RestMeta`, graphs and `POST_SAVE_ACTIONS` |

The review above covers the earlier version of those parts.
