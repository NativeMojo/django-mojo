# Billing access and security

> Design contract. Only the [framework rules](#framework-rules-already-built) below are built. See [README.md](README.md).

## Two separate doors

Staff and customers use different endpoints, permissions and response shapes. Nothing is shared between them.

**Why this matters.** The framework normally accepts a permission held in the row's own group. A billing account belongs to the customer's group, and a customer who manages members can hand out permissions there. If staff endpoints used that fallback, a customer could grant themselves `manage_billing` and mark their own invoice paid.

### Staff

Staff permissions count only when held globally. Every staff handler uses `@md.requires_global_perms(...)`, which has no group fallback and refuses API keys. Reads and writes are separate handlers, each with its own permission.

| Permission | Allows |
|---|---|
| `view_billing` | Read everything except secrets |
| `manage_billing` | Accounts, plans, drafts, issue, credit notes, void, subscriptions, notices |
| `record_payments` | Record or correct money received outside a provider, and grant credit |
| `refund_payments` | Send money back |
| `approve_money` | Second approval of refunds, manual payments and credits |
| `configure_billing` | Provider keys, issuer profile, tax and accounting connections |

- `billing` joins `DOMAIN_CATEGORIES`, so it covers `view_billing` and `manage_billing`. The other four are never implied. Some projects already use `billing` or `view_billing` on group members for their own pages. See [Group members and keys](#group-members-and-keys).
- **A person session is required** for every staff and customer endpoint: `credential_kind(request) == "user"`. `requires_global_perms` alone is not enough, because it accepts a person's own API key and an app they connected by OAuth. Group API keys, group tokens and unknown credentials are refused too.
- `record_payments`, `refund_payments`, `approve_money` and `configure_billing` also need a **recent login**. Billing uses its own check: the token has `auth_time`, no more than 15 minutes old. It does not use `requires_fresh_auth`, which lets API keys through and can be switched off with the `FRESH_AUTH_ENFORCE` database setting.

#### Who can grant staff permissions

Only a superuser can grant or remove `billing` or any of the six permissions above. This is built in, and no setting changes it. It holds in every place that writes permissions:

1. `User.set_permissions`. Otherwise anyone with `manage_users` could give themselves refund rights.
2. The Assistant's `update_user_permission` tool, which writes permissions directly and skips the protected list.
3. A built-in floor for group members and for group API keys.

A submitted value equal to the stored one is ignored, as members and API keys already do. The admin form sends the whole list on every save, so checking unchanged values would block ordinary user edits.

Every grant or removal is logged and raises an incident.

**Taking over an approver's login is blocked too.** Only a superuser may change the password, email, username, phone or sign-in methods of someone else who holds any staff billing permission. This covers the user record, reset and temporary-password routes, invites and login links, and the Assistant. A superuser counts as holding every billing permission, so their login is protected the same way. Signing someone out, disabling them and revoking a personal key stay allowed, because they only take access away.

#### Group members and keys

`manage_billing`, `record_payments`, `refund_payments`, `approve_money` and `configure_billing` cannot be given to a group member or a group API key, even by a superuser. A value already stored there is ignored.

`billing` and `view_billing` are the exceptions. MojoWare and MojoVerify already give them to group members for their own pages, so both can still be stored on a member or key and still work for a project's own endpoints. They do not open staff billing, because staff handlers use `requires_global_perms`, which ignores group permissions. On a member or key, `billing` never counts as `manage_billing`.

Before a project turns billing on, review everyone who already holds `billing` globally. It makes them billing staff.

#### Second approval

- At or above `second_approval_amount`, a refund, manual payment, manual return, goodwill credit, credit note or forced plan change becomes an `ApprovalRequest`. Nothing moves until a different person with `approve_money` approves it.
- The limit applies to the total per account over 24 hours, so splitting does not avoid it. Waiting requests count.
- Raising or removing the limit also needs a second person. Lowering it does not.
- The requester can never approve their own request, even as a superuser.

#### Rules for every billing model

- Billing is served only by its own handlers. No handler passes a billing model to `on_rest_request`, and a test checks this. Set `NO_REST = True` as well, because the Assistant respects it, but do not rely on it: the framework's REST code does not read it, although its docs say it blocks all REST operations. The framework treats missing permission lists as open and allows create and update by default, so `VIEW_PERMS` and `SAVE_PERMS` are still filled in, and `CAN_CREATE`, `CAN_UPDATE`, `CAN_DELETE` and `CAN_BATCH` are all `False`.
- `DENY_AI = True`. This covers the Assistant's model tools only. The person-session rule is what stops an agent calling these endpoints.
- Handlers look records up by `uuid` themselves. They do not use `get_instance_or_404`, which also accepts numbered ids.

### Customers

Customer permissions are read from the person's own active membership row in the account's group.

| Member permission | Allows |
|---|---|
| `view_account_billing` | See invoices, receipts, plans and masked payment methods |
| `pay_account_billing` | Pay, and manage saved methods and autopay |
| `change_account_plan` | Change plan or seats when the account allows it. Cancel when `customer_can_cancel` is on. |

- The account comes from the signed-in member, never from a `group` or account number in the request. Someone in several groups picks from accounts the server already found for them.
- For a personal account, only that user has access, with all three abilities.
- A customer permission can be granted only by a person with global `manage_billing`, or by someone whose own **direct** membership can manage members **and already holds that same permission**. Staff grant the first one. The ordinary member rule also accepts a parent group's manager and any global user or group admin, so these three names have a narrower rule. Moving a member row that holds one to another person or group, or switching it back on, counts as granting it. A group API key can never hold one, and the Assistant can never grant one. Otherwise a parent could add a colleague to the child, who could then grant themselves access.
- An unknown account and someone else's account give the same 404.
- Changing a saved method, autopay or a plan needs a recent login and emails the billing contact.

## Parent and child groups

1. An invoice belongs to one paying account. Only that account's own members can see it.
2. Being a member of a **child** group never shows the parent's billing.
3. Being a member of a **parent** group does not show a child's billing unless `allow_parent_access` is on for the child's account. Only staff can turn it on, for one named parent. It is off by default.
4. When it is on, the person still needs the customer permission on their direct membership of a parent. That parent must be the approved one and still be above the child. A disabled group anywhere in the chain blocks it.
5. When a parent pays for a child, the invoice belongs to the parent. The subscription names the child as `beneficiary_group`. Members of the child with `view_account_billing` see the plan name and "Billed to your parent organization", with no amount or payer name.
6. Moving a group turns `allow_parent_access` off for that group **and every group below it**, and records an event for each.

This deliberately does not use `Group.user_has_permission`, which accepts global permissions and always walks up to parents.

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

- Customer responses are built from the fixed lists in the [REST API](../../web_developer/billing/README.md), never from a model graph.
- Customers never see internal notes, staff names, manual payment references, provider references, fees, payouts, delivery history, other accounts or accounting codes.
- Descriptions, names and `detail` are plain text and escaped on pages, in email and in printed invoices. Logos come from the project's own file storage.
- Spreadsheet exports put an apostrophe before any text cell that starts with `=`, `+`, `-`, `@`, tab or return.
- Email subjects contain the invoice number and business name only.
- Logs and incidents contain record ids, never names, addresses, tokens or provider bodies. The framework copies request bodies into error incidents, so every billing path must be added to its sensitive-body list for both logs and incidents. A test posts a guest token to a failing endpoint and checks that it is stored nowhere.
- Erasing a person removes contact details from the account. Issued invoices are kept for the legal retention period.

## Accounting connection

- Connecting QuickBooks uses a one-time `state` tied to the staff person's session and issuer, and an exact return address. The company name is shown for confirmation before anything is sent.
- Connecting a different company later is refused while earlier links exist.
- Sync is one way. Nothing read from QuickBooks can change an invoice, payment or permission.

## Security review

Reviewed on 2026-12-21 by a separate read-only agent that did not write the design. It checked the pages against framework source. It did not test Stripe, QuickBooks, legal or bank-network rules.

| # | Severity | Finding | Settled by |
|---|---|---|---|
| 1 | Critical | User admins, and the Assistant, could grant money permissions | Superuser only, enforced in all three places |
| 2 | Critical | Member permission floor was assumed but does not exist | Build must add it |
| 3 | Critical | Personal API keys and OAuth apps passed as a signed-in person | Person session required everywhere |
| 4 | Critical | Recent login could be turned off in the database | Billing has its own check |
| 5 | High | Second approval had no record or calls | `ApprovalRequest`, `approve`, `reject` and a required `actor` |
| 6 | High | Monthly paid upgrades contradicted the next-invoice rule | Paid upgrades are always invoiced at once |
| 7 | High | Waiting upgrades had no end or price rule | Clear-at-once methods, 24-hour limit, no reminders |
| 8 | High | Open payments could overcharge or lock an invoice | Cancel and confirm first, 30-minute limit |
| 9 | High | Payment balance rule left out used credit | Rule corrected, each entry names its source |
| 10 | High | Goodwill could become cash | Goodwill is released first and stays goodwill |
| 11 | High | Refunds could be paid twice | Credit taken when the refund is created. Blocked during holds and disputes. |
| 12 | High | Part disputes and reversals did not fit | `returned_amount` and allowed-move tables |
| 13 | High | Autopay could charge again after a lost dispute | Consent ends, stricter bank retry |
| 14 | High | Parent access could be bypassed | Direct-membership grants, named parent, reset for all groups below |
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

The same reviewer checked the fixes. 17 of the 25 were fully settled. These were the remaining gaps.

| # | Severity | Finding | Settled by |
|---|---|---|---|
| 26 | High | A user admin could reset an approver's password and sign in as them | Superuser only for people with billing permissions |
| 27 | High | A parent manager could still reach a child's billing in two steps | The granter must already hold that permission |
| 28 | High | A shortfall could be followed by a second refund | New credit repays the shortfall first. Refunds are capped by the account balance. |
| 29 | High | The payment rule had no stated scope or reversal order | Both stated |
| 30 | High | Our own refund could be imported twice | Refunds carry our `uuid` |
| 31 | Medium | Void after a credit note reversed too much, and `rebill` was not stored | Only what is left is reversed. Field added. |
| 32 | Medium | A part-paid upgrade could not end | One full payment only, and offers end hourly |
| 33 | Medium | A repeated early downgrade was wrong after a reduced waiting charge | Reductions are recorded. Example 25. |
| 34 | Medium | Forced changes had no approval path or length rule | `forced_change` added. Monthly to annual cannot be forced. |
| 35 | Medium | Automatic-charge decisions were not stored | `autopay_state` added |
| 36 | Medium | Some REST actions still had no call | Calls added |
| 37 | Medium | Superuser-only grants would block ordinary user edits | Unchanged values are ignored |
| 38 | Low | An old approval field and overwritten release history remained | Field replaced, `AllocationRelease` added |

A final pass found no critical or high problems left. This was a review of the text, not of working code.

## Framework rules already built

Built in Maestro #14848 and tested in `tests/test_global_perms/billing_access.py`.

| Rule | Where |
|---|---|
| Permission names | `mojo/helpers/perms.py` |
| Who can grant, and whose login is protected | `mojo/apps/account/services/billing_access.py` |
| Signed-in person and recent login | `mojo/apps/account/services/person_session.py` |
| Billing paths kept out of logs and incidents | `mojo/helpers/request.py` |

Every billing handler calls one of these first:

```python
from mojo.apps.account.services import person_session

person_session.require_person(request)        # 403 for keys, tokens, OAuth apps, the Assistant
person_session.require_recent_login(request)  # also 440 when the login is over 15 minutes old
```

Neither reads a setting. New code that writes permissions or changes how someone signs in must call `billing_access` too.
