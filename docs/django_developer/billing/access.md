# Billing access and security

> Parts marked **Later** are a design contract and do not exist yet. The number is the maestro task that adds them. Everything else is built. See [README.md](README.md).

## Billing is an ordinary django-mojo app

The billing app protects its own records. The framework knows nothing about billing: no billing names, permissions or checks go into `mojo/helpers`, `mojo/decorators`, `mojo/models`, `mojo/apps/account` or the Assistant. If a billing rule seems to need a framework change, change the rule.

- Permissions work as they do everywhere else. A permission held globally covers every account. A permission held on a group covers that group's accounts, and those of the groups below it, as `RestMeta` already decides.
- **Group API keys are how a third party integrates.** Give the key the billing permissions it needs. It can then do that work through the same REST endpoints, for its own group's accounts and those of the groups below it.
- Personal API keys and connected OAuth apps follow the normal framework rules.

### Permissions

| Permission | Allows |
|---|---|
| `view_billing` | Read every staff record |
| `manage_billing` | Create and edit accounts and drafts, and preview a price. Issue, [import](calls.md#an-invoice-that-was-sent-elsewhere), void, credit, [update](calls.md#an-updated-bill), write off and use credit. Discounts, waiting charges and shipping options. Plans, prices and subscriptions. Tax exemptions, confirm a customer's tax number, and send a refused tax record again. Bill a voided period again, stop a customer's autopay, put an account [on hold](calls.md#an-account-on-hold), make or stop [pay links](#pay-by-link), and email an invoice again. Pay an invoice with a [bank transfer](providers.md#bank-transfers) that no payment took. |
| `record_payments` | Record a payment received outside a provider or goodwill credit, and return one. Say which payment a [returned bank transfer](providers.md#when-a-bank-takes-money-back) had paid. With `manage_billing` too, waive the difference of an updated bill. |
| `configure_billing` | Create and edit issuers, with all their [tax](#tax) settings, payment providers and accounting connections, and set provider keys. |
| `approve_money` | Approve or reject what [waits for a second person](#second-approval) |
| `refund_payments` | [Send money](providers.md#refunds) of an online payment back to the customer. Read payments, refunds, disputes and approval requests. With `manage_billing` too, [credit and refund](calls.md#credit-and-refund-in-one-step) in one step. |

- `billing` alone opens nothing here. Some projects already give it to group members for their own pages, so it must not open staff records when billing is switched on. This is a deliberate exception to the usual rule that a model accepts its category permission.
- Today, whoever can write can read what they write. So `manage_billing` reads everything `view_billing` does, `record_payments` reads accounts, invoices, payments, refunds, disputes, online payment attempts and approval requests, `refund_payments` reads payments, refunds, disputes and approval requests, `configure_billing` reads issuers, providers, provider events and accounting connections, and `approve_money` reads approval requests, with the name of the account. Someone who approves should also get `view_billing`, to see the invoice behind the request.
- `manage_billing` cannot record, return or refund a payment, and `record_payments` cannot refund one or change an invoice. `refund_payments` can only refund. A refund mostly needs a credit note first, and that is `manage_billing`. So doing both in one step takes both permissions.

### Who can grant them

The normal framework rules decide. A project tightens them with two settings the framework already has, `MEMBER_PERMS_PROTECTION` and `APIKEY_PERMS_PROTECTION`.

**Billing takes live money only when both of them name the five staff permissions, and the one for keys also names `groups`, `manage_groups`, `users` and `manage_users`.** An account belongs to the paying customer's group, and groups can manage their own members and keys. So the project says first who may give these out:

```python
MEMBER_PERMS_PROTECTION = {
    "view_billing": "sys.manage_users",
    "manage_billing": "sys.manage_users",
    "record_payments": "sys.manage_users",
    "refund_payments": "sys.manage_users",
    "approve_money": "sys.manage_users",
}
APIKEY_PERMS_PROTECTION = {
    **MEMBER_PERMS_PROTECTION,
    "groups": "sys.manage_users",
    "manage_groups": "sys.manage_users",
    "users": "sys.manage_users",
    "manage_users": "sys.manage_users",
}
```

- Put them in the settings file, beside what the project already protects there. A database setting can add a name, but anyone who may edit settings can take it out again.
- `sys.` asks for a global permission of whoever gives it. Billing only looks whether each name is there. What it asks for is the project's choice. The one above leaves it to the people who manage all users or all groups, who can always give these. With `sys.manage_billing`, whoever sends the invoices could also give out `record_payments` in a group they belong to.
- To give a member, or a customer's or partner's key, a protected permission, staff need global `manage_users` or `manage_groups`, or must be a member of that group (or one above it) and also meet the requirement. For a key they must also be allowed to edit that group's keys: with `manage_groups`, or with `manage_group` in the group.
- The four extra names let a key manage members and other keys, so staff give those out too. From then on, a group cannot make such a key itself. It asks staff.
- **The settings take nothing away.** They count from the next change on. So look once which members and keys hold one of the five already, and which keys hold one of the other four. Include the ones that are switched off, and remove what they should not have.
- When someone no longer needs a staff permission, take it away. Do not only switch off the member or the key.
- Whoever manages a group can read its keys. So a key with staff permissions belongs to a partner's group or your own, above the customers' groups.
- Leave the five out of `USER_PERMS_PROTECTION`. Without an entry, a global permission can only be given by someone with `users` or `manage_users`. An entry replaces that rule.
- Customers need only `view_account_billing`, and `pay_account_billing` for whoever pays. `view_billing` shows internal notes and events.

**Until then,** calls on a live account are refused with `not_supported`: recording a payment, issuing, credit, discounts, a new subscription, and everything a provider would start. The [billing run](calls.md#the-billing-run) does nothing for the account and files `billing:run_failed`, once a day. A `live` provider takes no keys, and the answer to `set_keys` says which names are missing in which setting. So does the server's log, when a payment or an invoice is refused. Test accounts need none of this.

These always work: reading, turning autopay off, stopping a pay link, and recording what a provider says about money it took or sent back. So does ending a subscription that has started. An end on a later day is carried out by the billing run, once the project is set up.

### Tax

| Who | Sets what |
|---|---|
| `configure_billing` | On the issuer: who works out the tax, the rates, the business's own tax numbers, and the rest of its [tax fields](records.md#who-is-billing-and-who-pays). The key of a tax service, on its provider row. |
| `manage_billing` | A line's or a plan's `tax_category`. The customer's addresses, `tax_number` and exemptions. That a tax number is confirmed. |
| `view_billing` | Nothing. Reads all of it, certificate numbers included. |
| Customers | Nothing. They see their own number, whether it is confirmed, and the place and last day of their exemptions. |

- **Confirming a number or adding an exemption takes tax off every later bill.** When it is wrong, the business owes that tax. So only staff do it, after they looked the number up, or read the certificate. Billing checks neither. `confirm_tax_number` needs a reason, and both are events that name the person.
- **The certificate.** `certificate_file` opens through [fileman](../fileman/file.md), with fileman's permissions, not billing's. So whoever checks certificates also needs `view_fileman`. Put the file in a private file manager of the account's own group. In a public one, whoever has its address can read it.
- The certificate number is only in its own record. It is not in lists or downloads, on an invoice, or sent to a tax service.
- What a tax service said about a refusal is for staff, in `error` on a tax record. Customers never see that a draft waits, or why.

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
- Records of the business itself have no group: issuer, plan, shipping option, provider and provider event, accounting connection and accounting link, payout and payout item. An approval request for the limit itself has none either. The framework therefore needs a global permission for them, and group keys cannot reach them.
- `CAN_DELETE` and `CAN_BATCH` are `False` everywhere. `CAN_CREATE` and `CAN_UPDATE` are `False` unless the table in the [REST API](../../web_developer/billing/README.md) lists a create, edit or action. A record with an action needs `CAN_UPDATE = True`, because the framework checks it before running the action.
- `DENY_AI = True`. The Assistant does not use billing records.
- `LOG_CHANGES` stays off, because it writes field values to the log. Billing writes its own `BillingEvent`.

`preview`, `options` and `invoice/import` are not records, so they check for themselves: the caller must be signed in and allowed to create an invoice on the named account. `options` is how staff of one group, or its key, find a plan or a shipping option they cannot list. It shows only what that account can use today.

`invoice_lines/<id>` needs what reading that invoice needs, and `subscription_groups` what reading the subscriptions of the named account needs.

There is no endpoint for totals. The standard lists add up: `GET /api/billing/invoice?_mode=...`, see the [REST API](../../web_developer/billing/README.md#totals). It covers only what the caller can read.

`accounting/export`, `accounting/summary` and `accounting/missing` are not records either. They cover the whole business, so they need `view_billing` or `manage_billing` globally (`@md.requires_global_perms`). A group's staff and its key use the ordinary lists and their downloads. The books of an issuer that is switched off can still be read. `accounting/choices` asks the accounting system what staff can choose, and needs `configure_billing` globally.

### Fields

- `RestMeta.GRAPHS` decides what is returned. `list`, `basic` and `default` hold only what the read permissions may see. Anything more sensitive goes in a separately named graph with `GRAPH_PERMISSIONS`.
- A list downloaded as a spreadsheet uses the `basic` graph, so `basic` holds plain columns and never notes or addresses.
- Lists and exports carry foreign keys as numbers, such as `issuer_id`. A list nests only `account`, and the subscription list also `plan`. Beside those numbers, some lists send one value of the linked row, such as `invoice_number` or `requested_by_name`. All of it is loaded with the page, so a list costs the same number of queries for one row or a hundred.
- The name of whoever did something is never stored. `actor_name`, `requested_by_name` and `decided_by_name` are read from the person each time, so they go when the person is erased. Only staff see them.
- The request ID and fingerprint on an event and on an approval request are in `SENSITIVE_FIELDS`, so they can be neither read nor searched, and no graph lists them. A certificate number is only in the `default` graph of its tax exemption, not in `list` or `basic`. An autopay consent, with the address it came from, and a guest link have no REST access at all.
- `NO_SAVE_FIELDS` lists every field that is not meant to be edited, including `group`, `account`, `mode`, `state`, `revision` and all money fields. A test fails when a model field is neither on that list nor on the short list of editable fields, so a new field is never editable by accident.
- The framework calls a `set_<name>` method for any matching key in the request, so a billing model has one only for an editable field, and for `expected_revision`. `BillingProvider` uses `MojoSecrets` and inherits `set_secret` and `set_secrets`, so it lists `secret`, `secrets` and `mojo_secrets` in `NO_SAVE_FIELDS`. Its keys change only through the `set_keys` action. A reply shows `has_keys` and the `public_key`, which is no secret.

### Changes

`Revisioned`, a small base class in the billing app, is behind every record that has a `revision`: `IssuerProfile`, `BillingAccount`, `Plan`, `Subscription`, `Invoice`, `Payment`, `Discount`, `PendingItem`, `ShippingOption`, `TaxExemption`, `ApprovalRequest`, `BillingProvider`, `PaymentAttempt`, `ProviderCustomer`, `Refund`, `CreditRefund`, `Dispute` and `AccountingConnection`.

- **An edit** sends the fields and `expected_revision`. Billing locks the account (or the row itself, for an issuer, a plan, a shipping option, a provider or an accounting connection), reads the row again, compares the revision, and saves only the columns that changed. A row that moved on gives 409 `record_changed`. The normal framework save writes every column of the loaded row, which could undo a payment made a moment earlier.
- **An action** goes alone. Fields beside it, or a second action, are refused, because the framework saves fields before it runs the action.
- Otherwise edits behave as everywhere in django-mojo: a blocked or unknown field is ignored, and an edit that changes nothing saves nothing.
- An invoice can be edited only while it is a draft. Once issued, no field can change.
- On a provider only `is_active` can be edited, and on an accounting connection also `starts_on` and `posts_to`. Attempts, saved methods, refunds, disputes, payouts and provider events cannot be edited at all.

**A create** of an account, subscription, invoice, payment, discount or waiting charge goes through the billing calls, not a plain save, so the model overrides `create_from_request`. The framework's first check only knows the group in the request. `inputs.account(request, cls)` finds the account and checks the real one with an unsaved row:

```python
row = BillingAccount.get_instance_or_404(pk(request.DATA.get("account"), "account"))
model.rest_check_permission_or_raise(request, "CREATE_PERMS", model(account=row))
```

A tax exemption has no call. It is saved as a plain record, after the same check of its account. Any later record that names an account must do the same. These creates refuse unknown fields, so a misspelled `hold_until` cannot release goods early.

A key names a shipping option or a plan by its `slug`, because it cannot list them. `GET options` gives it the slugs.

### Actions and who may run them

`SAVE_PERMS` opens the door to the record's actions. Most records need one permission for all of their actions, so nothing more is checked: `manage_billing` for an account, a plan, a subscription, a discount, a waiting charge, a tax record and an accounting link, `record_payments` for a dispute, `approve_money` for an approval request, and `configure_billing` for a provider and an accounting connection. An invoice needs `manage_billing` too, and its action `credit_refund` also checks `REFUND_PERMS`, because it sends money. `issue` with `waive` also checks `GOODWILL_PERMS`, because it gives credit nobody paid for.

When an action needs a different permission, `SAVE_PERMS` lists every permission any action needs, and each action then checks its own. A payment does:

```python
class Payment(Revisioned, MojoModel):
    class RestMeta:
        GROUP_FIELD = "account__group"
        VIEW_PERMS = ["view_billing", "manage_billing", "record_payments", "refund_payments"]
        CREATE_PERMS = ["record_payments"]
        SAVE_PERMS = ["record_payments", "refund_payments"]
        RETURN_PERMS = ["record_payments"]
        REFUND_PERMS = ["refund_payments"]
        POST_SAVE_ACTIONS = ["return_payment", "refund"]

    def on_action_refund(self, value):
        self.rest_check_permission_or_raise(self.active_request, "REFUND_PERMS", self)
        ...
```

- `rest_check_permission_or_raise` applies the normal rules for global permissions, members and group keys. The named list must exist and must not be empty, because a missing list counts as open. A test must check every action.
- Every field of `Payment` is in `NO_SAVE_FIELDS`. So someone with only `refund_payments` can refund, and can change nothing else.
- A `CreditRefund` works the same way. Its `go_ahead` needs `manage_billing` and `refund_payments`. One list cannot say that, because any permission in a list is enough. So the action checks two lists, one after the other.
- No record has this yet: where `SAVE_PERMS` is wider than the permission to edit a field, that edit also needs its own `EDIT_PERMS` check.
- An action may return nothing when everyone who can run it can also read the record. The framework then sends the record, so the action calls `self.refresh_from_db()` first. Otherwise it returns the full reply itself, `{"status": True, "data": {...}}`, with a small result instead of the record. Today five do that: `rebill` and `replace` return the new draft, `create_link` the link, `credit_refund` the new record, and `connect` the address to sign in at.
- No action shares a name with an entry in `NO_SAVE_FIELDS`. The framework skips blocked names first, so the action would silently do nothing. A test checks this. For the same reason `Refund.payment` uses the related name `refunds`, which leaves `refund` free for the action.
- `idempotency_key` and `expected_revision` go inside the action's value. `set_keys` takes them too, but a repeat is refused with `record_changed`, not answered from the first. `retry` on a tax record and the actions on an accounting link take neither: a repeat finds it no longer `failed`, or says the same again. Nor does `connect` on an accounting connection, which saves nothing. Nor does `calculate_tax`, which does nothing when the tax is ready.

### Recent login

Recording, returning or refunding a payment, goodwill, a difference that is waived and a credit with its refund included, saying which payment a returned bank transfer had paid, approving or rejecting a request, creating, changing or connecting an issuer, a provider or an accounting connection, and setting a provider's keys ask for a login within the last 15 minutes. So do saving, choosing and removing a payment method on the customer pages, turning autopay on or changing its limit, and ending a subscription there. Paying an invoice, using credit, approving a charge and turning autopay off do not. Nothing may be in the way of a customer who wants autopay to stop. Later, so do the other `configure_billing` changes. This uses the framework's own step-up check, `fresh_auth.require_fresh(request, 900)`, after the permission check. API keys pass it, and a project can switch it off, both as the framework already works.

### Second approval

An issuer may set `second_approval_amount`. At or above it, a person's call becomes an [`ApprovalRequest`](records.md#second-approval), and nothing moves until another person with `approve_money` approves it. Without a limit nothing waits.

This is a rule for the REST endpoints. A project's own Python calls, and its own change of the limit, are trusted and never wait, unless the project uses [`run_or_ask`](calls.md#examples).

| `kind` | Amount that is compared |
|---|---|
| `manual_payment`, `goodwill`, `payment_return` | The payment's |
| `refund` | The refund's. Without an `amount`, what is left of the payment when it was asked for. When that has changed by the time it is approved, the request fails. |
| `credit_note` | Its total, with the tax it gives back |
| `credit_refund` | The credit note's total. The request also has `refund_amount`, what is sent back, which can be less. When either one has changed by the time it is approved, the request fails. |
| `discount` | Its `fixed_amount`. A percent has no amount yet, so it always waits. |
| `pending_item` | Quantity x unit amount |
| `invoice_issue` | What was entered on that invoice, when it was created or later: everything its discounts take off, added together, plus the full price of its `charge` lines. Not the account's own discounts or waiting charges, which had their own check. `item` and `subscription` lines and a quoted shipping price do not count, at any amount. For [an updated bill](calls.md#an-updated-bill) it is what was added since the first one, or how much lower its total is when that is more, plus what `waive` takes off. |
| `subscription_change` | What it gives back, with the tax, when staff lower a plan before its period ends. Any other change of plan never waits. By the time it is approved there can be less to give back, and that goes through. When it is more, the request fails. |
| `limit_change` | Raising or removing the limit always waits. Setting the first one, or lowering it, does not. |

- The limit is one plain number, compared in the smallest unit of each account's own currency. An amount of zero never waits.
- The amount is added to what already went through on that account in the last 24 hours without a second person, so splitting does not avoid the limit. Waiting requests, what a second person approved, and a project's own Python calls do not count. It is added to calls of the same kind, and these count together:
  - **All that lets a customer pay less:** `credit_note`, `credit_refund`, `goodwill`, a fixed `discount`, `subscription_change`, and the part of an `invoice_issue` that is not `charge` lines. That is what the discounts entered on it take off, or how much lower an updated bill is, and what `waive` takes off.
  - **What is sent back:** `refund` and `credit_refund`.
- The call is tried first and undone. So something that cannot work is refused at once, and nobody is asked to approve it.
- Whoever asked can never approve, even a superuser. For an issue, neither can anyone who created or changed that draft. They get `own_request`. Someone who only decided an earlier request for it can approve.
- **Only a person asks, and only a person approves:** signed in, with their personal API key, or with a group API key that [acts as them](../account/api_keys.md#acting-as-a-member-user--override_user) (`override_user`).
- Any other group key works below the limit only, and so does a [group token](../account/auth.md#what-a-group-token-can-and-cannot-do). A call that would wait gets `person_needed`, and no request is saved. That includes every percent discount. The key can still change a draft, and reject a request. If it tries to approve one, it gets `own_request`.
- So an integration that moves larger amounts uses a key that acts as a person. That person then counts as the one who asked, so somebody else approves. Give `approve_money` to other people than those who make or hold such a key.
- A request made with an earlier version by a group key that does not act as a person can only be rejected. `approve` answers `person_needed`. A person can then ask again.
- `approve_money` is enough to approve. Held on a group it covers that group's accounts. A `limit_change` has no account, so it needs the permission held globally.
- A request that is approved but no longer works, or would now move another amount, becomes `failed`. An issue also fails when the draft changed after it was asked for.
- When an [online payment](calls.md#an-open-online-payment) is on its way for that invoice, `approve` answers `payment_in_progress` and the request keeps waiting. The same goes for an issue whose [tax](calls.md#when-there-is-no-answer) nobody can work out now. When the tax has changed since it was asked for, the draft did too, and the request fails.
- An online payment never waits for a second person. Neither does the [billing run](calls.md#the-billing-run).
- An agreed price on a subscription is not compared with the limit, however low it is. A discount for a subscription is a percentage, so where there is a limit it always waits.
- A request ends 7 days after it was made.
- Raising the limit must be an edit of the issuer with nothing else in it.

### Errors

Standard refusals from the framework are unchanged: `error` and `code`, where `code` is the HTTP status. Refusals with a billing reason also carry `error_code`. The billing app raises `BillingError`, a `MojoException` of its own. Its `billing_errors` decorator, used on billing routes only, turns that into `{"status": False, "error": ..., "code": ..., "error_code": ...}`. No framework change is needed.

### What stays custom

| Part | Why |
|---|---|
| `idempotency_key`, `expected_revision` | The framework has no equivalent, and repeating a money request must be safe |
| Paying and saved methods on the customer pages | They talk to the provider and return the page to go to |
| Provider webhooks | There is no signed-in caller, and the signature is on the raw body |
| [Pay-by-link](#pay-by-link) | There is no signed-in caller |
| Printing from the customer pages | The answer is a link, not a record |
| `preview`, `options` and the four `accounting/` reads | They save nothing and have no record |
| `accounting/callback` | There is no signed-in caller. QuickBooks sends staff there after they signed in. |
| `invoice/import` | It makes an invoice that is issued, with fields that no other invoice may set |
| The bank details for a transfer | They are read from the provider and never stored, so that no graph, list or export can show them |
| Autopay, approving a charge, and changing or ending a plan on the customer pages | They are the customer's own decisions. Staff can only stop autopay, and have records of their own for the rest. |

## Customer pages

These are for a customer looking at their own account. They use thin handlers of their own, in `rest/customer.py`. They read accounts, invoices, subscriptions, online payments, saved methods and autopay. They start a payment, change a saved method, turn autopay on or off, approve a charge, use credit, and change or end a subscription.

| Permission on the group | Allows |
|---|---|
| `view_account_billing` | See accounts, issued and void invoices, without an import that was undone, with their payments and credit notes, how an online payment is doing, masked saved methods, subscriptions, the next invoice and autopay. Print an invoice or receipt. |
| `pay_account_billing` | Pay an invoice online or with the account's credit. See the bank details for a transfer. Save, choose and remove payment methods. Turn autopay on and off, and approve a charge that waits. It does not open the pages that only read, so give `view_account_billing` with it. |
| `change_account_plan` | End a subscription, when the issuer's `customer_can_cancel` is on. Change the plan or the number of seats, when `customer_can_change` is, to a plan with `customer_can_choose`. Take back what a customer asked for. |

- The server finds the accounts from the caller: the active groups a person is a direct member of, or the group an API key belongs to. It never takes an account from a `group` parameter. Someone in several groups picks from the accounts already found for them.
- A group API key with one of these permissions can use these endpoints too, for its own group's accounts only. This is how a third party's own page lets customers pay.
- For a personal account, only that user has access, and may do everything. A group API key never reaches it, not even one linked to that user. A personal API key acts as its user, so it does.
- Where someone has two memberships in one group, the newest decides, as in the framework.
- Each handler returns one **fixed** graph: `customer`, or `customer_detail` for one invoice. It never passes a customer request to `on_rest_get` or `on_rest_list`, because those follow the caller's own `graph` and filters.
- The customer graph shows `uuid`, never the numeric `id`, and lists no raw foreign key. The one exception is `group` on `my/accounts`, the id of the group that pays. The project's own pages know it already, and need it to match the two.
- A test checks that every customer graph exists, because the serializer falls back to `default` when one is missing.
- An unknown, malformed or draft invoice and someone else's give the same 404. So does an invoice the caller may see but not pay. The same goes for a payment and a saved method.
- Later, with no task yet: a changed saved method emails the billing contact.

### What autopay consent keeps

Each time a customer turns autopay on, or changes the limit, billing keeps a row that is never edited, only ended:

- the exact words they were shown. The page sends back their `version`, so nobody agrees to words that changed in the meantime.
- the person, the time, their address and the limit, and the first due date it covers.
- A group's key may do this too. Then the person is empty, and the `autopay.turned_on` event names the key.

Staff can end a consent and never give one. They cannot approve a charge either.

**When a person or a group closes,** autopay charges nothing more: the person is inactive, or the group or one above it is. The invoices keep coming, because billing never decides about service. So the project must end the subscriptions too.

## Parent and child groups

These rules are for the customer pages. The staff permissions above follow the framework instead, where a permission held on a parent group also covers the groups below it.

1. An invoice belongs to one paying account. On the customer pages, only that account's own members and keys can see it.
2. Being a member of a **child** group never shows the parent's billing.
3. Being a member of a **parent** group does not show a child's billing. To let someone see it, add them to the child group.

Later, with no task yet, a child's account can open itself to one parent:

4. `allow_parent_access` is off by default. Only staff can turn it on, for one named parent.
5. When it is on, the person still needs the customer permission on their direct membership of a parent. That parent must be the approved one and still be above the child. A disabled group anywhere in the chain blocks it.
6. When a parent pays for a child, the invoice belongs to the parent. The subscription will then name the child. Members of the child with `view_account_billing` see the plan name and "Billed to your parent organization", with no amount or payer name.
7. Moving a group turns `allow_parent_access` off for that group **and every group below it**, and records an event for each.

The customer handlers read the person's own membership row, or the key's own permissions, and never use `Group.user_has_permission`, which accepts global permissions and always walks up to parents. A key counts as a direct member of its own group.

## Pay-by-link

Whoever holds the link can use it, without signing in. How to make one is in [calls.md](calls.md#pay-links-and-printed-bills).

- The link shows and pays **one** issued invoice. It never shows other invoices, saved methods or account details beyond that invoice. It does show what is on the bill, so also what paid it, such as "Visa ending 4242", and the list of each subscription with its `reference` and the facts in `detail`. The answers hold no `id` and no `uuid`, and not the customer's billing email.
- The token has 256 random bits. Only its hash is stored. It expires, can be revoked, and stops when the invoice is void. After payment it shows the receipt until it expires.
- A link that was emailed also stops when its address is no longer one of the account's billing addresses. This is checked each time it is used.
- The token travels in the URL fragment and is posted in the request body, so it stays out of server logs, referrers and analytics. The page takes it out of the address bar. No link is made while `MOJO_SENSITIVE_BODY_PATHS` does not cover the billing path.
- The [way back](calls.md#a-way-back-to-your-pages) on the page leads only to the issuer's `return_origins`. Only the project's own server can set it.
- The page sends `Referrer-Policy: no-referrer`, `Cache-Control: no-store` and a policy that blocks framing and any script but its own.
- Requests are limited to 120 a minute for one address, and starting a payment to 10 an hour for one link. Every bad, expired or revoked token gives the same answer.
- A guest always pays the full balance. They cannot save a payment method or turn on autopay. The attempt has the `source` `guest`, and the provider's page shows none of the customer's saved methods and not their email.
- When someone chose a bank transfer for the invoice, the page says only that one is expected. How much arrived and where to send it is shown for a transfer that was started from a link, and never for one of a signed-in customer.
- The link that [`my/print`](../../web_developer/billing/README.md#print-an-invoice-or-receipt) gives a signed-in customer lasts 15 minutes and cannot pay.

## Payments and providers

How it works is in [providers.md](providers.md).

- The browser never sends a currency, provider or account reference. A signed-in customer may ask to pay part of an invoice, and the server requires more than zero and no more than the balance.
- Card and bank details are typed on the provider's page. They never reach the project.
- The bank details that a customer sends a [transfer](providers.md#bank-transfers) to are the business's own at the provider. `my/transfer` gives them to who may pay the invoice, and `transfer` to staff with a permission that reads it. Billing never stores or logs them.
- `return_url` must be on the issuer's `return_origins`, or be the page of our own pay links. No open redirects.
- Money is recorded only from a fresh read of the provider. The provider's account, mode, customer, our reference, the amount and the currency must all match the attempt.
- The provider's mode and account are checked when keys are saved. Test keys are refused in `live` rows, and live keys in `test` rows.
- Keys can be replaced but never read back, except the `public_key`, which every payment form shows. The `client_secret` of a form goes only to the caller of `my/pay`, and is not stored or logged. Error text shown to users is billing's own and never includes a provider's.
- A webhook has no signed-in caller, so only a valid signature counts. It only says which record to read.
- Autopay always charges the full balance, after the account's credit. So does a guest.
- A [daily check](providers.md#the-daily-check) confirms that the key still belongs to the stored account, and that each payment is there with its amount.

## Output and stored data

- Customer responses come from the fixed customer graphs. They match the lists in the [REST API](../../web_developer/billing/README.md), and the caller cannot choose another.
- Customers never see internal notes, staff names, the reason for a discount, charge or credit note, the names of discounts, manual payment references, provider references, fees, payouts, delivery history, other accounts or accounting codes. Of tax they never see which service worked it out, a tax warning, or the reason for an exemption.
- Descriptions, names, notes and `detail` are plain text, returned exactly as stored. Whoever shows them must escape them. Billing's own pages and printed invoices do. A logo is an `https` address the business chooses.
- An email subject contains the business name, and one of these at most: an amount, a day, a number of bills or the invoice number. Or it names a card or bank with its last four digits, without the business. The mail app keeps a copy of each email, in which billing takes the token out of every link.
- The [accounting spreadsheet](accounting.md#the-spreadsheet) puts an apostrophe before any text cell that starts with `=`, `+`, `-`, `@`, tab, return or a new line, because a spreadsheet would run it as a formula. Its own amounts and quantities get none.
- Logs and incidents contain record ids, never names, addresses, tokens or provider bodies. The framework copies request bodies into error incidents, so a project that turns billing on lists the billing path in the existing `MOJO_SENSITIVE_BODY_PATHS` setting. Billing warns at startup when it is missing, refuses to add a provider or its keys, and never puts a token or address in an error message or log line itself. A test posts a guest token to a failing endpoint and checks that no incident stores it.
- Later, with no task yet: erasing a person removes contact details from the account. Issued invoices are kept for the legal retention period.

## Accounting connection

An accounting connection and its links need a global permission. Test documents never reach a live connection: see [Test and live never mix](accounting.md#test-and-live-never-mix).

- Connecting [QuickBooks](accounting.md#connect-a-company) uses a one-time `state` that lasts an hour. It says which connection, who began it and which page to go back to. The callback trusts nothing else. It is not tied to a session, because somebody else may have the QuickBooks login. So send the address only to a person who should connect their company here.
- A new connection is off. Staff see the company's name before they choose its accounts and switch it on.
- Another company is refused once anything was sent, and so is a company that has another connection.
- The tokens are stored encrypted. No graph, event, log or error has them. The app's own keys are in the settings file only.
- Making a connection, choosing its accounts and connecting need `configure_billing`, global, and a recent login. What to do about a refused document needs `manage_billing`, global. Group staff and group keys reach neither.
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

### Changed when the first part was built

| Before | Now |
|---|---|
| A credit ledger, `CreditEntry` | Credit is the unused part of a payment |
| `AllocationRelease` rows | A negative `PaymentAllocation` |
| A separate `IdempotencyRecord` | The `BillingEvent` row is the receipt |
| Lock order over six tables | One lock on the account, then the number sequence |
| `actor` argument on every call | `request`, read with the framework's own helper |
| `record_payment` as an invoice action | `POST payment`, so one payment can pay several invoices |
| `billing` could read | `billing` alone opens nothing |
| Unknown fields refused on an edit | Ignored, as everywhere in the framework. Actions, and creating an account, invoice or payment, still refuse them. |

### Changed when pricing was built

| Before | Now |
|---|---|
| `InvoiceLineDiscount` rows | Each line keeps its shares in `discounts` |
| A `Discount` for an account, a subscription or an invoice | A row only for an account's own discount. One for a single invoice lives on that draft. |
| `grant_credit`, an account action | `POST payment` with `method_kind` `goodwill` |
| `change_approval_limit`, an issuer action | An ordinary edit of the issuer, which waits |
| Waiting requests count towards the 24-hour total | Only what went through without a second person counts |
| Void reverses what is left after credit notes | An invoice with a credit note cannot be voided |
| An hourly run ends old approval requests | Checked when a request is read and when it is decided |

### Changed when online payment was built

| Before | Now |
|---|---|
| A `Payment` that is `pending` or `failed` | Those live on the `PaymentAttempt`. A `Payment` exists only once the money arrived. |
| `my/pay` returns a short-lived token for the browser | It returns `redirect_url`, a page of the provider |
| `IssuerProfile.provider` | The provider row names its issuer and `mode`, one active row for each |
| The previous webhook secret is kept for a while | One secret. The provider sends a refused webhook again. |
| A second idempotency key on the attempt | Its `uuid` |
| A provider lists what changed since a time | Billing reads its own open attempts again |
| A handler gets a small list of fields | It gets the `BillingEvent` |
| Autopay, disputes and payouts in the same part | Autopay came with subscriptions, disputes and payouts with the `stripe` provider. |

### Changed when subscriptions were built

| Before | Now |
|---|---|
| A list nests only `account` | The subscription list also nests `plan` |
| Every change of autopay asks for a recent login | Turning it on does. Turning it off never does. |
| Customers never get a numeric id | `my/accounts` also sends the id of the group that pays |
| `GET /api/billing/summary` | The standard lists add up |
| `billing_key` and `rebill_allowed` on an invoice | One line per subscription and period, enforced by the database, and `rebill` |
| `autopay_reason` and who decided | The `autopay.held` and `autopay.approved` events |
| Staff rights to change or cancel, on each account | `customer_can_cancel` and `customer_can_change` on the issuer |
| A setting that turns the daily run on | An hourly run, which has nothing to do without subscriptions |

### Changed when accounting was built

| Before | Now |
|---|---|
| A connection of kind `export` | The spreadsheet needs no connection |
| An action to disconnect | A plain record with `is_active` |
| A stored queue with `queued` rows | What waits is worked out from the events. A link exists only for what was tried. |
| A document waits until its lines have a code | It goes with an empty one, and staff see the lines in a list. In QuickBooks they are booked on one chosen product. |
