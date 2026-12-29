# Billing REST API

Billing accounts, plans and subscriptions, invoices, discounts, shipping, tax, credit notes, recorded and online payments, autopay, pay links, customer emails, account credit and a spreadsheet for accounting. Rules are in the [developer pages](../../django_developer/billing/README.md).

**What exists now**

| For | Endpoints |
|---|---|
| Staff and integrations | [`issuer`, `account`, `plan`, `subscription`, `invoice`, `payment`, `discount`, `pending_item`, `shipping_option`, `credit_note`, `approval`, `event`, `notice`, `attempt`, `refund`, `credit_refund`, `dispute`, `payout`, `payout_item`, `provider`, `provider_event`, `accounting`, `accounting_link`](#record-endpoints), [`invoice_lines/<id>`, `subscription_groups`](#many-subscriptions-on-one-bill), [`credit_refund/preview`](#credit-and-refund-in-one-step), [`tax_exemption`, `tax_record`](#tax), [`transfer/<id>`](#bank-transfers), [`preview`](#preview), [`options`](#options) and [`accounting/export`, `accounting/summary`, `accounting/missing`, `accounting/choices`](#accounting) |
| Customers | [`my/accounts`, `my/overview`, `my/invoices`, `my/invoice/<uuid>`](#customer-endpoints), [`my/invoice_lines/<uuid>`, `my/subscription_groups`](#many-subscriptions-on-one-bill), [`my/subscriptions`, `my/cancel/<uuid>`](#subscriptions), [`my/pay/<uuid>`, `my/payment/<uuid>`, `my/transfer/<uuid>`, `my/use_credit/<uuid>`](#pay-an-invoice-online), [`my/autopay`, `my/approve_charge/<uuid>`](#autopay), [`my/methods`, `my/save_method`, `my/default_method/<uuid>`, `my/remove_method/<uuid>`](#saved-methods), [`my/print/<uuid>`](#print-an-invoice-or-receipt) |
| Whoever has a pay link | [`pay`, `guest/invoice`, `guest/lines`, `guest/pay`, `guest/payment`](#pay-by-link) |
| The payment provider | [`webhook/<uuid>`](#webhooks) |

Everything marked **Later** is a design contract and does not exist yet. Online payment works with live money too, but has been tried in test mode only.

## Basics

- Money is a whole number in the currency's smallest unit, always sent with `currency`. That is cents for US dollars and euros, but not every currency has a smaller unit: `3500` in `JPY` is 3,500 yen. Show it with the number of decimals ISO 4217 gives the currency. Keep that in a small table of your own: `Intl` in the browser shows none for some currencies that have two, such as `HUF` and `IDR`.
- Only an issuer, a shipping option, a plan's price, and an account when it is created, accept a `currency`. Changing an issuer's affects new accounts only. Everything else uses its account's.
- Dates are `YYYY-MM-DD`. Send `hold_until` as ISO 8601 text with a time zone, such as `2026-12-15T00:00:00Z`. In replies it has the same format as `created` and `modified`, the usual django-mojo one.
- Staff records use the numeric `id`, like every other django-mojo model: `<endpoint>/<id>`, with `id` in each row. This fits `defineModel` in portal-mojo. Customers and guests only ever see `uuid`.
- Creating a subscription, an invoice, a discount or a waiting charge, recording a payment, paying online and every action but `calculate_tax`, the `retry` of a tax record and those of an accounting connection or link need an `idempotency_key` (a UUID, new for each thing the person does). Repeating it returns the same record and does nothing more. In an action it goes inside the action's value. Creating an account, an issuer, a plan, a shipping option, a provider or an accounting connection takes none: a repeat answers `already_exists`. Creating a tax exemption takes none either, and a repeat makes a second one.
- Edits need `expected_revision`, the `revision` you loaded. A stale one returns 409 `record_changed`: reload and show the person what changed. In an action it also goes inside the value. When recording a payment it is the **account's** revision.
- Success is `{"status": true, "data": {...}}`. Lists add `count`, `start` and `size`.
- Errors are `{"status": false, "error": "plain message", "code": <HTTP status>}`. A refusal with a billing reason also has `error_code`, listed below. Ordinary framework refusals, such as a missing permission, have only `code`.
- A person's call that needs a second person also answers 200, but `data` holds only `approval`, never the record or its `id`. Nothing has moved yet. Look for `data.approval` before you use `data` as a row. See [Second approval](#second-approval).

| HTTP | `error_code` | Meaning |
|---|---|---|
| 400 | `invalid_field` | A value is missing, wrong or unknown. `error` says which. |
| 400 | `idempotency_key_required` | Send a request ID |
| 400 | `not_supported` | This account cannot pay online, or its provider cannot do this. On a `live` account, the server is not set up for [live money](../../django_developer/billing/access.md#who-can-grant-them) yet. On `my/cancel`, customers of this business cannot end a subscription themselves. On a provider, a pay link or an accounting connection, the server's settings do not allow it. On `send`, email is switched off. `error` says which. |
| 403 | `own_request` | Another person must approve this request, signed in or with a key that acts as them |
| 403 | `person_needed` | This amount needs a [second person](#second-approval), so a person must ask for it, signed in or with a key that acts as them. No request was saved and no money moved. On `approve`: a key asked for this one. Reject it, and let a person ask again. |
| 404 | `not_found` | On customer endpoints, also used for another customer's record. On a payment, an invoice that is not on that account. On an invoice, a line, discount or shipping option that is not there. On `my/pay`, also a saved method that cannot be used. On `guest/`, a link that does not work, for whatever reason. On a new subscription, a plan that is not there or takes no new ones. |
| 409 | `record_changed` | Someone else changed it. Reload. On `my/autopay`, the words changed: show them again. |
| 409 | `idempotency_conflict` | This request ID was used for something else |
| 409 | `wrong_state` | Not possible any more, for example editing an issued invoice, voiding one that has a credit note, paying one that owes nothing, approving a rejected request, turning on autopay without a saved method, billing a period again that has been billed, using a bank transfer when no money arrived, refunding a payment that the bank can still take back or may have taken back, trying an accounting document or a tax record again that has not failed, switching on an accounting connection that still misses something, confirming a tax number that is not there, or working out the tax of an issued invoice |
| 409 | `already_exists` | This payer already has an account, the `slug` of an issuer, plan or shipping option is taken, the issuer already has an active provider for this `mode`, it already has this accounting connection, or another account is this customer in the accounting system |
| 409 | `payment_in_progress` | An online payment on this invoice is on its way or not settled yet. Wait for it. |
| 409 | `tax_needed` | The tax of this draft must be worked out first. Rare: billing does it by itself. Send the request again. |
| 409 | `dispute_open` | The customer's bank has taken money of this payment back. It cannot be refunded until the dispute is over. |
| 422 | `tax_problem` | The tax cannot be worked out until someone corrects something. The invoice's [`tax_problem`](#tax) says what. |
| 422 | `over_limit` | More than the invoice owes, the payment has left, the credit, or what is left to credit on a line. When paying online, also more than the business takes in this way. |
| 422 | `payment_refused` | The provider refused the payment. `error` says why, in billing's own words. Try again with a new `idempotency_key`. |
| 503 | `provider_unavailable` | The payment provider did not answer. Send the same request again, with the same `idempotency_key`. |
| 503 | `tax_unavailable` | The tax service did not answer, or is not set up. Nothing was issued, and a sign-up was not made. The same request can be sent again later, with the same `idempotency_key`. |

Later: `hold_active` (409).

Without an `error_code`: 400 and 404 from the framework itself (such as a missing record on a record endpoint), 401 or 403 (not signed in, or no permission), 429 (too many requests) and 440 (sign in again).

### Integrating with an API key

Give the group's API key the billing permissions the integration needs, and call the same endpoints with `Authorization: apikey <token>`. The key reaches its own group's accounts and those of the groups below it. Staff of the business give it these permissions: a group's own manager may not be allowed to.

| The integration needs to | Permission |
|---|---|
| Read accounts, subscriptions, invoices, payments, online payment attempts, discounts and credit notes | `view_billing` |
| Create accounts, start and end subscriptions, price, create, issue and email invoices, give discounts, tax exemptions and credit notes | `manage_billing` |
| Record payments, returns and goodwill | `record_payments` |
| Ask for what [waits for a second person](#second-approval), from the business's approval limit up | The same, on a key that [acts as a person](../account/api_keys.md#acting-as-a-member--user-and-override_user): `user` set and `override_user` on. Then that person's permissions in the group count, not the key's. Another key gets `person_needed`, also when only its `user` is set. |
| Reject what waits for a second person. To approve, use a key that acts as another person than the one who asked. | `approve_money` |
| Let customers pay online, use autopay and approve charges from its own pages, through the [`my/` endpoints](#customer-endpoints) | `view_account_billing` and `pay_account_billing` |
| Let customers end a subscription there | `change_account_plan` |

On the `my/` endpoints a group key reaches only its own group's accounts, not those of the groups below it.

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

If the business has set an approval limit, a payment from that amount up needs a key that acts as a person. Payments recorded on the same account in the last 24 hours without a second person are added to it, so a smaller one can need it too. It then answers with `data.approval`. Keep the request ID: sending the same call again later returns the payment once another person has approved it. Any other key gets 403 `person_needed`, and no request is saved.

Business-wide records, such as issuers, plans, shipping options and providers, need a global permission, so a group key cannot list them. It names them by their `slug`. The business gives it the issuer's, which is needed only when there is more than one active issuer. [`options`](#options) lists the plans and shipping options an account can use, with their prices.

## Customer endpoints

Needs a signed-in person, or a group API key that holds the permission. The server finds the accounts. A `group` parameter never adds one.

| Endpoint | Purpose |
|---|---|
| `GET /api/billing/my/accounts` | Accounts this person can use, and what they may do there |
| `GET /api/billing/my/overview?account=<uuid>` | What one account owes, its credit, and the next invoice |
| `GET /api/billing/my/invoices` | Issued and void invoices, newest first. One that was [imported by mistake](#an-invoice-that-was-sent-elsewhere) is left out. `account=<uuid>` narrows it to one account, and `open=1` to what is still owed. |
| `GET /api/billing/my/invoice/<uuid>` | One invoice or receipt |

- These four need `view_account_billing` on the caller's own membership of the group, or on the group's API key. A person's own account needs no permission. Staff permissions do not open these endpoints. A caller with nothing to see gets an empty list.
- Being a member of a parent group does not show a child group's bills. Add the person to the child group.
- On these lists, only `start`, `size` (at most 100, default 10), `account` and `open` are read. `graph`, `sort`, `search`, filters and `download_format` have no effect.

### What customers see

This is the complete list. Anything else is staff only.

- **Account**: `uuid`, `name`, `mode`, `currency`, `credit_amount`, `billing_address`, `shipping_address`, `tax_number`, `tax_number_confirmed` (whether the business has checked it), `tax_exemptions` (`region`, such as `XX-YY`, and `expires_on`, the last day or `null`, of those that count today), `group` (the id of the group that pays, or `null` for a person's own account), `can` (`pay`, `cancel` and `change`, whether this caller may). To change an address or a tax number they ask the business.
- **Overview**: `currency`, `balance_amount` (all that is owed), `overdue_amount`, `credit_amount`, `next_invoice` (`date`, `estimated_amount` and `plus_tax`, or `null` when no subscription brings one). With `plus_tax` the estimate is before tax, so show "plus tax".
- **Invoice in a list**: `uuid`, `number`, `status`, `mode`, `currency`, `tax_amount`, `total_amount`, `balance_amount`, `issued_on`, `due_on`, `revision`, `needs_approval` (an automatic charge waits for the customer), `charge_on` (the day autopay will charge it, or `null`)
- **Full invoice**: the list fields plus `account` (its `uuid`), `subtotal_amount`, `discount_amount`, `shipping_amount`, `credited_amount`, `paid_amount`, `po_number`, `reference`, `bill_to` (`name`, `address`, `email`, `tax_number`), `ship_to` (an address, or `{}`), `shipping_name` (empty without shipping), `issuer` (`name`, `address`, `email`, `timezone`, `logo_url`, `brand_color`, `footer`, and `tax_ids`, a list of `name` and `value`; an older invoice can lack the last four, and `bill_to` its `tax_number`), `pay_by` (the bill of an [offer](#change-a-plan): when it is over, or `null`), `taxes` (one row for each rate: `name`, `percent`, `taxable_amount`, `amount`), `tax_notes` (texts to print, such as that the customer accounts for the tax), `customer_note`, `payment_instructions`, `lines`, `payments`, `credit_notes`, `replaces` and `replaced_by` (`uuid` and `number` of the invoice whose place this one took, or that took its place, or `null`), `can_pay_online`, `pay_with` (how the balance can be [paid online](#pay-an-invoice-online) now), `transfer` (the bank transfer it waits for, or `null`), `refunds`, `is_disputed` (the customer's bank has an open dispute about a payment on it)
- **Transfer**: `url` (the provider's page with the bank details), `waits_until` (a date), `missing_amount` (all of it, or what a transfer that arrived was short of). See [Bank transfers](#bank-transfers).
- **Refund**: `amount`, `currency`, `status`, `created`, of the online payments started for this invoice, or made together with a credit note of it. One that still waits for returned goods is not shown. On `action_required`, tell the customer to look for an email that asks for their bank details. `submitted` is on its way, `succeeded` sent, `failed` did not arrive.
- **Line**: a row of the bill. Many subscriptions with the same plan, price, days and tax are one: "150 × Pro, $12.00 each". `row` (its number), `kind`, `title` ("Pro"), `description` (the text to show), `count` (how many subscriptions, and 1 on a row that is for none, such as setup work), `quantity` (all of them together, as text such as `150` or `1.5`), `unit_amount` (the price for a whole period), `each_amount` (what one cost in these days, or `null` when that is no whole amount), `interval` (`month`, `year` or empty), `is_part` (less than a whole period), `list_amount`, `discount_amount`, `waived_amount`, `net_amount`, `tax_amount`, `tax_name`, `tax_percent` (text such as `8.25`), [`zero_tax_reason`](#tax) (why it has no tax, or empty), `detail` (empty when `count` is above 1), `period_start`, `period_end` (the first day it covers, and the first day after it, or `null`). The rows add up to the bill. [Each subscription](#many-subscriptions-on-one-bill) has a list of its own.
- **Credit note**: `number`, `issued_on`, `tax_amount` (the part of the total that is tax), `total_amount`, `customer_note`
- **Payment on an invoice**: `uuid`, `status`, `amount` (what it pays on this invoice), `currency`, `method_kind`, `paid_with`, `brand`, `last4`, `received_on`. They add up to `paid_amount`. A returned payment is not listed. `method_kind` `goodwill` is credit from the business. Do not show it as money the customer paid. `card` always came through the provider.
- **Online payment**: `uuid`, `status`, `amount`, `currency`, `transfer`, `paid_with`, `brand`, `last4`
- `paid_with`, `brand` and `last4` say what an online payment was made with, saved or not. `paid_with` is `card` ("Visa ending 4242"), `bank_debit` ("Bank account ending 6789"), `bank_transfer` ("Bank transfer") or empty. `brand` is the card's brand or the bank's name as the provider writes it, such as `visa`, so make the first letter a capital. Each can be empty: then leave out that part. On an online payment they are empty until the customer has chosen, and there already while a bank debit is on its way. A printed bill and the page behind a [pay link](#pay-by-link) show them too, so whoever holds the link sees "Visa ending 4242".
- **Saved method**: `uuid`, `kind` (`card`, `bank`, `other`), `brand`, `last4`, `exp_month`, `exp_year`, `is_default`, `needs_action`
- **Subscription** and **autopay**: [below](#subscriptions)

| `status` | Show it as |
|---|---|
| `open` | To pay |
| `part_paid` | Partly paid |
| `processing` | Processing. A payment for the whole balance is on its way. |
| `overdue` | Overdue |
| `paid` | Paid |
| `credited` | Credited. The whole amount was cancelled by credit notes. |
| `closed` | Closed. Nothing more to pay, but it was not fully paid. |
| `void` | Cancelled |

The amounts add up like this: `subtotal_amount - discount_amount + shipping_amount + tax_amount = total_amount`, and `balance_amount = total_amount - credited_amount - paid_amount`, less anything the business has written off. A void invoice owes nothing. A `waived_amount` above zero is shipping that became free.

An invoice with `mode` `test` is not a real bill. Mark it clearly.

### Many subscriptions on one bill

An account can have hundreds of subscriptions. Its bill has a row for each kind, and these have each of them, for when someone opens it.

| Endpoint | Needs | Returns |
|---|---|---|
| `GET /api/billing/my/invoice_lines/<invoice uuid>` | What `my/invoice` needs | A list of what is on the bill |
| `GET /api/billing/invoice_lines/<invoice id>` | `view_billing`, as for the invoice | The same for staff, with the ids in `line` and `subscription` |
| `POST /api/billing/guest/lines` | The `token` of a [pay link](#pay-by-link) in the body | The same as for the customer |
| `GET /api/billing/my/subscription_groups?account=<uuid>` | `view_account_billing` | What the account has now, as a row for each plan and price |
| `GET /api/billing/subscription_groups?account=<id>` | `view_billing` | The same for staff |

What the first three take, all optional:

| Parameter | Meaning |
|---|---|
| `search` | A part of the name, the plan or a fact in `detail` |
| `title` | Only those with this `title` |
| `row` | Only those of one row of the bill, by its number |
| `start`, `size` | The page: at most 100, 10 without it |
| `download_format=csv` | A spreadsheet of all that was found, in place of a page |

An entry has `row`, `name` (what the subscription was called when it was billed), `title`, `facts` ("serial number 9001", from `detail`), `note` (the plan and the facts in one text, with the days when it is a part period, or when the subscription has more than one whole period on the bill), `detail`, `quantity` (text), `unit_amount`, `list_amount`, `discount_amount`, `waived_amount`, `net_amount`, `tax_amount`, `period_start`, `period_end`, `currency` and `amount_text` (`net_amount` as `$12.00`). They are in the order of their names, with 2 before 10. A subscription with a part month and the next month on one bill has two. What is not for a subscription, such as setup work, is on the bill and not in this list.

A row of `subscription_groups` has `plan` (`slug`, `name`), `interval`, `unit_amount` (today's price of one), `currency`, `count` (subscriptions), `quantity`, `amount` (all of them for one period), and how many are `ending` and `changing`. While a plan has no price yet, because it starts later, `unit_amount` is `null` and `amount` 0. It leaves out those that ended. To open one, ask [`my/subscriptions`](#subscriptions) with the `account`, its `plan` and `open=1`. Two rows of one plan, at two prices, open the same list.

### Pay an invoice online

| Endpoint | Permission | Purpose |
|---|---|---|
| `POST /api/billing/my/pay/<invoice uuid>` | `pay_account_billing` | Start a payment |
| `GET /api/billing/my/payment/<payment uuid>` | `view_account_billing` | How it is doing |
| `GET /api/billing/my/transfer/<invoice uuid>` | `pay_account_billing` | The bank details for a [transfer](#bank-transfers) it waits for |

The full invoice has `pay_with`, the ways to pay its balance now: some of `card`, `bank_debit` and `bank_transfer`. Show a pay button for a card or a bank debit, and a second one for a [bank transfer](#bank-transfers), which needs no page. To give the card and the bank debit a button each, send the `pay_with` of the one they pressed. The list is empty, and `can_pay_online` is `false`, while money is on its way, while autopay is charging it, while a payment needs a person, or when the business takes no online payment of this amount. The list says how the invoice can be paid, not that this caller may: without `pay_account_billing`, `my/pay` answers 404.

```
POST /api/billing/my/pay/<invoice uuid>
{"idempotency_key": "<uuid>", "return_url": "https://app.example.com/billing"}
```

```json
{"status": true, "data": {
  "payment": {"uuid": "5b0c...", "status": "waiting", "amount": 12000, "currency": "USD", "transfer": null,
              "paid_with": "", "brand": "", "last4": ""},
  "redirect_url": "https://...", "form": null}}
```

| Field | You send | Notes |
|---|---|---|
| `idempotency_key` | Required | New for each try. A double click with the same one gets the same page. |
| `return_url` | Required, but not with `transfer` | Where the provider sends the customer back to. It must be on the issuer's `return_origins`. |
| `method` | Optional | The `uuid` of a saved method, to charge it at once. Without it the customer gets a page. |
| `pay_with` | Optional | `card` or `bank_debit`: the page or form offers only that. The business must take it at this amount, or the answer is 422 `over_limit`. The invoice's `pay_with` says that for the whole balance. Not together with `method` or `transfer`. |
| `amount` | Optional | To pay a part. The balance without it, and never more. |
| `embedded` | Optional, `false` | `true` for [a form in your own page](#a-payment-form-in-your-own-page) instead of the provider's. `form` is then set, and `redirect_url` is `null`. |
| `transfer` | Optional, `false` | `true` to pay by [bank transfer](#bank-transfers). `redirect_url` and `form` are `null`, and `payment.transfer` says where to send the money. |
| `expected_revision` | Optional | The invoice's `revision`, to refuse when the bill changed since it was shown |

An unknown field is refused.

1. If `redirect_url` is set, send the customer there. They type their card or bank details on the provider's page. If it is `null` and `form` is too, there is nothing for them to do on a page.
2. Keep `payment.uuid`. Coming back to `return_url` proves nothing, so ask `my/payment/<uuid>` until `status` is no longer `waiting`.
3. Read the invoice again.

`my/payment` returns the same fields as `payment` above. It asks the provider at most once every 3 seconds, and otherwise answers what is stored. Its `uuid` is not the `uuid` of a payment on the invoice.

| `status` | Meaning | What to do |
|---|---|---|
| `waiting` | Not finished, or not known yet | Ask again every few seconds. After 30 seconds, say that there is no result yet and let them pay. |
| `pending` | The money is on its way. A bank debit can take days. | Stop asking. The invoice shows `processing` when it covers the whole balance. |
| `awaiting_transfer` | The customer chose a [bank transfer](#bank-transfers), and it has not arrived, or not in full | Stop asking. Show `transfer`. |
| `cleared` | Paid | |
| `failed` | It did not go through | Offer to pay again, with a new `idempotency_key` |
| `canceled` | Closed without taking money, for example because the page was open too long | The same |
| `returned` | It was paid, and the bank took it back. The invoice is owed again. | The same |

- The page can be used for 30 minutes. It offers what the business takes at this amount: card, bank debit or both, and with `pay_with` only that one. When it takes only a bank transfer, a payment without `transfer` is refused with 422 `over_limit`.
- Starting another payment with a new `idempotency_key` closes the first page. When the first payment is already on its way, the answer is 409 `payment_in_progress`.
- A repeat with the `idempotency_key` of a closed payment, or of one whose 30 minutes are over, returns that payment, with `redirect_url` and `form` `null`. It never starts a new one. Just after the 30 minutes its `status` can still be `waiting`. Do not wait for that to change: a new `idempotency_key` closes it and starts again.
- After 503 `provider_unavailable`, send the same request again. The same `idempotency_key` never charges twice.
- After 422 `payment_refused`, show `error` and use a new `idempotency_key`.

#### A payment form in your own page

With `"embedded": true` the customer pays without leaving your page. The answer has a `form` for the provider's script, which today is Stripe's:

```json
"form": {"provider": "stripe", "client_secret": "...", "public_key": "pk_test_..."}
```

The business sets this up first: [its public key, https, the page's content policy and Apple Pay](../../django_developer/billing/providers.md#a-payment-form-in-the-projects-page).

```html
<script src="https://js.stripe.com/endive/stripe.js"></script>

<p id="pay-note" role="status"></p>
<div id="pay-form"></div>
<button id="pay-close" hidden>Close</button>
```

`call` is your own function that sends the request with the customer's login and returns the JSON, also of a refusal. `done` shows the result and reads the invoice again.

```javascript
const at = id => document.getElementById(id);
const keys = {};                                    // one request ID for each invoice
const onPage = {};                                  // invoices that use the provider's page
let form = null;

async function pay(invoice) {
  closeForm();
  if (!window.Stripe) onPage[invoice] = true;
  const embedded = !onPage[invoice], repeat = Boolean(keys[invoice]);
  keys[invoice] = keys[invoice] || crypto.randomUUID();
  const got = await call("POST", `/api/billing/my/pay/${invoice}`, {
    idempotency_key: keys[invoice], embedded, return_url: "https://app.example.com/billing"});
  if (got.error_code === "not_supported" && embedded) {
    onPage[invoice] = true;
    return pay(invoice);
  }
  if (got.error_code === "payment_refused") delete keys[invoice];
  if (!got.status) { at("pay-note").textContent = got.error; return; }
  const {payment, redirect_url, form: values} = got.data;
  if (repeat && !values && !redirect_url && ["waiting", "canceled"].includes(payment.status)) {
    delete keys[invoice];                           // its 30 minutes are over: start again
    return pay(invoice);
  }
  sessionStorage.setItem("payment", payment.uuid);  // for when they come back to return_url
  if (values) return showForm(invoice, payment.uuid, values);
  if (redirect_url) { location.assign(redirect_url); return; }
  return follow(invoice, payment.uuid);
}

async function showForm(invoice, payment, values) {
  try {
    form = await Stripe(values.public_key).createEmbeddedCheckoutPage({
      fetchClientSecret: async () => values.client_secret,
      onComplete: () => { closeForm(); follow(invoice, payment); },
    });
    form.mount("#pay-form");
    at("pay-close").hidden = false;
  } catch (err) {                                   // it cannot be shown here
    delete keys[invoice];
    onPage[invoice] = true;
    return pay(invoice);
  }
}

function closeForm() {
  if (form) form.destroy();
  form = null;
  at("pay-close").hidden = true;
  at("pay-note").textContent = "";
}

async function follow(invoice, payment) {
  at("pay-note").textContent = "Checking your payment...";
  for (let turn = 0; turn < 10; turn++) {
    const got = await call("GET", `/api/billing/my/payment/${payment}`);
    if (got.status && got.data.status !== "waiting") {
      delete keys[invoice];                         // the next payment is a new one
      at("pay-note").textContent = "";
      return done(invoice, got.data);
    }
    await new Promise(next => setTimeout(next, 3000));
  }
  at("pay-note").textContent = "There is no result yet. If you have paid, look again in a few minutes. If not, you can pay now.";
}

at("pay-close").addEventListener("click", closeForm);
```

- **`onComplete` does not mean paid.** It only means that the customer is finished with the form, so ask `my/payment` now. Its `status` is the result: `pending` for a bank debit, `cleared` when it is paid.
- **While you ask,** say "Checking your payment" and show no pay button. After 30 seconds say that there is no result yet, and show it again: a customer who left the provider's page without paying waits for nothing. Paying again is safe. It closes the first payment, or is refused when the money is on its way.
- **Closing the form** takes no money and cancels nothing. Show the pay button again. Opening it sends the same `idempotency_key`, which gives the same form for as long as it is open, 30 minutes from the start. If the payment went through while they closed it, `form` is `null` and `follow` shows what happened. When the time is over, `form` is `null` too, and the code above starts again with a new key.
- **A bank transfer is not in the form.** Give it a button of its own when `pay_with` has `bank_transfer`. That one calls `closeForm`, sends `transfer` as [below](#bank-transfers) with a new `idempotency_key`, and gives `payment.uuid` to `follow`. While the invoice has a `transfer`, show that instead of this button. Show the button for the form only when `pay_with` has `card` or `bank_debit`.
- **The customer stays on your page.** For a bank debit Stripe opens its own window there, to connect the bank. Only a bank that needs its own site takes them away, and then they come back to `return_url`. There, ask `my/payment` for the stored `uuid`, as after the provider's page.
- **Use the provider's page instead** when the answer is `not_supported`, when the script did not load, or when the form cannot be shown. The code above does. After `not_supported` the same `idempotency_key` can be used. Once a form was given, use a new one: with the old one the answer is `idempotency_conflict`. The new one closes the form first, so nobody can pay twice. From then on that invoice stays with the provider's page, also when the customer comes Back and pays again.
- Show one form at a time: the script refuses a second one. Disable your pay button from the click until the form is closed or an error shows. Enable it again on `pageshow`, for a customer who comes Back from the provider's page. On a phone, give the form the full width.
- A saved `method` is charged without a form. When its bank wants the customer, `redirect_url` is set, also with `embedded`.
- `client_secret` opens this one payment. Do not put it in an address, a log or storage.
- The `fake` provider for tests gives a `form` too, but has no script to show it.

#### Bank transfers

When `pay_with` has `bank_transfer`, the customer can send the money from their bank. It needs no page and no form, so they stay where they are:

```
POST /api/billing/my/pay/<invoice uuid>
{"idempotency_key": "<uuid>", "transfer": true}
```

```json
{"status": true, "data": {
  "payment": {"uuid": "5b0c...", "status": "awaiting_transfer", "amount": 12000, "currency": "USD",
              "transfer": {"url": "https://...", "waits_until": "2027-01-15", "missing_amount": 12000},
              "paid_with": "bank_transfer", "brand": "", "last4": ""},
  "redirect_url": null, "form": null}}
```

When money that they sent earlier covers it, `status` is `cleared` at once. Otherwise it can take days or weeks. Until then the invoice stays `open`, or `overdue`, with the same `transfer`:

- Show "Waiting for your bank transfer" with `missing_amount` and a link to `transfer.url`, the provider's page with the bank details. Open it in a new tab, because it has no way back. When only a part arrived, they can send the rest in the same way.
- While the invoice has a `transfer`, show that instead of the button for a transfer, also when `pay_with` still has `bank_transfer`. A new one ends it, and can have other bank details and ask for the whole amount again.
- They can still pay in another way. Before they do, say: "A bank transfer is expected for this invoice. If you have sent it, do not pay again." Starting a payment ends the transfer.
- After `waits_until` billing stops waiting, and `transfer` is `null`.
- Money that arrives too late, or twice, is not lost and is not credit. The business sees it and decides.

**To show the bank details on your own page**, instead of the link, ask for them while the invoice has a `transfer`:

```
GET /api/billing/my/transfer/<invoice uuid>
```

```json
{"status": true, "data": {
  "bank_name": "Test Bank", "account_holder": "Test Business", "routing_number": "110000000",
  "account_number": "000123456789", "reference": "4F2A90C1D7E3"}}
```

- Show all five. A bank asks for the `account_holder`, and the `reference` is how the money finds this invoice. One that the provider does not say is empty.
- `data` is `null` when the provider has only its own page, or when the money arrived a moment ago. Read the invoice again, and show the link if it still has a `transfer`.
- 409 `wrong_state`: the invoice waits for no transfer. 503 `provider_unavailable`: show the link, or try again.
- Only somebody who may pay the invoice gets them. Billing asks the provider each time and stores nothing, so they are in no other answer, list or export. Do not store or log them either.
- Staff who can read the invoice use `GET /api/billing/transfer/<invoice id>`, with the same answer. A [pay link](#pay-by-link) gives only the link.

`POST /api/billing/my/use_credit/<invoice uuid>` pays from the account's `credit_amount` instead. It needs `pay_account_billing` and an `idempotency_key`. Without `amount` it uses as much as it can. It returns the full invoice.

### Print an invoice or receipt

`POST /api/billing/my/print/<invoice uuid>` needs `view_account_billing`. It returns `url` and `expires_at`. Open the `url` in a new tab: it is billing's own page with a Print button, for paper or a PDF, and it works for 15 minutes. It shows the invoice, and the receipt once money was paid. Nobody can pay on it. It needs no body, and an unknown field is refused. A void invoice answers 409 `wrong_state`.

### Subscriptions

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /api/billing/my/subscriptions` | `view_account_billing` | Subscriptions, newest first. `account=<uuid>` narrows it to one account, `plan=<slug>` to one plan, `search` to a part of the `reference`, a fact or the plan's name, and `open=1` to those that did not end. With `ids_only=1` it answers with the `uuid` of all that were found, not a page: for "Select all 150". |
| `POST /api/billing/my/cancel/<subscription uuid>` | `change_account_plan` | End one |

| Field | Notes |
|---|---|
| `uuid`, `revision` | |
| `plan` | `slug`, `name`, `description`, `interval` (`month` or `year`) |
| `quantity`, `unit_amount`, `currency` | `unit_amount` is today's full price of one |
| `status` | `pending` (not started yet), `active`, `past_due` (one of its invoices is overdue), `ended` |
| `reference` | The project's name for it, such as an asset tag |
| `starts_on`, `ends_on` | `ends_on` is the first day without service, or `null` |
| `period_start`, `period_end` | The last period billed. `period_end` is the first day after it. |
| `bills_on` | When the next invoice is made, or `null` |
| `pay_invoice` | The `uuid` of the invoice that starts it, while that is not paid. Send the customer to [`my/pay`](#pay-an-invoice-online) with it. |

- There is no sign-up endpoint here. The project has its own, and [starts the plan](../../django_developer/billing/calls.md#a-sign-up) on its server.
- `my/cancel` needs `idempotency_key`, and takes `expected_revision` and a `reason`. It asks a signed-in person for a login within the last 15 minutes (440). It returns the subscription. Service goes on until the paid period ends, so show `ends_on`. An earlier end that staff set stays, and calling it again changes nothing. When staff planned a change for the next period, such as a new price, the end takes its place, and then only staff can take the end back. When nothing has been billed yet it ends at once, and the days it ran are still billed. A sign-up that is not paid ends at once.
- Show a cancel button only when the account's `can.cancel` is `true`. Many businesses keep it off.
- `changes` lists what will still change: `change` (the uuid to undo it with), `by_customer`, `state`, `ends`, `starts_on`, `from` and `to` (`plan`, `name`, `interval`, `quantity`, `unit_amount`; `to` is `null` when it ends), and for an offer `expires_at` and `pay_invoice`.

### Change a plan

Show these only when the account's `can.change` is `true`. A business turns it on, and says which plans customers can choose.

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /api/billing/my/plans?account=<uuid>` | `view_account_billing` | What they can choose: `slug`, `name`, `interval`, `calendar_month`, `unit_amount` |
| `POST /api/billing/my/change_preview` | `change_account_plan` | What it would do and cost. Body: `account` and `changes`. |
| `POST /api/billing/my/change` | `change_account_plan` | Do it. Body: `account`, `changes`, `version`, `idempotency_key`, and optionally `reason`. |
| `GET /api/billing/my/changes` | `view_account_billing` | Changes, newest first. `open=1` leaves out what is over, and `account=<uuid>` narrows it. |
| `POST /api/billing/my/change_undo/<change uuid>` | `change_account_plan` | Take back what has not started. Body: `idempotency_key`, and optionally `reason` and `expected_revision`. |

`changes` has one row for each subscription, up to 1,000. All of them change, or none:

```json
{"account": "<uuid>", "changes": [
  {"subscription": "<uuid>", "plan": "pro"},
  {"subscription": "<uuid>", "quantity": 7},
  {"subscription": "<uuid>", "ends": true}]}
```

**1. Preview.** Show the customer what they agree to:

| Field | What it says |
|---|---|
| `bills` | The bills that come: `date`, `due_on`, `total_amount`, `tax_amount`, and `plus_tax` when the tax is not known yet. **When `card_only` is `true`, the first one is paid today.** The later ones are estimates. |
| `groups` | The same change of many subscriptions as one row: `count`, `from`, `to`, `ends`, `starts_on`, `state` |
| `before`, `after` | What the whole account pays, as `month` and `year`, before discounts and tax |
| `ended_discounts` | Discounts that stop for subscriptions that move between monthly and yearly: `percent_bps` or `fixed_amount`, and `ends_on`. Staff also get the `name`. |
| `replaces` | What waits now and goes away |
| `refused` | Subscriptions that cannot change: `subscription` (its uuid), `reference` and `reason`. When it is not empty, `version` is `null` and nothing can be agreed to. |
| `credit_amount` | What staff give back. `0` for customers. |
| `expires_at` | When the offer is over, when `card_only`. A payment must be started at least 30 minutes before. |
| `over_limit` | A later bill is above the limit of their [autopay](#autopay), so it will wait for their OK |
| `version` | Send it with `my/change` |

**2. Change.** Send the same `changes` and the `version`. When a day or an amount is not the same any more, it answers 409 `record_changed` and nothing happens: preview again. It asks a signed-in person for a login within the last 15 minutes (440).

**3. Pay, when there is a `pay_invoice` in the answer.** Its `state` is then `unpaid`, and nothing has changed yet. Send the customer to [`my/pay`](#pay-an-invoice-online) with it. Everything starts when that is paid, by card and in full, before `expires_at`. In the last 30 minutes its `pay_with` is empty: say that it is too late. After that it is over and costs nothing.

A change has a `uuid`, `revision`, `created`, `by_customer`, `state`, `counts` (how many subscriptions are in each state), `groups` as in the preview, `expires_at` and `pay_invoice`.

| `state` | Show it as |
|---|---|
| `unpaid` | Waits for your payment |
| `waiting` | Starts on `groups[].starts_on` |
| `done` | Done |
| `canceled` | Cancelled |

- An end with `my/cancel` is a change too, so it can be undone in the same way until its day.
- A customer cannot replace or undo what the business arranged. The preview says so in `refused`, and `my/change_undo` answers 400 `not_supported`. They can still end such a subscription with `my/cancel`.

### Autopay

Autopay charges the default saved method for each invoice of a subscription, on its due date. The customer turns it on, and may set a limit.

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /api/billing/my/autopay?account=<uuid>` | `view_account_billing` | How it stands |
| `POST /api/billing/my/autopay` | `pay_account_billing` | Turn it on or off, or change the limit. Returns the same as the `GET`. |
| `POST /api/billing/my/approve_charge/<invoice uuid>` | `pay_account_billing` | Allow one charge that waits. Needs `idempotency_key`. Returns the full invoice. |

```json
{"status": true, "data": {
  "enabled": true, "max_amount": 50000, "starts_on": "2027-01-10",
  "method": {"uuid": "9f3a...", "kind": "card", "brand": "visa", "last4": "4242", "...": "..."},
  "text": "I allow Acme Ltd to charge my default payment method ...", "version": "3f2a9c1b7d04"}}
```

| Field | Notes |
|---|---|
| `max_amount` | A charge above it waits for the customer. `null` is no limit. |
| `starts_on` | Invoices due from this day are charged. `null` when it is off. |
| `method` | The default [saved method](#saved-methods) that would be charged, or `null` when there is none that works. Then nothing is charged. |
| `text`, `version` | The words to agree to, and their version |

To turn it on:

1. Show `text` exactly as it is, with a box to tick.
2. Send `{"account": "<uuid>", "enabled": true, "version": "<version>", "max_amount": 50000, "idempotency_key": "<uuid>"}`. Leave `max_amount` out for no limit.
3. 409 `record_changed` means that the words changed. Read them again and ask again. 409 `wrong_state` means that a method has to be [saved](#saved-methods) first.

Send the same to change the limit. `{"account": ..., "enabled": false, "idempotency_key": ...}` turns it off. Turning it on asks a signed-in person for a login within the last 15 minutes (440). Turning it off never does.

- **`needs_approval`** on an invoice: the charge is over the limit, much larger than usual, or for a yearly renewal that the customer was not told of in time. So it waits. Show the amount and two buttons: approve, or pay now. Nothing is charged until then.
- **`charge_on`** is the day it will be charged, also after a failed try. It is `null` when nothing will be: autopay is off, has given up, waits for approval, has no working method, or was paused by staff without an end day. Then show how to pay.
- When the customer's bank wants them to confirm, or all tries failed, the invoice stays open and `charge_on` is `null`. They pay it with `my/pay`.
- The account's credit is used before the method is charged.

### Saved methods

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /api/billing/my/methods?account=<uuid>` | `view_account_billing` | An account's saved cards and bank accounts, newest first |
| `POST /api/billing/my/save_method` | `pay_account_billing` | Start saving one. Body: `account` (its `uuid`) and `return_url`. Returns `redirect_url`, the provider's page. |
| `POST /api/billing/my/default_method/<uuid>` | `pay_account_billing` | Choose the default. Returns the method. |
| `POST /api/billing/my/remove_method/<uuid>` | `pay_account_billing` | Remove it, also at the provider. Returns the method. |

- `my/methods` needs `account`, and also takes `start` and `size`. Next to `data` it returns `can_save`, whether this account can save a method now.
- When the customer comes back from the provider's page, call it once with `refresh=1`. That asks the provider for changes, at most once every 3 seconds. Without it a new method can be missing until the provider's webhook arrives.
- The first usable method becomes the default. Removing the default leaves none. [Autopay](#autopay) charges the default. `my/pay` charges a saved method only when you send `method`.
- `needs_action` means that the method cannot be charged or made the default until the customer fixes it at the provider.
- The three `POST` endpoints ask a signed-in person for a login within the last 15 minutes (440). API keys are not asked. They accept `idempotency_key` but do not need it. An unknown field is refused.

### Later customer endpoints

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /api/billing/my/covered` | `view_account_billing` in the child group | Plans a parent organization pays for. No task yet. |

Later fields:

- **Covered plan**: `plan` (`name`), `status`, `billed_to` (always "Your parent organization")

## Pay-by-link

A link such as `https://<this server>/api/billing/pay#<token>` shows one invoice to whoever holds it, and lets them pay it without signing in. Billing's own [emails](#emails) have one, and staff make one with the invoice's [`create_link`](#invoices). The page behind it is ready to use: it shows the invoice, takes the customer to the provider or says where to send a bank transfer, and has the receipt to print once it is paid.

The page itself is `GET /api/billing/pay` and the same for everyone. It reads the token from the URL fragment and sends it in the body of these calls. They need no sign-in, and you need them only for a page of your own.

| Endpoint | Body | Returns |
|---|---|---|
| `POST /api/billing/guest/invoice` | `token` | `revision`, `status`, `can_pay`, `pay_with`, `balance_text` (such as `$120.00`), `number`, `list`, `back`, and `html` with `invoice` and `receipt` |
| `POST /api/billing/guest/lines` | `token`, and what to look for | [Each subscription](#many-subscriptions-on-one-bill) on the invoice |
| `POST /api/billing/guest/pay` | `token`, `idempotency_key`, `expected_revision`, and `transfer` to pay by [bank transfer](#bank-transfers) | `redirect_url` and `payment` (`status`, `amount`, `currency`, `method_text`, `transfer`). Always the full balance. |
| `POST /api/billing/guest/payment` | `token` | `status`, `amount`, `currency`, `method_text` and `transfer` of the last payment started from a link to this invoice. A link that only prints answers 404. |

- `html` is ready to show and safe to put in a page. It brings its own styles. `receipt` is empty until money was paid. While a [bank transfer](#bank-transfers) is expected, `invoice` starts with a sentence that says so, whoever chose it. It is not printed. `guest/payment` has the details, only of one that was started from a link. Ask it once when your page opens, so that someone who comes back finds them again.
- `pay_with` is as on the [full invoice](#pay-an-invoice-online). It is empty, and `can_pay` is `false`, when the link cannot pay.
- `list` is `null` when the bill shows all there is. Otherwise it is what a page needs to offer the list: `count` (subscriptions), `lines` (entries in the list), `period` (a text) and `titles` (to choose from). `html` then has a button in an element with the class `full`. It does nothing by itself: open your list when it is pressed.
- `method_text` is what they paid with, such as "Visa ending 4242", or empty. `transfer` also has `missing_text`, such as `$49,975.00`.
- `status` is one of those [above](#what-customers-see). Here `processing` also covers a payment of a part, an autopay charge without a result yet, and a payment that waits for a person.
- `back` is a link to the project's own page, `{"url": "https://shop.example.com/#/orders/7", "label": "Back to your order"}`, or `null`. Only the project's server [can set it](../../django_developer/billing/calls.md#a-way-back-to-your-pages). Show it before and after paying, so that people can leave your page.
- `guest/pay` takes no `return_url`: the customer always comes back to `/api/billing/pay`. `expected_revision` is required. It is the `revision` from `guest/invoice`, so nobody pays an amount they did not see. On 409 `record_changed`, read the invoice again and show it.
- The rules for `idempotency_key`, `payment.status`, `payment_in_progress`, `payment_refused` and `provider_unavailable` are those of [`my/pay`](#pay-an-invoice-online).
- A link that is unknown, expired or revoked, or whose invoice is void, always answers 404 `not_found`. So does one that was emailed to an address the account no longer has.
- More than 120 requests a minute from one address, or 10 payments an hour from one link, get 429.

## Record endpoints

These are standard django-mojo endpoints: `GET /api/billing/<record>` lists, `GET /api/billing/<record>/<id>` reads, `POST` to the list creates, and `POST /api/billing/<record>/<id>` edits or runs one action. Paging, sorting, filters and graphs work as in [Core](../core/README.md).

A permission held globally covers every account. One held on a group, by a member or an API key, covers that group's accounts and those below it. A member whose permission is on a group sends `group` when creating. An API key lists its own group unless it sends the `group` of one below it.

| Record | Read | Create and edit | Actions |
|---|---|---|---|
| `account` | `view_billing`, `manage_billing`, `record_payments` | `manage_billing` | `stop_autopay`, `confirm_tax_number`, `hold`, `release_hold`: `manage_billing` |
| `plan` | `view_billing`, `manage_billing`, global | `manage_billing`, global | `add_price`: `manage_billing`, global |
| `subscription` | `view_billing`, `manage_billing` | `manage_billing` | `cancel`, `undo_cancel`: `manage_billing` |
| `invoice` | `view_billing`, `manage_billing`, `record_payments` | `manage_billing`, edits on drafts only | `issue`, `void`, `undo_import`, `credit`, `write_off`, `use_credit`, `add_line`, `remove_line`, `add_discount`, `remove_discount`, `set_shipping`, `rebill`, `replace`, `create_link`, `revoke_links`, `send`, `use_transfer`, `calculate_tax`: `manage_billing`. `credit_refund`: `manage_billing` and `refund_payments`, both. `issue` with `waive`: `manage_billing` and `record_payments`, both. |
| `payment` | `view_billing`, `manage_billing`, `record_payments`, `refund_payments` | Create only, `record_payments` | `return_payment`: `record_payments`. `refund`: `refund_payments`. |
| `refund` | `view_billing`, `manage_billing`, `record_payments`, `refund_payments` | None | None |
| `credit_refund` | `view_billing`, `manage_billing`, `refund_payments` | None. The invoice's `credit_refund` makes one. | `go_ahead`: `manage_billing` and `refund_payments`, both. `retry`: `refund_payments`. `cancel`: `manage_billing`. |
| `dispute` | `view_billing`, `manage_billing`, `record_payments`, `refund_payments` | None | `set_payment`: `record_payments` |
| `payout`, `payout_item` | `view_billing`, `manage_billing`, global | None | None |
| `discount` | `view_billing`, `manage_billing` | Create only, `manage_billing` | `end`: `manage_billing` |
| `pending_item` | `view_billing`, `manage_billing` | Create only, `manage_billing` | `remove`: `manage_billing` |
| `credit_note` | `view_billing`, `manage_billing` | None. The invoice's `credit` makes one. | None |
| `tax_exemption` | `view_billing`, `manage_billing` | `manage_billing` | None |
| `tax_record` | `view_billing`, `manage_billing` | None. Billing makes them. | `retry`: `manage_billing` |
| `approval` | `view_billing`, `manage_billing`, `record_payments`, `refund_payments`, `approve_money` | None | `approve`, `reject`: `approve_money` |
| `event` | `view_billing`, `manage_billing` | None | None |
| `notice` | `view_billing`, `manage_billing` | None. Billing makes one for each email. | None |
| `issuer` | `view_billing`, `manage_billing` or `configure_billing`, global | `configure_billing`, global | None |
| `shipping_option` | `view_billing`, `manage_billing`, global | `manage_billing`, global | None |
| `attempt` | `view_billing`, `manage_billing`, `record_payments` | None. A customer starts one with [`my/pay`](#pay-an-invoice-online). | None |
| `provider` | `view_billing`, `manage_billing` or `configure_billing`, global | `configure_billing`, global | `set_keys`: `configure_billing`, global |
| `provider_event` | `view_billing`, `manage_billing` or `configure_billing`, global | None | None |
| `accounting` | `view_billing`, `manage_billing` or `configure_billing`, global | `configure_billing`, global | `connect`: `configure_billing`, global |
| `accounting_link` | `view_billing`, `manage_billing`, global | None | `retry`, `retry_all`, `set_customer`, `booked`: `manage_billing`, global |

`billing` alone opens none of these. Nothing can be deleted.

### Finding and adding up

- **Search.** `search=` finds what belongs to a customer by the account's name, on `subscription`, `invoice`, `payment`, `refund`, `credit_refund`, `dispute`, `discount`, `pending_item`, `credit_note`, `approval`, `attempt` and `notice`. It also looks at the record's own number, reference, name, description or recipient.
- **The customer.** Rows of all of these carry `account`, with its `id`, `uuid`, `name` and `mode`.
- **The invoice.** Rows of `approval`, `attempt`, `notice` and `credit_refund` also carry `invoice_number`, or `null` when there is no invoice or it has no number yet.
- **Test money.** An invoice and a credit note have a `mode`. For payments use `payment?account__mode=live`, and the same on `refund`, `credit_refund` and `dispute`.

#### Totals

There is no endpoint for totals. Every list [adds up](../core/aggregation.md), over what the caller may see:

```
GET /api/billing/invoice?_mode=summary&_field=balance_amount&_agg=sum&_agg_field=balance_amount&state=issued&mode=live&currency=USD
GET /api/billing/payment?_mode=top&_field=currency&_agg=sum&_agg_field=amount&account__mode=live&state=cleared
```

The first is what customers owe in dollars. The second is what was paid, for each currency. Never add amounts in different currencies. Add `method_kind__not=goodwill` to leave out credit that nobody paid.

### Plans and subscriptions

**`plan`** is what a customer can subscribe to.

| Field | Create | Edit | Notes |
|---|---|---|---|
| `slug`, `name` | Required | Yes | `slug` is unique for the issuer |
| `interval` | Required | No | `month` or `year`. Billed ahead. |
| `calendar_month` | Optional, `false` | No | Bill on the 1st, with a part month when it starts on another day. For a monthly plan only. Without it, it is billed on the day it started. |
| `issuer` | Optional | No | Its `slug`. Needed when more than one is active. |
| `description`, `tax_category` | Optional | Yes | Customers see the `description`. The [`tax_category`](#tax) says what is sold, for the tax. |
| `accounting_code` | Optional | Yes | Free text. Where the business books it. New invoice lines get it. |
| `is_active` | Optional, `true` | Yes | Off takes no new subscriptions. Those it has go on. |
| `customer_can_choose` | Optional, `false` | Yes | Customers may [move to it](#change-a-plan) themselves |
| `current_prices` | | | Read only: today's `unit_amount` for each `currency` |
| `prices` | | | Read only, on one plan: every price with its `starts_on`, the latest first |

A create refuses an unknown field, and an edit needs `expected_revision`. A new plan has no price. Add one, now or for a later day:

```
POST /api/billing/plan/3
{"add_price": {"idempotency_key": "<uuid>", "expected_revision": 1,
               "currency": "USD", "unit_amount": 9900, "starts_on": "2027-01-01"}}
```

It counts for every period that starts on that day or later. Prices are never edited. A second one for the same day replaces the first. A repeat of the call answers `record_changed`.

**`subscription`** is a plan an account has. Its invoices make themselves, once an hour. A create refuses an unknown field.

| Field | Create | Edit | Notes |
|---|---|---|---|
| `account`, `idempotency_key` | Required | No | |
| `plan` | Required | No | Its `slug`. In a reply it is the plan: `id`, `slug`, `name`, `interval`, `calendar_month` and more. |
| `quantity` | Optional, 1 | No | |
| `starts_on` | Optional, today | No | It can be in the past or the future |
| `custom_unit_amount` | Optional | No | An agreed price for one, in place of the plan's. To change it later, use `subscription_change`. An edit that sends another value answers 400. |
| `pay_first` | Optional, `false` | No | It starts when its first invoice is paid. That invoice is issued at once and due today, and closed when it is not paid within 3 days. |
| `reference`, `detail` | Optional | Yes | Shown on the invoice line. `detail` is an object of at most 4 KB. Customers see both. |
| `state`, `status` | | | `pending`, `active`, `ended`. `status` can also be `past_due`: an invoice of it is overdue. Filter on `state`. |
| `unit_amount`, `currency` | | | Today's full price of one |
| `period_start`, `period_end` | | | The last period billed |
| `bills_on` | | | When the next period is billed, or `null` |
| `renewal_notice_id` | | | The [event](#events) of the last notice before a yearly renewal, or `null` |
| `ends_on` | | | The first day without service, or `null` |
| `pay_invoice` | | | On one subscription: the `uuid` of the invoice that starts it, or `null` |

Edits count for what is billed afterwards. A draft that exists keeps its lines.

| Action | Value | Result |
|---|---|---|
| `cancel` | Optional `reason` and `ends_on` | It ends on that day. Without one, when the paid period ends, or at once when that is over or nothing was billed. An earlier end that is already set stays. A day that has come ends it at once. The day can be moved until then. A sign-up that is not paid ends at once, and its invoice is voided. When a part of that invoice was paid or credited, `credit` the rest first. |
| `undo_cancel` | Optional `reason` | It goes on. Only until it has ended. |

Ending one gives no money back. Credit the days that were billed with a [credit note](#credit-notes), if that is what was agreed.

**`subscription_change`** changes or ends subscriptions of one account, one or up to 1,000, all or nothing. Reading needs `view_billing`, the rest `manage_billing`.

```
POST /api/billing/subscription_change
{"account": 34, "idempotency_key": "<uuid>", "when": "next_period", "reason": "New contract",
 "changes": [{"subscription": 41, "plan": "pro", "custom_unit_amount": 2500}, {"subscription": 42, "ends": true}]}
```

| Field | Create | Notes |
|---|---|---|
| `account`, `changes`, `idempotency_key` | Required | A row of `changes` has the `subscription` (its id), and what will be different: `plan` (a slug), `quantity`, `custom_unit_amount` (`null` is the plan's own price), or only `ends` |
| `when` | Optional | Without it, a dearer plan starts now and the rest with the next period. `next_period` lets all of it wait. `now` also lowers a plan now, and gives back what is left with a credit note. It ends a subscription today, without giving anything back. Back on the plan that this period was billed for, or on a later one that is [still paid](../../django_developer/billing/pricing.md#plan-changes), each seat costs what it did there, until the next period. A lower plan now needs a `reason`, and can wait for a [second approval](#second-approval). |
| `version` | Optional | From the preview. When something is different by now, it answers 409 `record_changed`. A request that waits for approval fails when something new was planned for its subscriptions since. A change or an offer that is gone by then is in nobody's way. |
| `state` | | `unpaid`, `waiting`, `done`, `canceled` |
| `counts`, `groups` | | How many are in each state, and the same change of many as one row |
| `credit_amount`, `invoice_id`, `by_customer`, `expires_at` | | What was given back, the bill of an offer to a customer, and until when that can be paid |

- `POST subscription_change/preview` takes `account`, `changes` and `when`, and answers as [`my/change_preview`](#change-a-plan) does. In `refused`, `subscription` is the id.
- The action `undo`, with an optional `reason`, takes back what has not started. To take back a wrong upgrade that has started, send the old plan and `quantity` with `when` as `now`.
- [What each change costs](../../django_developer/billing/pricing.md#plan-changes) is in the developer pages.

### Options

`GET options?account=<id>` lists what an account can use today, for staff who cannot list plans and shipping options themselves. It needs `manage_billing` on the account.

- `plans`: `slug`, `name`, `interval`, `calendar_month`, `unit_amount`, in the account's currency
- `shipping_options`: `slug`, `name`, `rule`, `amount`, `unit_amount`. Only those that serve the account's own address. `preview` gives the price.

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
| `tax_number` | Optional | Yes | The customer's own, with its country letters first. Printed on every bill from then on. |
| `tax_number_confirmed` | | | Read only. Only a confirmed number can change the [tax](#tax). Changing the number sets it to `false`. |
| `credit_amount` | | | Read only. Money and goodwill not used yet. |
| `unplaced_amount` | | | Read only. Money the customer sent by bank transfer that no payment took. It is at the provider, and not credit. `GET account?unplaced=1` lists the accounts that have some. Use it with the invoice's `use_transfer`, or send it back at the provider. |
| `default_payment_method` | | | Read only, on one account, or `null`: `id`, `uuid`, `kind`, `brand`, `last4`, `exp_month`, `exp_year`, `status`. Staff cannot choose it. |
| `autopay` | | | Read only, on one account: `max_amount` and `starts_on`, or `null` when the customer has it off |
| `hold_reason`, `hold_until` | | | Read only. Why the account is on hold, or empty, and the last day of it, or `null` for no end. Staff only. |

`{"stop_autopay": {"idempotency_key": "...", "expected_revision": 3, "reason": "Asked by phone"}}` ends autopay for a customer who asks. Staff cannot turn it on, or approve a charge that waits.

`{"confirm_tax_number": {"idempotency_key": "...", "expected_revision": 3, "reason": "Looked up today"}}` says that the number is right. Ask staff to look it up first, because billing does not. It can take the tax off every later bill.

`{"hold": {"idempotency_key": "...", "expected_revision": 3, "reason": "Pays on the 15th", "until": "2027-03-15"}}` stops reminders and automatic charges, through that day. Without `until` it has no end. Invoices are still made and emailed. `{"release_hold": {"idempotency_key": "...", "expected_revision": 4}}` ends it, with an optional `reason`. It answers 409 `wrong_state` when the account is not on hold.

`GET account?follow_up=1` lists the accounts with an overdue invoice that had its last [reminder](../../django_developer/billing/calls.md#reminders). Somebody should call them.

**`issuer`**. Here an unknown field is ignored, not refused. All fields can be edited.

| Field | Default | Notes |
|---|---|---|
| `slug`, `legal_name` | Required | |
| `address`, `email`, `payment_instructions` | Empty | |
| `timezone`, `currency` | `UTC`, `USD` | |
| `invoice_prefix`, `credit_prefix` | `INV-`, `CN-` | Send an empty text for no prefix |
| `terms_days` | 30 | |
| `second_approval_amount` | Empty | From this amount a second person must approve. Empty is never. Raising or removing it [waits](#second-approval), and must be the only change in the edit. |
| `logo_url`, `brand_color`, `footer` | Empty | For the page behind a pay link and the printed bill. An `https` address, six digits such as `#0f766e`, and up to 1,000 characters. An issued invoice keeps what it had. |
| `return_origins` | `[]` | Where a customer may be sent back to after paying: up to 20 addresses such as `https://app.example.com`. Scheme, host and port must match, and a path also allows the pages below it. While it is empty nobody can pay online, except from a [pay link](#pay-by-link). |
| `auto_issue_days` | Empty | Invoices from subscriptions are issued this many days after they were made. `0` is at once. Empty means staff issue them. |
| `customer_can_cancel` | `false` | Customers may end their own subscriptions |
| `customer_can_change` | `false` | Customers may [change them](#change-a-plan), to a plan with `customer_can_choose` |
| `upgrade_when` | `paid` | A dearer plan that a customer chose starts when its difference is paid. `now` starts it at once, and bills the difference like one by staff. |
| `change_timing` | `standard` | `next_period` lets every change wait for the next period, unless staff send `when` as `now` |
| `card_max_amount`, `bank_debit_max_amount` | Empty | The most one online card payment or bank debit may be, in the bill's currency. Empty is no limit, `0` is never. |
| `bank_transfer_min_amount` | Empty | From this amount the customer may also pay by bank transfer. Empty is never, `0` is always. |
| `bank_hold_days` | 5 | How many days goods wait after an online bank payment |
| `transfer_wait_days` | 14 | How many days after its due date a bill waits for a bank transfer |
| `tax_provider` | Empty | Who works out the [tax](#tax): empty is nobody, so no tax is added. `fixed` uses `tax_rates`, `stripe` is Stripe Tax. |
| `tax_rates` | `[]` | For `fixed`. See [Tax](#tax). |
| `default_tax_category` | Empty | For a line without a `tax_category` |
| `tax_ids` | `[]` | The business's own tax numbers, printed on the bill: up to 5 of `{"name": "...", "value": "..."}` |
| `ships_from` | `{}` | The address goods are sent from. Only `stripe` uses it. |
| `reverse_charge_note` | A sentence | Printed when the customer accounts for the tax |
| `tax_exchange_rates` | `[]` | Up to 50 of `{"country": "XX", "from": "USD", "to": "EUR", "rate": "0.8"}`. The tax of that country is also printed in the currency `to`. |
| `reminder_days` | `[-3, 0, 7, 14, 30]` | When customers are reminded of an unpaid bill, counted from its due date. Below zero is before it. Up to 12 whole numbers from -90 to 365, replaced as a whole. `[]` is never. New days also count for unpaid bills. |
| `renewal_notice_days` | 30 | How long before a yearly renewal the customer is told. `null` is never. Autopay asks for approval of a renewal that they were not told of in time. |
| `customer_url` | Empty | The page where a customer sees their subscriptions, for a button in emails. It must be under one of the `return_origins`. |
| `is_active` | `true` | Off also stops the invoices of its subscriptions |

Edits need `expected_revision`. An address takes `line1`, `line2`, `city`, `region`, `postal_code` and `country`, and is replaced as a whole. For the tax, `country` must be its two-letter code and `region` the short code of the state or region, such as `XX` and `YY`. The lists are replaced as a whole too. `null` clears an optional field. On an issuer, a `null` `timezone`, `currency`, prefix or `terms_days` goes back to its default.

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
| `supplied_on` | Optional | The tax date that is printed. The day of issue unless you send another. It does not change the rate. |

Read only:

| Field | Notes |
|---|---|
| `state` | `draft`, `issued`, `void` |
| `status` | `draft`, `open`, `part_paid`, `processing`, `overdue`, `paid`, `credited`, `written_off`, `void` |
| `number`, `issued_on`, `bill_to`, `issued_by_profile` | Set at issue, or by an [import](#an-invoice-that-was-sent-elsewhere) |
| `subtotal_amount` | The full price of every line but shipping |
| `discount_amount` | What discounts take off those lines |
| `shipping_amount` | Shipping, after its own discount |
| `tax_amount` | All tax. On a draft it can still change until it is issued. |
| `tax_status`, `tax_warning` | [Below](#tax). In lists too. |
| `tax_problem`, `tax_provider`, `tax_facts`, `taxes` | [Below](#tax). On one invoice, not in a list. |
| `total_amount` | `subtotal_amount - discount_amount + shipping_amount + tax_amount` |
| `credited_amount`, `written_off_amount` | No longer expected |
| `paid_amount` | Paid, from payments, credit and goodwill |
| `balance_amount` | What is still owed |
| `pending_amount` | On its way through the provider. Still owed until it arrives. |
| `is_disputed` | The customer's bank has an open [dispute](#online-payments) about a payment that is or was on it. It can be filtered on. Goods may have to wait then, also when the invoice is `paid`. The server's [`funds_cleared`](../../django_developer/billing/calls.md#has-it-been-paid) decides. |
| `discounts` | In a reply each also has its `key` on this invoice, and `discount`, the id of the account's discount or `null` |
| `shipping` | The option as it was when chosen: `option`, `name`, `rule`, prices and days. `{}` without shipping. |
| `recurring_on` | The billing date, when subscriptions made the invoice. `null` on any other. |
| `autopay_state` | Empty, `held` (waits for the customer's approval), `approved`, or `failed` (autopay gave up) |
| `remind_on` | The day of the next reminder, or `null` |
| `replaces`, `replaced_by`, `change` | For [an updated invoice](#an-updated-invoice). On one invoice. A list has `replaces_id`. |
| `lines`, `allocations`, `credit_notes` | On one invoice, not in a list. `lines` are the stored ones, one for each subscription. |
| `rows` | On one invoice: its lines [as customers see them](#what-customers-see), many of the same as one |

`status` and `paid_amount` are worked out for each reply, so lists cannot filter on them. Use `state=issued&balance_amount__gt=0` for what is owed, and add `due_on__lt=<today>` for what is overdue.

An allocation is money on an invoice, listed on the invoice and on the payment: `invoice_id`, `payment_id`, `amount` and `kind` (`payment`, or `credit` for money left over earlier or taken over from a replaced invoice). A negative `amount` is money taken back.

**Lines**

| Field | You send | Notes |
|---|---|---|
| `description` | Optional | |
| `quantity`, `unit_amount` | Required | `quantity` is above zero with up to four decimals. `unit_amount` cannot be negative: use a discount. |
| `kind` | Optional | `item` (the default), `subscription` or `charge`. `shipping` comes from the shipping option. An `item` is taxed where it is shipped to, the other two where the customer is. |
| `tax_category` | Optional | What is sold, in the words of the [tax service](#tax). Empty takes the issuer's `default_tax_category`. A subscription's line has the one of its plan. |
| `accounting_code` | Optional | Free text. Where the business books this line. Subscription, shipping and waiting-charge lines bring their own. Customers never see it. |
| `detail` | Optional | An object of at most 4 KB. Customers see it. |
| `list_amount`, `discount_amount`, `waived_amount`, `net_amount` | No | `net_amount` is the first less the other two. `waived_amount` is shipping that became free. |
| `discounts` | No | Which discount took what: `key`, `name`, `amount` |
| `tax_amount`, `taxable_amount`, `tax_name`, `tax_percent`, `zero_tax_reason`, `tax_part` | No | The line's [tax](#tax), on top of `net_amount` |
| `subscription_id`, `period_start`, `period_end` | No | Which subscription a line is for, the first day it covers, and the first day after it |
| `id`, `position` | No | The shipping line is always last, and gets a new `id` whenever the draft changes |

**Actions.** Each value but the last also needs `idempotency_key` and `expected_revision`. The reply is the invoice, or `data.approval` where it says so.

| Action | Value | Result |
|---|---|---|
| `add_line` | The line fields, and `reason`. Here `kind` is `charge` unless you send another. | A draft with one more line |
| `remove_line` | `line`, its `id` | A waiting charge goes back to waiting |
| `add_discount` | `name`, `percent_bps` or `fixed_amount`, `reason`, optional `covers` | A discount for this draft only |
| `remove_discount` | `discount`, its `key` | Also takes off one that came from the account, on this draft only |
| `set_shipping` | `option`, or `null` for no shipping. Optional `ship_to`, and `weight` or `amount` as above. | With an `option` and no `ship_to`, the draft keeps its address. Without an `option`, the address is cleared unless you send one. |
| `issue` | Optional `due_on`, not before today in the issuer's time zone | Dated, numbered and final. The amounts stay as on the draft. When its [tax](#tax) was not worked out for today, that is done first. If it changes the total, the answer is `record_changed`: show the new total and ask again. Blank `payment_instructions` are filled from the issuer's. A draft without lines is refused. For [an updated invoice](#an-updated-invoice) also `reason`, and optional `waive`. Can wait for approval. |
| `credit` | `reason`, optional `customer_note` and `lines` | A [credit note](#credit-notes). Can wait for approval. |
| `credit_refund` | `reason`, optional `customer_note`, `lines` and `wait` | A credit note, and [the money sent back](#credit-and-refund-in-one-step). **The reply is the new `credit_refund`**, not this invoice. Can wait for approval. |
| `void` | `reason` | Cancelled. Refused while a payment is on it, also one that an [updated invoice](#an-updated-invoice) took over, or when it has a credit note. Credit used on it goes back, and waiting charges and discounts wait again. Refused for an [imported](#an-invoice-that-was-sent-elsewhere) one. |
| `undo_import` | `reason` | Takes back an [import](#an-invoice-that-was-sent-elsewhere) that was a mistake |
| `write_off` | `reason` | The rest of the balance is no longer expected |
| `use_credit` | Optional `amount` | Paid from the account's credit, as much as possible without `amount` |
| `rebill` | Nothing more | For a voided invoice with a `recurring_on`: a **new draft** for the same periods, at the prices that hold for them. **The reply is the new draft**, not this invoice. Staff issue it. Refused with `wrong_state` when a period was billed again already. |
| `replace` | Optional `ship_to` and `shipping`, as above | A **new draft** that takes the place of this issued invoice when it is issued. **The reply is the new draft**, not this invoice. See [An updated invoice](#an-updated-invoice). |
| `create_link` | Nothing more | A [pay link](#pay-by-link) to an issued invoice. **The reply is `url` and `expires_at`**, not the invoice. Show the `url` at once: it cannot be read again, and a repeat makes a new link. It lasts 30 days, from the due date when that is later than today. `not_supported` until the server has its `BASE_URL`. |
| `revoke_links` | Nothing more | Stops every link to this invoice |
| `send` | Nothing more | [Emails](#emails) an issued invoice again, to every address of the account. The invoice does not change. It goes out a moment later, as a new `notice`. `not_supported` while email is off, `invalid_field` when the account has no address. |
| `use_transfer` | Nothing more | Pays an issued invoice with a [bank transfer](#bank-transfers) that arrived and that no payment took, also one that was short. The rest stays owed. `wrong_state` when no money arrived, and then a transfer that is expected goes on waiting. Also `wrong_state` while a returned transfer of this account has [no payment](#online-payments). |
| `calculate_tax` | `true` | "Try again" for the [tax](#tax) of a draft. It does nothing when that was worked out today for what is on it now, unless there is a `tax_warning`. `tax_unavailable` or `tax_problem` when there is still no answer. |

The first five work on a draft only and price it again, with its tax.

**An open online payment.** `credit`, `credit_refund` and its `go_ahead`, `void`, `undo_import`, `use_credit`, issuing an [updated invoice](#an-updated-invoice), recording a payment for the invoice, and approving one of these first close a payment page that is still open, and stop waiting for a bank transfer. The customer can no longer pay on it. If the money is already on its way, or nobody can tell yet, the answer is 409 `payment_in_progress` and nothing changes. If the customer paid in the meantime, that payment is recorded and the call is refused: reload the invoice. These calls can also answer 503 `provider_unavailable`.

### An invoice that was sent elsewhere

`POST invoice/import` brings in an invoice that another system sent already. It keeps its number and its days, is issued at once, and nobody is emailed. It needs `manage_billing` on the account. An unknown field is refused.

```
POST /api/billing/invoice/import
{"account": 34, "idempotency_key": "<uuid>", "number": "1042",
 "issued_on": "2026-11-02", "due_on": "2026-12-02", "total_amount": 27050,
 "lines": [{"description": "Reader", "quantity": 2, "unit_amount": 12500},
           {"description": "Cable", "quantity": 2, "unit_amount": 0}],
 "shipping": {"name": "Ground", "amount": 2050},
 "ship_to": {"line1": "1 Dock Road", "city": "Northport", "region": "NO", "country": "XA"},
 "reference": "ORDER-7"}
```

| Field | Create | Notes |
|---|---|---|
| `account`, `idempotency_key` | Required | |
| `number` | Required | As the customer has it. 409 `already_exists` when the issuer has that number already. |
| `issued_on`, `due_on` | Required | Both can be over. An overdue one shows `overdue` at once. |
| `lines` | Required | The fields of an [invoice line](#invoices). A price of 0 is fine. |
| `total_amount` | Required | What the customer was billed. When the lines and the shipping come to something else, the answer is 400 `invalid_field` and nothing is saved. |
| `shipping` | Optional | `name` and `amount` as billed, and optionally `accounting_code`. Not a shipping option. Send an `accounting_code`, here and on the lines, when you have one: a later credit note uses it. |
| `ship_to`, `reference`, `po_number`, `customer_note`, `internal_notes` | Optional | |

- The reply is the invoice, as `POST invoice` gives it.
- The account's discounts and waiting charges stay out, and no tax is added. An invoice with tax or a discount cannot be imported yet.
- It is never reminded of and autopay leaves it alone. Everything else works as on any issued invoice. The action `send` emails it.
- `imported_number` on one invoice is the number it came in with, and `null` on any other. Use it to tell which actions fit.
- **To cancel what the customer owes, use `credit`.** `void` is refused with `wrong_state`.
- **To take a wrong import back, use the action `undo_import`** with a `reason`. The invoice becomes `void` and its `number` `null`, and the right one can be imported. The customer no longer sees it, and `my/invoice` answers 404. Refused with `wrong_state` when it has a credit note.
- What was paid on it becomes the account's credit, so `use_credit` pays the right invoice of the same customer. When the money is another customer's, use the payment's `return_payment`, and record it again on their invoice.
- The events are `invoice.imported` and `invoice.import_undone`.

### Preview

`POST preview` takes `account`, `lines`, `discounts`, `shipping`, `ship_to` and `include_pending`, as `POST invoice` does, and saves nothing. It needs `manage_billing` on the account, and no request ID.

`data` is a plain object: `currency`, `subtotal_amount`, `discount_amount`, `shipping_amount`, `tax_amount`, `taxes`, `tax_status`, `tax_problem`, `tax_warning`, `total_amount`, `discounts`, `shipping`, `ship_to` and `lines`. The lines have no `id`. When the [tax](#tax) cannot be worked out now, it still answers 200: `tax_amount` is `null`, `tax_problem` says why, and `total_amount` is before tax. So show "plus tax", not a final price. Creating the invoice with the same body charges the same, unless something changed in between.

### Tax

Tax comes on top of the prices. The business chooses who works it out, with `tax_provider` on the [`issuer`](#accounts-and-issuers). Until then every tax field is 0 or empty. The [rules](../../django_developer/billing/calls.md#tax) are in the developer pages.

Creating or changing a draft works out its tax at once, so the reply has the final total. When that is not possible the draft is saved all the same, and says so:

| `tax_status` | Show it as |
|---|---|
| Empty | No tax is added |
| `needed` | Not worked out yet |
| `ready` | Nothing. All is well. |
| `waiting` | "Tax pending". The tax service gives no answer. Billing tries again every 5 minutes. |
| `held` | "Needs correction", with the `tax_problem` |

A draft that is `waiting` or `held` has a `tax_amount` of 0, or of the last answer, so do not show its total as final. It cannot be issued. List them with `state=draft&tax_status=held`.

| `tax_problem` | What to do |
|---|---|
| `no_answer` | Wait |
| `not_set_up` | The tax service has no key, refuses it, or knows no head office. Someone with `configure_billing` must look. |
| `address_incomplete`, `address_unknown` | Correct the address, and use codes for `country` and `region` |
| `place_mismatch` | The state and the postal code do not belong together. Correct the address. |
| `category_missing`, `category_unknown` | Correct the `tax_category` of the line, its plan or the issuer |
| `tax_number_invalid` | Correct the account's `tax_number` |
| `refused` | The tax service does not accept something else. Use `calculate_tax` to try again. |

After correcting an account, a plan or the issuer, send `{"calculate_tax": true}` to the draft.

- **`taxes`** has one row for each rate: `name`, `percent` (text), `taxable_amount` and `amount`. They add up to `tax_amount`.
- **`tax_warning`** is `true` when a line has no tax because the business is not registered there, or because the tax service does not know that place. The invoice is issued all the same. Show staff a warning, and list them with `tax_warning=true`. After the business registered there, send `calculate_tax` to a draft.
- **`tax_facts`** has `parts` (which places were asked about), `notes` and `converted`, the tax in a second currency: `country`, `currency`, `rate`, `amount`.
- **`zero_tax_reason`** says why a line has no tax: `not_registered`, `not_supported`, `no_tax_here`, `nontaxable` (its category says so), `product_exempt`, `customer_exempt`, `reverse_charge` (the customer accounts for the tax), `zero_rated`, `too_small`, `no_amount` (the line costs nothing). Customers do not get the first two.

**`tax_rates`** on an issuer is a list of at most 300 rows, all values as text but `reverse_charge`:

```json
{"tax_rates": [
  {"region": "XX-YY", "name": "Sales tax", "percent": "8.25"},
  {"region": "XX-YY", "name": "Sales tax", "category": "software", "percent": "0", "zero_reason": "product_exempt"},
  {"region": "ZZ", "name": "VAT", "percent": "20", "reverse_charge": true}]}
```

- `region` is a country, or a part of one. The most exact row counts: a part before its country, and a `category` before none. Where no row fits, no tax is added.
- `percent` is from 0 to 100, with at most four decimals. For 0, `zero_reason` is `no_tax_here`, `product_exempt` or `zero_rated`.
- With `reverse_charge`, a customer with a confirmed tax number pays no tax there.

**`tax_exemption`** is a customer who pays no tax in one place. A create refuses an unknown field.

| Field | Create | Edit | Notes |
|---|---|---|---|
| `account` | Required | No | In a reply it is `account_id`, and `account` with its name |
| `region` | Required | No | A country or a part of one, such as `XX-YY` |
| `reason` | Required | Yes | Staff only |
| `starts_on` | Required | Yes | The first day it counts |
| `expires_on` | Optional | Yes | The last day it counts, or `null` |
| `certificate_number` | Optional | Yes | On one exemption, not in a list |
| `certificate_file` | Optional | Yes | The `id` of an uploaded [file](../fileman/files.md). In a reply it is `certificate_file_id`, on one exemption only. Open it at the file endpoint, with that endpoint's own permission. |
| `is_active` | Optional, `true` | Yes | Off ends it now |

An edit needs `expected_revision`. It counts for invoices issued from then on, by the day of issue. Find those about to end with `is_active=true&expires_on__lte=<day>`.

**`tax_record`** is a sale, or a reversal of one, that billing reports to the tax service: `invoice_id`, `credit_note_id` (empty for a sale and a void), `provider_id`, `part`, `kind` (`sale`, `reversal`), `reference`, `remote_ref`, `posted_at` (when it counts), `status`, `error` and `tried_at`. With rates of the business's own there are none.

| `status` | Meaning |
|---|---|
| `waiting` | Not sent yet, or no answer. Billing tries again by itself. |
| `recorded` | The tax service has it |
| `failed` | It was refused. `error` says why. |

`{"retry": true}` on a `failed` one sends it again, once the cause is corrected. It takes no request ID. A repeat gets 409 `wrong_state`.

### Discounts and waiting charges

**`discount`** is a discount an account keeps. New drafts take a copy, so ending it changes no draft and no invoice.

| Field | Create | Notes |
|---|---|---|
| `account`, `idempotency_key`, `name`, `reason` | Required | |
| `percent_bps` or `fixed_amount` | One of them | `percent_bps` is hundredths of a percent, from 1 to 10000: `1000` is 10% |
| `covers` | Optional | A list of line kinds: `item`, `subscription`, `charge`, or `shipping` alone. Empty means `item` and `subscription`. |
| `starts_on`, `ends_on` | Optional | The first and last day it applies |
| `subscription` | Optional | The `id` of one of the account's subscriptions, for a discount on that one only. It takes `percent_bps`, and no `covers`. The dates then go by the first day of each period billed. In a reply it is `subscription_id`. |
| `next_invoice_only` | Optional, `false` | It waits for one invoice made with `include_pending`. If that invoice is issued and the discount took nothing off, it waits for the next one. |
| `used_on_id`, `is_active` | No | The invoice that used it, and whether it was ended |

`{"end": {"idempotency_key": "...", "expected_revision": 1, "reason": "Deal is over"}}` ends it at once. With `ends_on` it stops after that day, and `is_active` stays `true`. `ends_on` can only come sooner than the day the discount has.

**`pending_item`** is a charge that waits for the next invoice made with `include_pending`. It becomes a line of kind `charge`.

| Field | Create | Notes |
|---|---|---|
| `account`, `idempotency_key`, `description`, `unit_amount`, `reason` | Required | |
| `quantity` | Optional, 1 | |
| `tax_category`, `accounting_code`, `detail` | Optional | As on a line |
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
| `description`, `min_days`, `max_days` | Empty | |
| `tax_category` | Empty | Only when shipping has one of its own at the [tax service](#tax) |
| `accounting_code` | Empty | Free text. Where the business books the shipping line. |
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
- `amount` is before tax. The tax of it is given back on top, at the rate of the invoice.
- What the invoice still owes goes down first. If it was already paid, the money becomes the account's credit, goodwill first.
- The reply is the invoice, with the new one in `credit_notes`. When everything is credited its `status` is `credited`, not `paid`.

| Field of `credit_note` | Notes |
|---|---|
| `number`, `issued_on`, `tax_amount`, `total_amount`, `currency`, `mode` | Numbered in its own series, such as `CN-00001`. The total includes the tax. |
| `account_id`, `invoice_id` | |
| `reason` | Staff only |
| `customer_note` | Shown to the customer. On one credit note, not in a list. |
| `lines` | `invoice_line_id`, `net_amount` and `tax_amount`. On one credit note, not in a list. |

### Credit and refund in one step

For a paid invoice, `credit` leaves the money as the account's credit, and the payment's `refund` sends it. The invoice's action `credit_refund` does both, with one approval. It needs `manage_billing` and `refund_payments`, and a recent login.

```
POST /api/billing/credit_refund/preview
{"invoice": 56, "lines": [{"line": 71, "amount": 3000}]}

POST /api/billing/invoice/56
{"credit_refund": {"idempotency_key": "<uuid>", "expected_revision": 2, "reason": "Arrived damaged",
                   "lines": [{"line": 71, "amount": 3000}], "wait": false}}
```

- `lines` are as for a [credit note](#credit-notes): amounts before tax, and all that is left without them.
- **Show the preview before you ask.** It saves nothing, and answers with `lines` (`line`, `amount`), `tax_amount`, `credit_amount`, `refund_amount`, `kept_amount`, `currency` and `refunds`: for each payment that gets money back its id in `payment`, `amount`, and what it was [paid with](#what-customers-see) in `paid_with`, `brand` and `last4`.
- `refund_amount` can be less than `credit_amount`. What the invoice still owed is only taken off, and what was paid by check or as goodwill stays the account's credit, `kept_amount`. When nothing can be sent back, the answer is `over_limit`: use `credit`.
- `wrong_state` and `dispute_open` as for the [refund of a payment](#payments), and then nothing is credited. The preview also answers `payment_in_progress` while a payment page for this invoice is open. The action itself [closes that page](#invoices) first.
- **`"wait": true`** is for goods that have to come back first. Nothing moves, the status is `waiting`, and the customer sees nothing. When the goods are there, post `{"go_ahead": {"expected_revision": 2, "idempotency_key": "<uuid>"}}` to `credit_refund/<id>`, with the record's own `revision`, which starts at 2. It moves the amounts that were asked for and approved. It answers `over_limit` when less is left on a line than was asked for, and `record_changed` when an amount would be different now, or when your `revision` is old. Nothing moves then. Read the record again. When it is refused with the current `revision` too, `cancel` it and ask again for what is left.
- **When the refund fails** the status is `refund_failed`. The credit note stays and the money is the account's credit. `{"retry": {...}}` sends it again, with no second credit and no new approval. It answers `over_limit` when the credit was used meanwhile, and `wrong_state` when the payment was refunded in another way since.
- `{"cancel": {..., "reason": "..."}}` drops one that waits, or closes one whose refund failed. It moves no money.
- These three also need `idempotency_key` and `expected_revision`, but the record's own state answers a repeat: a second `go_ahead` or `retry` does nothing more.
- `go_ahead` and `retry` ask for a recent login. List those of one invoice with `credit_refund?invoice=56`.

| Field of `credit_refund` | Notes |
|---|---|
| `status` | `waiting`, `refunding`, `refunded`, `refund_failed`, `canceled`, `closed`. Not a filter: `state` is `waiting`, `credited`, `canceled` or `closed`. |
| `credit_amount`, `refund_amount`, `currency` | What is credited, with tax, and what is sent back |
| `account_id`, `invoice_id`, `invoice_number`, `credit_note_id` | `credit_note_id` is `null` while it waits. One record, not a list, has `account` and `credit_note` instead of their ids. |
| `reason` | Staff only |
| `lines`, `customer_note`, `refunds` | On one record, not in a list |

### An updated invoice

An issued invoice never changes. When something is different after all, such as the address or an item, also after it was paid, make an updated one. Only the difference is owed.

```
POST /api/billing/invoice/56
{"replace": {"idempotency_key": "<uuid>", "expected_revision": 4, "ship_to": {"line1": "9 New Rd", "country": "US", "region": "WA"}}}

POST /api/billing/invoice/81
{"issue": {"idempotency_key": "<uuid>", "expected_revision": 1, "reason": "The customer moved", "waive": false}}
```

1. **`replace`** on the issued invoice answers with a new draft: the same lines, prices, discounts and shipping, with its tax worked out. It is due as any new invoice, so send `due_on` with `issue` to keep the first day. Nothing has moved, and the first invoice still counts. Shipping keeps its price unless you send `shipping`.
2. Change the draft with the [draft actions](#invoices) if more is different. `void` drops it.
3. **Show `change` before you ask.** It is on the draft, and says what issuing it will do:

| Field of `change` | Notes |
|---|---|
| `paid_amount` | What was paid on the first invoice and moves over |
| `due_amount` | What the customer still has to pay. A very small amount, such as less than 0.50 USD at Stripe, cannot be paid online. Offer to waive it. |
| `credit_amount` | What is left over, because the new total is lower. It becomes the account's credit. To send it back, use the payment's `refund`. |
| `waive_amount` | What `waive` would take off `due_amount`: only what the new one costs more than the first |

`change` is `null` while the tax is not known, so say that it cannot be shown yet. It is also `null` on an issued invoice.

4. **`issue`** needs a `reason` here. In one step the new invoice gets its number, the first one is credited in full and shows `credited`, and the money moves over. If anything is refused, nothing has changed. With `"waive": true` the customer does not pay what it costs more. That is goodwill, so it also needs `record_payments` and a recent login.

- `replaces` (`id`, `number`) is on the new one, and `replaced_by` on the first one once the new one is issued.
- It can wait for [a second person](#second-approval) when the customer gets back, need not pay or gets off by hand at least the limit, or when `charge` lines of that much were added. A difference that comes from the tax, the shipping or an `item` does not.
- A waiting charge or one-time discount that you take off here, or that was on it when you `void` it, does not wait again. Add it once more for a later invoice.
- `not_supported` for a subscription's invoice. `wrong_state` when the invoice has a credit note, is of zero, or was replaced already. `dispute_open` when its money was sent back or is disputed. `payment_in_progress` while a bank payment for it is on its way.

### Second approval

When the issuer has a `second_approval_amount`, these can wait for another person: recording, returning or refunding a payment, goodwill, `credit`, `credit_refund`, `issue`, creating a discount or a waiting charge, lowering a plan before its period ends, and raising the limit itself. For `issue`, all discounts and `charge` lines entered on that invoice count together, so splitting one does not avoid the limit. For [an updated invoice](#an-updated-invoice) it is what the customer gets back or need not pay, or what was added by hand since the first one. What went through on that account in the last 24 hours without a second person is added, when it is of the same kind. Everything that lets the customer pay less counts as one kind: credits, goodwill, fixed discounts, discounts entered on an invoice, an early lower plan and a lower updated invoice. The [exact rules](../../django_developer/billing/access.md#second-approval) are in the developer pages. The reply is then:

```json
{"status": true, "data": {"approval": {
  "id": 9, "revision": 1, "status": "waiting", "kind": "manual_payment", "amount": 500000,
  "refund_amount": null, "currency": "USD", "expires_at": 1798561825, "requested_by_id": 4, "issuer_id": 1,
  "account_id": 34, "invoice_id": null, "payment_id": null}}}
```

- Show that it waits, and keep the request ID. The same call with the same ID returns this request while it waits, and the record itself once it is approved. After it was rejected, failed or expired, the ID still returns that request. Ask again with a new one. An issuer edit has no request ID: the same edit finds the waiting request.
- To decide, post `{"approve": {...}}` or `{"reject": {..., "reason": "..."}}` to `approval/<id>`, with `idempotency_key` and the request's own `expected_revision`. The reply is the approval, not the money record.
- **`approve` can answer 200 without doing it.** Read `status`: `approved`, with the new or changed record in `result_id`, or `failed`, with the reason in `error`. Nothing moved when it failed.
- Whoever asked gets 403 `own_request` on `approve`, and so does anyone who created or changed that draft when it is about an `issue`. So does a group API key that does not act as a person (`override_user`), and so does a group token. They cannot ask either: they get 403 `person_needed`, and no request is saved. As with any `credit` or recorded payment, an open payment page on that invoice may already be closed by then. Whoever asked can still `reject` it to take it back, if they have `approve_money`.
- List what waits with `state=waiting`. A request older than 7 days still has that `state`, but shows `status` `expired`.

| Field of `approval` | Notes |
|---|---|
| `status` | `waiting`, `approved`, `rejected`, `failed`, `expired` |
| `kind` | `manual_payment`, `goodwill`, `payment_return`, `refund`, `credit_note`, `credit_refund`, `discount`, `pending_item`, `invoice_issue`, `subscription_change`, `limit_change` |
| `amount`, `currency` | `amount` is `null` for a percent discount and a limit change |
| `refund_amount` | Only for a `credit_refund`, otherwise `null`. Show both: `amount` is credited, `refund_amount` is sent back. |
| `account_id`, `invoice_id`, `payment_id` | What it is about |
| `requested_by_id`, `expires_at` | |
| `account`, `invoice_number`, `requested_by_name`, `decided_by_name` | Not in `data.approval`. A name is `API key <id>` for a key, and `null` for a person who was erased. |
| `reason`, `decided_by_id`, `decided_at` | Not in `data.approval` |
| `values`, `requested_actor`, `decided_actor`, `decision_reason`, `error`, `result_id` | On one approval only. `values` is what was asked for. |

### Payments

`POST payment` records money already received. It takes `account`, `expected_revision` (the account's), `idempotency_key`, `amount`, `method_kind` (`bank`, `check`, `cash`, `other`, `goodwill`, but never `card`) and `received_on`, and optionally `reference`, `hold_until`, `invoices` and `reason`. It can wait for [approval](#second-approval).

- `invoices` is a list of `{"invoice": <id>, "amount": <n>}`, paid in that order. Without `amount` an invoice takes what it still owes, or what the payment has left.
- What is not assigned stays as the account's credit: `unused_amount` on the payment, `credit_amount` on the account.
- `goodwill` is credit the business gives, and needs a `reason`. Nobody paid it, so leave it out of totals of money received. Its event is `credit.granted`, and `credit.taken_back` when it is returned.
- `reason` is kept on the event, not on the payment.
- `hold_until` is for money that may still come back. The invoice shows `paid`, but the project should wait before shipping. It cannot be changed later.
- An unknown field is refused, so a misspelled `hold_until` cannot be missed.

`POST payment/<id>` with `{"return_payment": {"idempotency_key": "...", "expected_revision": 2, "reason": "Bounced"}}` takes the whole payment back. `expected_revision` is the payment's own `revision`, which starts at 2. Every invoice it paid opens again, including any paid with credit from it. This can wait for approval too. A payment that came through the provider gets 409 `wrong_state`, because the provider reports when one is returned.

`POST payment/<id>` with `{"refund": {"idempotency_key": "...", "expected_revision": 3, "amount": 4000, "reason": "Arrived damaged"}}` sends money of an online payment back to the customer. It needs `refund_payments` and a recent login, and can wait for approval.

- `amount` is optional. Without it all of `unused_amount` goes. It can never be more than that, or than the account's `credit_amount`: `over_limit`. So for a paid invoice, make a [credit note](#credit-notes) first, or do [both in one step](#credit-and-refund-in-one-step).
- The reply is the payment, with the new one in `refunds`. The money is off it at once. The refund itself is `created` until the provider confirms it a moment later, so read the payment or the `refund` again.
- 409 `wrong_state`: it is not an online payment, or the bank can still take it back, and `error` says until which day. Or it is a bank payment, and a returned transfer of this account has [no payment](#online-payments) yet. 409 `dispute_open`: the customer's bank has taken money of it back.
- When it fails, the money is `unused_amount` again. Send it again with a new `idempotency_key`. A refund with a `credit_refund_id` is sent again with [that record's `retry`](#credit-and-refund-in-one-step).

| Read only | Notes |
|---|---|
| `state` | `cleared`, or `returned` when all of it is gone and a bank took at least a part |
| `unused_amount` | What is left of it as credit |
| `refunded_amount`, `returned_amount` | What was sent back to the customer, and what was taken back |
| `shortfall_amount` | More was sent back than was left. Goods wait on every invoice it pays, until a credit note says what the money was for. |
| `refunds`, `disputes` | On one payment, not in a list |
| `currency` | The account's |
| `allocations` | On one payment, not in a list |
| `attempt_id`, `provider_ref` | For an online payment: its attempt, and what the provider calls it. Otherwise `null` and empty. |
| `paid_with`, `brand`, `last4` | What an online payment was [made with](#what-customers-see). Empty when the provider did not say, on a payment recorded by hand, and on one made before these fields existed. |

### Online payments

**`attempt`** is one try at paying an invoice through the provider. It is not money: once the provider confirms it, there is a `payment` with its `attempt_id`. Filter with `invoice`, `account` or `status`.

| Field | Notes |
|---|---|
| `status` | Open: `created`, `action_required`, `submitted`, `unknown`, `held`. Closed: `succeeded`, `failed`, `canceled`. See [what each means](../../django_developer/billing/providers.md#what-an-attempts-status-means). |
| `account_id`, `invoice_id`, `provider_id` | |
| `amount`, `currency` | |
| `failure_code` | `declined`, `insufficient_funds`, `expired_card`, `method_unusable` (this card or bank account can never be charged again), `canceled`, `other`, or empty. `action_required` when the customer's bank stopped an automatic charge. |
| `source` | `autopay` for an automatic charge, `guest` for one from a [pay link](#pay-by-link), `staff` for a `use_transfer`, otherwise empty |
| `transfer` | The bank transfer it waits for, or `null`: `url`, `waits_until`, `missing_amount`. The [bank details](#bank-transfers) are a call of their own. |
| `provider_ref` | What the provider calls it |
| `paid_with`, `brand`, `last4` | What the customer chose to pay with, as on the payment. Also while the money is on its way, and after it failed. |
| `expires_at`, `checked_at` | When its page ends, and when the provider was last asked |
| `payment_method` | The saved method that was charged, or `null`. On one attempt, not in a list. |

A `held` attempt needs a person: the provider's record does not match. It blocks other payments on its invoice until it is [settled at the provider](../../django_developer/billing/providers.md#when-a-person-is-needed).

**`dispute`** is money that a customer's bank took back, or may take back. [What billing does then](../../django_developer/billing/providers.md#when-a-bank-takes-money-back) is in the developer pages.

| Field | Notes |
|---|---|
| `kind` | `dispute`: the customer disputes a card payment. `return`: a bank debit or transfer that came back. |
| `status` | `open`, `won` or `lost`. A `return` is always `lost`. |
| `amount`, `taken_amount`, `currency` | What it is about, and what is gone now |
| `reason` | What the bank said |
| `due_at` | Answer it at the provider before this |
| `opened_at`, `closed_at` | |
| `account_id`, `payment_id`, `provider_id`, `provider_ref` | |

`{"set_payment": {"payment": 81, "idempotency_key": "...", "expected_revision": 1}}` is for a returned bank transfer without a payment. List them with `payment__isnull=true`. It says which payment that transfer had paid, by its `id`: an online bank payment of the same account. It takes up to the whole payment, and its invoices are owed again. When the transfer was more, a second row with the rest appears, to settle the same way. It asks a signed-in person for a recent login (440).

**`refund`** is money sent back from an online payment: `account_id`, `payment_id`, `amount`, `currency`, `reason`, `source` (`staff`, or `provider` when it was made on the provider's own site), `status`, `provider_ref`, `failure_code` and `credit_refund_id`. `status` is `created` (not confirmed yet), `submitted` (on its way), `action_required` (the customer has to fill in the provider's form), `succeeded` or `failed`. A `succeeded` one can still fail later. The money is off the payment in every status but `failed`. The payment's action `refund` makes one, and so does the invoice's `credit_refund`.

**`payout`** is money the provider sends to the business: `provider_id`, `provider_ref`, `amount`, `currency`, `status` (`pending`, `paid`, `failed`), `arrives_on` and `contents`: `waiting` (not known yet), `complete`, `mismatch` (it does not add up) or `not_listed` (made by hand at the provider, so nobody can read it). `amount` is below zero when it took money from the business. One payout, not a list, has its `items`.

**`payout_item`** is one thing in it: `payout_id`, `provider_ref`, `kind` (`payment`, `refund`, `return`, `fee`, `other`), `payment_id`, `gross_amount`, `fee_amount` and `net_amount`. Gross less fee is net, and the nets add up to the payout. Below zero it left the business. `payment_id` is `null` when it is about no payment in billing. Filter with `payout` or `payment`.

A [daily check](../../django_developer/billing/providers.md#the-daily-check) fills both, so a payout shows up the day after the provider made it.

**`provider`** is an issuer's account at a payment provider. A create refuses an unknown field. [Setting one up](../../django_developer/billing/providers.md#turn-it-on) is in the developer pages.

| Field | Create | Notes |
|---|---|---|
| `issuer` | Optional | Its `slug`. Needed when more than one is active. |
| `kind` | Required | A provider the server knows: `stripe`, or `fake` for tests |
| `mode` | Required | `live` or `test` |
| `is_active` | Optional, `true` | The only field that can be edited. Off stops new payments. An issuer has at most one active provider for each `mode`. |
| `has_keys`, `account_ref` | No | Whether keys are set, and whose account they are for |
| `public_key` | No | For [a payment form](#a-payment-form-in-your-own-page) in the project's page. Not a secret. Empty until `set_keys` sets it. |
| `checked_through` | No | How far the daily check has come. When it is more than two days ago, the provider gives no answer or refuses the key. On one provider, not in a list. |
| `capabilities`, `webhook_path` | No | What it can do, and where it sends its webhooks. On one provider, not in a list. |

`{"set_keys": {"idempotency_key": "...", "expected_revision": 1, "api_key": "...", "webhook_secret": "...", "public_key": "..."}}` tries the `api_key` at the provider and saves what you send. Send any of the three, the `api_key` first. An empty `public_key` takes it away, and with it the payment form. A key that the provider does not accept, for the other `mode`, or for another account than before is `invalid_field`. Only the `public_key` is ever returned. A repeat answers `record_changed`. While the server's settings do not keep request bodies out of its logs, creating a provider and setting keys are refused with `not_supported`.

**`provider_event`** is a webhook the provider sent: `provider_id`, `event_ref`, `kind`, `object_kind`, `object_ref`, `status` (`received`, `done`, `ignored`, `held`) and `error`. List what needs a person with `status=held`.

### Accounting

What a customer owes changes with every bill, credit and payment. Each such change is one document for the business's accounting. So is each payout of the provider. The [developer page](../../django_developer/billing/accounting.md) says exactly what each holds.

**The spreadsheet.** These three cover the whole business. They need `view_billing` or `manage_billing`, global: a group's staff or key gets 403.

| `GET` | You send | Reply |
|---|---|---|
| `accounting/export` | `mode`, `starts_on`, `ends_on`, optional `issuer` | The file `accounting-<issuer>-<mode>-<starts_on>-<ends_on>.csv`, not JSON |
| `accounting/summary` | The same | `data`: a row for each kind and currency, with `kind`, `currency`, `count` and `total_amount` |
| `accounting/missing` | `mode`, optional `issuer`, `start` and `size` (10, at most 100) | Lines of issued invoices without an `accounting_code`, oldest first: `invoice` (its id), `number`, `line` (its id), `kind`, `description`, `net_amount`, `currency`. Also `count`, `start` and `size`. Lines of nothing, tax and [imported](#an-invoice-that-was-sent-elsewhere) invoices are left out. |

- `mode` is `live` or `test`. A file never holds both. `issuer` is its `slug`, needed when more than one is active. The slug of one that is switched off works too.
- Both days are included, in the issuer's time zone, and it can be at most 366 days. A document is in the file of the day it was entered in billing. So a payment entered in February for a day in January is in February's file, with both dates.
- After an issuer's `timezone` changes, its days begin at another moment, and a document from around midnight could be in no file, or in two. So start the next file one day earlier, and leave out every `reference` that the last file already had.
- The `amount` column adds up to the summary, for each kind and currency. In the summary amounts are whole numbers, as everywhere. In the file they have the currency's own decimals: `-35.00`, or `3500` for yen.

| `kind` | What it is | `total_amount` |
|---|---|---|
| `invoice` | An issued invoice, also one that was voided later | Above zero |
| `imported_invoice` | An invoice that [another system sent](#an-invoice-that-was-sent-elsewhere). The books may have it already, so do not enter it twice. | Above zero |
| `import_undone` | An import that was a mistake and was taken back | Below zero |
| `void` | An issued invoice that was voided | Below zero |
| `credit_note` | A credit note | Below zero |
| `payment` | Money received | Below zero |
| `payment_return` | A payment, or a part of one, that was taken back | Above zero |
| `payment_return_reversed` | The bank gave it back, because a dispute was won | Below zero |
| `refund`, `refund_failed` | Money sent back to the customer, and a refund that failed | Above zero, below zero |
| `goodwill`, `goodwill_return` | Credit the business gave, or took back. Never money. | Below zero, above zero |
| `payout` | Money the provider sent to the business's bank | Above zero. Below zero when it took money. |

A `payout` changes nothing that a customer owes, so leave it out when you add up what customers owe.

The file has one row for each line of a document. What belongs to the document is on every row, except `document_total`, which is on its first row only. The columns, in this order. New ones will come at the end:

| Column | Notes |
|---|---|
| `mode`, `kind` | |
| `reference` | Our id of the document |
| `recorded_on`, `date`, `due_on` | The day it was entered, the day it counts for, and when an invoice is due |
| `number` | Of the invoice or credit note |
| `invoice_number` | The invoice that a void, an undone import or a credit note is about, or that this part of a payment went to |
| `corrects` | The `reference` of the document that this one undoes or reduces |
| `customer_ref`, `customer_name` | The account's `uuid`, and the name on the invoice, or the account's name for money. Empty for a payout. |
| `currency`, `document_total` | |
| `line_kind` | A line's `kind`, `tax`, or `applied` (paid an invoice), `credit` (kept as credit), `returned`, `refunded`. Of a payout: `payment`, `refund`, `return`, `other`, and `fee` for all its fees. |
| `description`, `quantity`, `unit_amount`, `list_amount`, `discount_amount`, `waived_amount` | As on the [invoice line](#invoices). Only `description` is also on other kinds. On a void all but `unit_amount` are below zero. |
| `amount` | What this row adds to what the customer owes. Of a payout, what it adds to the bank. |
| `discounts` | Their names, with `; ` between them |
| `accounting_code` | |
| `period_start`, `period_end` | The first day a line covers, and the first day after it |
| `method_kind`, `payment_reference`, `provider_ref` | Of a payment. A payout has its own `provider_ref`. |
| `po_number`, `project_reference` | The invoice's `po_number` and `reference` |
| `reason` | |
| `tax_name`, `tax_percent`, `taxable_amount` | Of a `tax` row: which tax, its rate, and the amount it is taken from. The last is empty on a credit note. |
| `zero_tax_reason` | Of an ordinary row without tax: [why](#tax) |

Tax has rows of its own, one for each rate, after the lines of the invoice, void or credit note. The `amount` of an ordinary line is before tax.

Text that starts with `=`, `+`, `-`, `@`, a tab or a new line has an apostrophe before it, so a spreadsheet does not run it. The file is UTF-8 with a byte order mark.

**What has no code.** List plans and shipping options without one with an empty filter: `plan?is_active=true&accounting_code=`, and the same on `shipping_option`. If your client leaves empty values out of a request, `accounting_code__in=,` asks the same. A code set now goes on new invoices only.

**`accounting`** is a connection that sends the same documents to an accounting system, each one once. A create refuses an unknown field.

| Field | Create | Notes |
|---|---|---|
| `issuer` | Optional | Its `slug`. Needed when more than one is active. |
| `kind` | Required | `quickbooks`, or `fake` for tests |
| `mode` | Required | `live` or `test`. Both kinds take only `test` today. |
| `starts_on` | Required | Documents entered on this day or later are sent. Can be edited. An earlier day sends the older ones too. |
| `is_active` | No | `true` when it is made, but `false` for `quickbooks`. Can be edited. Switched on again, it sends nothing twice. Switching on is refused with 409 `wrong_state` while something is missing, and `error` says what. |
| `posts_to` | No | The accounts and products there, as `{name: id}`. Can be edited: only the names you send change. An id that is not one of its [choices](#connect-quickbooks) is refused with 400. |
| `company_ref`, `company_name` | No | The company that staff signed in to. Empty before that. |
| `is_connected` | No | On one connection: whether somebody is signed in there. Always `true` for `fake`. |
| `missing` | No | On one connection: what staff still have to do, one text each, such as `Connect QuickBooks` or `Choose bank` |
| `queue` | No | On one connection: how many documents are `waiting`, `unknown` and `failed` |

An issuer has one connection for each `kind` and `mode`, also while it is off.

#### Connect QuickBooks

1. `POST accounting/<id>` with `{"connect": {"return_url": "https://..."}}`. The page to come back to must be one of the issuer's `return_origins`. Send it without the `accounting` of an earlier try. The reply has `data.url` and `data.expires_at`, an hour from now. It asks for a recent login.
2. Send the browser to `url`. Somebody signs in at Intuit and picks the company. The address works once.
3. They come back to `return_url` with `accounting` added:

| `accounting` | Meaning |
|---|---|
| `connected` | Signed in. Read the connection again and show `company_name`. |
| `declined` | They said no |
| `other_company` | Something was sent to another company already, or this company has another connection |
| `not_supported` | The company is not in the US, or the server cannot use it |
| `failed` | It was not accepted, or there was no answer. Start again. |

An address that was used, or is too old, shows a 404 `not_found` in place of your page.

4. `GET accounting/choices?connection=<id>` (`configure_billing`, global) gives for each name in `posts_to` a list of `id` and `name`:

```json
{"status": true, "data": {"bank": [{"id": "35", "name": "Checking"}], "fees": []}}
```

It asks QuickBooks each time, so it can take some seconds, or answer 503 `provider_unavailable`. Before anybody signed in it is 409 `wrong_state`. The names, and what is booked on each, are in the [developer page](../../django_developer/billing/accounting.md#connect-a-company).

5. Save them with `{"posts_to": {"bank": "35"}, "expected_revision": 4}`, all at once or one by one. Then send `is_active: true`.

**`accounting_link`** is one document that was sent, or tried: `connection_id`, `status`, `remote_ref`, `error`, `tried_at` and `event`, which holds `uuid`, `kind`, `reason`, and the `account`, `invoice` and `payment` it is about. All three are `null` for a payout. Filter it with `connection` and `status`. One link, not a list, also has `retries`: how often somebody let it go again.

| `status` | Meaning |
|---|---|
| `sent` | It is there, as `remote_ref`, since `tried_at`. An `imported_invoice` was not sent but found there. |
| `unknown` | It is being sent, or there was no answer. Billing looks it up and tries again by itself. |
| `failed` | It was refused, or an imported invoice was not found there. `error` says why. The customer's later documents wait behind it (behind an imported invoice only what is paid or credited on it, and what the customer has after that), or the later payouts. With QuickBooks, everything of an account waits until billing knows which customer it is there: its imported invoice is found, or you use `set_customer`, or `booked` with the ID. |

What you can do about a `failed` one. None takes a request ID or a revision. A repeat gets 409 `wrong_state`, except of `set_customer`, which says the same again:

| Action | When |
|---|---|
| `{"retry": true}` | It was corrected there, or here |
| `{"retry_all": true}` | The same for every failed document of this connection, for example after a missing product was made |
| `{"set_customer": {"name": "Harbor Kiosks"}}` | Nobody knows which customer there this account is. `name` is its exact name there. 400 when there is none, 409 `already_exists` when another account is that customer. All failed documents of the account go again. |
| `{"booked": {"remote_ref": "812"}}` | Somebody entered it there by hand. What waits behind it goes. `remote_ref` is its ID there, and optional. This is not the invoice number. QuickBooks shows it in the address of the record's page, as `txnId`. For an invoice, send it when you can: billing then knows the customer, and links the payment. 400 when there is no such invoice or it has another number, 409 when it is on a customer that is another account, or not this one. Also for a payment that is there already. |

### Edits and actions

- An action is posted to the record as one key, as above. Send one action at a time and no other fields with it, except `group`. A reason is up to 500 characters. An unknown field inside the action is refused.
- An action returns the whole record as it is now, so a portal can update its row from the reply. The exceptions are `connect`, which returns the address to go to, `data.approval`, `rebill` and `replace`, which return the new draft, `create_link`, which returns the link, and `credit_refund`, which returns the new record.
- In a plain edit, a blocked or unknown field is ignored, as on every django-mojo endpoint.
- Recording, returning or refunding a payment, `issue` with `waive`, a credit with its refund, saying which payment a returned bank transfer had paid, approving or rejecting, creating, changing or connecting an issuer, a provider or an accounting connection, and setting a provider's keys ask a signed-in person for a recent login (440). API keys are not asked.

### Events

`event` is the history of every change. A list row has `kind`, `created`, `user_id`, `actor_name` and `reason`. `actor_name` is the person's name, `API key <id>` for a key, and `null` when billing did it itself or the person was erased. One event, or a list with `graph=default`, names that id `user`, and adds `actor` (names the API key when one was used), `data` and `sent_at`. Filter it with `account`, `invoice` or `payment`. A refund and a dispute are named by their `uuid` in `data`. A plan, subscription, discount, waiting charge, shipping option, tax exemption, credit note, approval, provider, payout, accounting connection or pay link is named by its id in `data`, and an attempt or a saved method by its `uuid`. The [kinds](../../django_developer/billing/calls.md#events-for-projects) are in the developer pages.

These replies hold internal notes and staff names, so never show them to customers.

### Emails

When the server has email on, billing sends the customer each invoice, a receipt for each payment, a message when a payment fails or a refund was sent, reminders of unpaid bills, a notice before a yearly plan renews, and one when a change of plan waits for its day. The [exact rules](../../django_developer/billing/calls.md#customer-emails) are in the developer pages.

**`notice`** is one email to one address. Filter it with `account` or `invoice`.

| Field | Notes |
|---|---|
| `kind` | `invoice`, `receipt`, `payment_failed`, `refund`, `reminder`, `renewal` or `plan_change`. Not a filter. |
| `recipient` | |
| `status` | `sent`: the mail service took it. `unknown`: it may not have arrived, and it is not sent again by itself. Not a filter. |
| `sent_at` | `null` while `status` is `unknown` |
| `account_id`, `invoice_id`, `invoice_number` | The invoice is `null` on a receipt or a reminder for several invoices, on an email about none, and on a refund when the invoice is void |
| `account` | Its `id`, `uuid`, `name` and `mode` |

List what a person should look at with `sent_at__isnull=true`. An email that is being sent right now is in it too, for a moment. Ask the customer, or use the invoice's `send`.

`manage_billing` can also read wherever `view_billing` can. The later `configure_billing` changes also ask for a recent login.

## Webhooks

`POST /api/billing/webhook/<provider uuid>` is for the payment provider only. The full address to give it is the host plus the provider's `webhook_path`.

It needs a JSON body of at most 256 KB with a valid signature on the raw bytes. It answers `{"status": true}` at once and does its work in a job. A bad signature gets 400 `invalid_field`, an unknown address 404 `not_found`, and more than 600 requests a minute from one address 429.
