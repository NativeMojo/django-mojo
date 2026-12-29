# Billing providers and online payment

> Everything here is built, also for live money. It has been tried in test mode only, so make one small live payment yourself first and refund it. See [README.md](README.md).

A provider is the company that takes a card or bank payment. Billing talks to it through one interface, so nothing else in the app knows which one it is. There are two:

- `fake` moves no money. It is for tests and for trying things out.
- `stripe` is Stripe, with each business's own account. See [Set up Stripe](#set-up-stripe). Its module passes the [shared checks](#run-the-shared-checks), and the checks in a real Stripe sandbox that are described there.

## How a payment works

1. `attempts.start_payment` saves a `PaymentAttempt`, then asks the provider for a page to pay on, or for [a form in the project's own page](#a-payment-form-in-the-projects-page). A saved method is charged at once, normally without either, and a [bank transfer](#bank-transfers) needs neither.
2. The customer pays there. Card and bank details never reach the project.
3. A webhook arrives, the customer comes back, or the [sweep](#the-sweep) runs. Each one only makes billing **read the payment again**, with `attempts.sync`.
4. When that read says the money arrived, billing creates the `Payment` and puts it on the invoice.

- An attempt is a try. A `Payment` is money received. `pending` and `failed` exist only on the attempt.
- What a browser or a webhook says never moves money. Only a fresh read does, so repeats and a wrong order change nothing.
- The attempt's `uuid` is our reference at the provider. The same reference never charges twice.
- [Autopay](#charging-without-the-customer) makes attempts too. From step 2 on they are like any other.
- An answer that was read before the attempt last changed is thrown away and read again.
- The provider gets the total only. **Never send it the tax, or the calculation of a tax service.** Billing [reports each sale](calls.md#what-the-tax-service-is-told) itself, and a payment that carries its tax would report it a second time.
- No provider call happens inside a database transaction. `BillingProviderBase.call` raises `RuntimeError` there. With Django's `ATOMIC_REQUESTS` on, every request is a transaction, so online payment does not work.

### Which way to pay, and how much

Each business decides on its [issuer](records.md#who-is-billing-and-who-pays) which payments may come online. An amount is in the smallest unit of the bill's currency.

| Field | Default | What it does |
|---|---|---|
| `card_max_amount`, `bank_debit_max_amount` | Empty | The most that one card payment or bank debit may be. Empty is no limit, `0` is never. |
| `bank_transfer_min_amount` | Empty | From this amount the customer may also pay by bank transfer. Empty is never, `0` is always. |
| `bank_hold_days` | 5 | How long goods wait after a bank debit or transfer |
| `transfer_wait_days` | 14 | How long after its due date a bill waits for a bank transfer |

- They count when a payment starts or arrives, also for bills that are out already. What the provider cannot take is left out too. `attempts.allowed(invoice, amount)` lists what is left: `card`, `bank_debit`, `bank_transfer`.
- `invoice.ways_to_pay()` lists what can pay its balance now. Customers get it as `pay_with`, so that their page shows the right buttons: one for a card or a bank debit, and one for a bank transfer. While a bank transfer is waited for, they show its details instead of that second button.
- A page or form offers both a card and a bank debit when both are left. `start_payment(..., pay_with="card")`, or `"bank_debit"`, limits it to one, for a project that lets the customer choose first. It is refused with `over_limit` when that one is not left. It is part of the request, so the same `key` with another choice is an `idempotency_conflict`.
- When nothing is left, `can_pay_online` is false and `start_payment` is refused with `over_limit`. So is a saved method over its limit, and a page or a form when only a bank transfer is left. For autopay it counts as having no method.

### Bank transfers

Billing asks the provider for one, and the customer stays on the project's page:

```python
attempt = attempts.start_payment(bill, key=str(uuid.uuid4()), request=request, transfer=True)
attempt.waiting_transfer()      # {"url": "https://...", "waits_until": "2027-01-15", "missing_amount": 5000000}
```

`url` is the provider's page with the bank details. Open it in a new tab: it has no way back. That is why the provider's own page and form never offer a bank transfer. When money that this customer sent earlier covers the bill, it is paid at once, and there is nothing to wait for.

To show the bank details on the project's own page, ask for them each time that page is shown:

```python
attempts.transfer_details(bill)
# {"bank_name": "...", "account_holder": "...", "routing_number": "...", "account_number": "...", "reference": "..."}
```

It is `None` when the provider only has its page, so keep the link as the fallback. Billing never stores these, and they are in no graph, list, export or event. From the browser it is `my/transfer/<invoice uuid>` for somebody who may pay the invoice, and `transfer/<invoice id>` for staff who can read it. Both are refused with `not_supported` while `MOJO_SENSITIVE_BODY_PATHS` does not cover the billing path. An endpoint of your own that passes them on needs its path in that setting too, or they end up in the request log.

A transfer can take weeks, so the attempt stays `action_required` with an end of its own: the last moment of the due date plus `transfer_wait_days`, or of today plus those days when the bill is late.

- The bill stays open and payable. A new payment, a credit note, a void or a payment that staff record closes the transfer first, as any [open payment](calls.md#an-open-online-payment). Autopay does not start beside it.
- **Too little arrived.** It still waits, and `billing:transfer_short` tells staff once. The customer can send the rest. Or staff credit what is missing. Or they take what is there with `use_transfer`, and the rest stays owed.
- **Too much arrived.** The payment is never more than its bill. The rest is unplaced.

**Money no payment took.** A transfer that arrives late, twice, or for a bill that was paid in another way stays at the provider. Billing shows it as `unplaced_amount` on the account and files `billing:payment_unplaced`. `GET account?unplaced=1` lists every account with such money. It is not credit: the provider puts it on the next bank transfer this customer starts, so it would count twice. Staff have two ways:

- `funds.use_transfer(invoice)`, or the invoice's action, pays any bill of the account with it, at most the balance. A transfer that waits for that bill is closed first. When no money has arrived the answer is `wrong_state`, and the transfer goes on waiting.
- Send it back at the provider. Do one of the two within 75 days, because a provider can move money that nobody used to the business. Billing files `billing:payment_unplaced` for that too.

### When a bank takes money back

Each case is a [`Dispute`](records.md#money-that-goes-back): kind `dispute` for a card payment that the customer disputes, kind `return` for a bank debit or transfer that came back.

- **It counts from the day the money leaves,** not from the day a dispute is lost. Any part can go. What the payment had left goes first, then what it paid, newest first, and those bills are owed again.
- **A dispute that is won** gives the bills back what it took from them. What they no longer owe becomes credit. Until it is closed the bill is `is_disputed`, and autopay waits. A bank that only asks a question takes nothing, and the bill is `is_disputed` as well. Which goods wait is in [Has it been paid?](calls.md#has-it-been-paid).
- **Answer a dispute at the provider,** before `due_at`. `billing:dispute_opened` tells staff.
- A lost dispute and a returned bank debit turn autopay off. A returned bank transfer does not.
- Staff cannot return a payment that came through a provider by hand.

**A returned bank transfer** does not always say which payment it had paid. When only one fits, billing uses it. Otherwise no bill changes, and `billing:return_unmatched` asks a person to say it, with the dispute's action `set_payment`. It takes up to the whole payment. Money of it that was refunded before has then left twice, and is the payment's `shortfall_amount`. When the transfer had paid several, the rest becomes a second row, to settle the same way. Until then goods wait on every bill of this account that an online bank payment pays, `use_transfer` and a refund of an online bank payment are refused, and nobody should send its money back at the provider, because the money may be gone. When it was meant for a bill that still waits for its transfer, settle it once that is paid.

### Refunds

`refunds.create(payment, reason, key)`, or the payment's action `refund`, sends money of an online payment back to the card or bank account it came from.

- **How much:** what is left of the payment, and never more than the account's credit. A paid invoice leaves nothing, so [credit](calls.md#built) what the refund is for first. The credit note gives its tax back and makes the money credit, and the refund sends it. Without `amount` all of it goes. [Both in one step](calls.md#credit-and-refund-in-one-step) is `credit_refunds.start`.
- **It is refused** with `wrong_state` for a payment that did not come through a provider, before `hold_until`, when the bank can still take the money back, and for a bank payment while the account has a [returned transfer](#when-a-bank-takes-money-back) without a payment, because that may be this one. While a dispute has taken money of this payment, it is refused with `dispute_open`.
- The money is off the payment and off the credit at once, so nobody can use it or send it a second time. The provider is asked by a job after the commit.
- **Without an answer** the refund stays `created`. The [sweep](#the-sweep) reads the payment, and only asks again when the provider does not have our refund. After a day it files `billing:refund_stuck`, and goes on trying.
- When the provider refuses, the refund is `failed` and the money is credit again, with `billing:refund_failed`. The same when it fails later, which can be days after it `succeeded`. Make a new one, or `retry` the credit and refund it belongs to.
- **A bank transfer** has no account to go back to. The provider emails the account's `email` and asks where to send it, so the account needs one. Until the customer answers, the refund is `action_required`. When they never do, it fails.
- At the issuer's limit a refund over REST waits for a [second person](access.md#second-approval).
- The customer gets an [email](calls.md#customer-emails) when it was sent.

### Money sent back at the provider

Make refunds in billing, not on the provider's site, except for [money no payment took](#bank-transfers). One that was made there is saved as a [`Refund`](records.md#money-that-goes-back) with `source` `provider`, and `billing:refund_outside` tells staff.

- It takes what the payment had left. No bill opens again, or autopay could charge for the same twice. What is missing is the payment's `shortfall_amount`, and [goods wait](calls.md#has-it-been-paid) on every bill it pays.
- A credit note for what was sent back sets the shortfall to 0. It gives no credit then, because the money went out already. With tax, credit the part before tax, because the tax comes on top. When no amount meets it exactly, take the one that is a cent more.
- When it fails, the money is back on the payment, with `billing:refund_failed`.

## Turn it on

1. List the billing path in `MOJO_SENSITIVE_BODY_PATHS`. Adding a provider or its keys is refused with `not_supported` until it is there.
2. Set the issuer's `return_origins`, the web addresses a customer may come back to. Until it is set, nobody can save a method, or pay online except from a [pay link](calls.md#pay-links-and-printed-bills).
3. [Add the provider and its keys](#add-the-row-and-its-keys). A `live` one takes keys after both permission settings [name what they should](access.md#who-can-grant-them). From then on it takes real money. There is nothing else to turn on.
4. [Send its webhooks to billing](#webhooks).
5. Give the customers `view_account_billing` and `pay_account_billing`. A group API key can hold them too.
6. On every copy of a live database, such as staging or a developer's own, set `BILLING_LIVE_ENABLED = False`. The copy holds the live keys, so without it autopay there charges real customers.
7. Make sure jobs and scheduled tasks run. Webhooks, events, the sweep and the [daily check](#the-daily-check) need them.

| Setting | Default | Purpose |
|---|---|---|
| `BILLING_LIVE_ENABLED` | `True` | Set it to `False` to switch live money off. A value that cannot be read counts as off. When off, a `live` provider starts nothing: no customer, page, charge, saved method or refund. What was started before can still be read and canceled, and webhooks still work. Also covers [tax](calls.md#tax): when off, no tax is asked for or reported with a `live` key. So a copy of a live database never adds a sale to a real tax report. |
| `BILLING_ALLOW_FAKE_PROVIDER` | `False` | Allow the `fake` provider, always with test money only. Also allows the [fake accounting connector](accounting.md#a-connection) and the fake [tax service](calls.md#tax), with test documents and test invoices only. |
| `MOJO_SENSITIVE_BODY_PATHS` | `[]` | Must cover the billing path, such as `["/api/billing"]`. Keeps keys and webhook bodies out of logs and incidents. |

All three are read from the settings file only. A database setting changes none of them, so a copy of a database cannot bring its own.

`return_origins` is a list of up to 20 addresses, such as `https://app.example.com`. The scheme, host and port must match exactly. An address with a path also allows the pages below it. There are no wildcards.

### Add the row and its keys

```
POST /api/billing/provider
{"issuer": "main", "kind": "fake", "mode": "test"}

POST /api/billing/provider/3
{"set_keys": {"idempotency_key": "<uuid>", "expected_revision": 1,
              "api_key": "...", "webhook_secret": "...", "public_key": "..."}}
```

Both need `configure_billing`, held globally, and a login within 15 minutes. From Python use `keys.set_keys(provider, api_key=None, webhook_secret=None, public_key=None)`.

- An issuer has at most one active provider for `live` and one for `test`. An account always uses the active one of its own issuer and `mode`. Without one, or without keys, the answer is `not_supported`.
- The new `api_key` is tried before it is saved. It is refused when the provider does not accept it, when it is for the other `mode`, or when it belongs to another account at the provider than the one already stored.
- To move to another account at the provider, switch this row off and add a new one. `is_active` off only stops new payments. Open ones are still read through the old row.
- Send the keys you want to change, but the `api_key` first. After a change of `webhook_secret`, a webhook signed with the old one is refused. Nothing is lost: the provider sends it again, and the sweep reads open attempts anyway.
- `api_key` and `webhook_secret` are stored encrypted and never sent back. Replies show `has_keys`.
- `public_key` is only for [a form in the project's page](#a-payment-form-in-the-projects-page). It is not a secret, and replies show it. Set it to an empty text to stop offering the form. It is refused when it is for the other `mode`. Billing cannot tell whose account it is for, so take it from the same place as the `api_key`.
- Give each issuer its own account at the provider. A payout holds all the money of the account it comes from, so an account that two issuers share would put the same payouts in the books of both.

### Set up Stripe

Do this in the business's own Stripe account, once for test and once for live:

1. **Payment methods.** Switch on cards, ACH Direct Debit and Bank transfers. Leave the reconciliation of bank transfers automatic. A card or debit that is off is missing on the page, whatever the issuer's limits say. But `pay_with` still lists it, and a payment held to it is refused, so set its `card_max_amount` or `bank_debit_max_amount` to `0`. Leave `bank_transfer_min_amount` empty while Bank transfers are off.
2. **A key.** A secret key (`sk_test_`, `sk_live_`) works. A restricted key (`rk_`) needs the rights below, and nobody has tried one yet.
   - Write: customers, Checkout Sessions, PaymentIntents, payment methods, refunds
   - Read: the account, the balance and its transactions, charges, disputes, payouts, SetupIntents, mandates, and the cash balance of customers
   - For [a form in the project's page](#a-payment-form-in-the-projects-page), also the publishable key (`pk_test_`, `pk_live_`) as `public_key`. Stripe shows it next to the secret one.
3. **A webhook** to the address in [Webhooks](#webhooks), for `checkout.session.*`, `payment_intent.*`, `setup_intent.*`, `payment_method.*`, `charge.*`, `refund.*`, `cash_balance.funds_available` and `customer_cash_balance_transaction.created`. Its signing secret is the `webhook_secret`. Any other event is stored as `ignored`.
4. **Payouts** on an automatic schedule. Stripe does not say what is in a payout that somebody makes by hand, so billing cannot send it to accounting.
5. **Customer emails.** Switch off Stripe's own receipts when billing [emails the customers](calls.md#customer-emails), or they get two.
6. **Limits.** Stripe has a weekly limit for bank debits. Ask its support to raise it when bills are large.

Billing takes bills through Stripe in US, Canadian and Australian dollars, pounds, euros and yen. Bank debits and transfers are for US dollars only. One debit can be up to 999,999.99, and one card payment up to 9,999,999.99.

[Stripe Tax](README.md#turn-on-tax) uses the key of the issuer's own `stripe` row: the active one, or else the newest with a key. A restricted key then also needs write access to tax calculations and transactions, and read access to the tax settings and registrations.

### A payment form in the project's page

By default the customer goes to the provider's page and comes back. With `embedded=True` they pay in a form inside the project's own page instead:

```python
attempt = attempts.start_payment(
    bill, "https://app.example.com/billing", key=str(uuid.uuid4()), request=request, embedded=True)
attempt._form           # {"provider": "stripe", "client_secret": "...", "public_key": "pk_test_..."}
attempt._redirect_url   # None
```

From the browser it is `my/pay` with `embedded`. The [REST pages](../../web_developer/billing/README.md#a-payment-form-in-your-own-page) have the JavaScript to copy, and say what to do when the customer has paid, closes the form or cannot see it.

The form is Stripe's own, so card and bank details still never reach the project. What the project has to set up:

1. **The `public_key`** of the issuer's provider row. Without it, or with a provider that has no form, the answer is `not_supported`. No attempt is saved, so send the same request without `embedded` for the provider's page.
2. **https,** also for the page itself. Only with a test key does plain `http://localhost` work.
3. **Stripe's script** from `https://js.stripe.com/endive/stripe.js`, loaded by the page. Never bundle it or serve a copy.
4. **The page's content policy,** when it has one. It must allow:

   ```
   script-src  https://js.stripe.com https://*.js.stripe.com https://checkout.stripe.com
   frame-src   https://js.stripe.com https://*.js.stripe.com https://hooks.stripe.com https://checkout.stripe.com
   connect-src https://api.stripe.com https://checkout.stripe.com
   img-src     https://*.stripe.com
   ```

   Stripe's integration security guide has the current list.
5. **Not in a frame.** A page that is itself inside an iframe cannot show the form.
6. **Apple Pay** needs the page's domain registered in the Stripe account, among its payment method domains, once for test and once for live. Without it the form works, but does not offer Apple Pay.

- The form takes the same ways to pay, limits, `pay_with` and 30 minutes as the page. It shows no saved methods. A saved `method` needs no form: `embedded` changes nothing there, and when its bank wants the customer, `_redirect_url` is set as always.
- **The same request gives the same form** while it is open, so a customer can close it and open it again. With another key the form is closed at the provider before the new one opens. The same key with and without `embedded` is refused with `idempotency_conflict`.
- **A bank debit** opens Stripe's own window to connect the bank, on the project's page.
- **A bank transfer** is not in the form. Offer it with a second button, which [starts it](#bank-transfers) without a form.
- `return_url` is still required and checked. A bank that needs its own site brings the customer back there.
- `client_secret` opens this one payment. Give it to that customer's page only, and do not store or log it. Billing does neither.
- [Pay links](calls.md#pay-links-and-printed-bills) and [saving a method](#saved-methods) always use the provider's page.

**Tried** in Stripe's sandbox with a real browser on 22 December 2026: cards, a card that asks to confirm, a bank debit, and a bank transfer from a button beside the form. The customer stays on the page each time. Apple Pay is not tried. Pay with a test card in your own page before you go live.

### Webhooks

At the provider, send webhooks to the project's host plus the row's `webhook_path`, which is `/api/billing/webhook/<provider uuid>`.

1. The body must be JSON of at most 256 KB, with a valid and recent signature. Anything else gets 400 and is not stored. One address may send 600 a minute.
2. A webhook for another account or mode is stored as `held` and not used.
3. Otherwise a `ProviderEvent` is saved, a job is queued, and the answer is 200. The body is not kept.
4. The job reads the object the webhook names. When the provider does not answer, the event stays `received` and is tried again, once an hour for 3 days.

A repeat is the same `ProviderEvent`. It is handled again unless it is `done` or `ignored`.

| Event `status` | Meaning |
|---|---|
| `received` | Waiting for its job |
| `done` | Read, and applied when there was something to apply |
| `ignored` | Nothing for billing: another kind of object, or a payment billing did not start |
| `held` | Needs a person. See [When a person is needed](#when-a-person-is-needed). |

## What an attempt's status means

| `status` | Open? | Meaning | What happens next |
|---|---|---|---|
| `created` | Yes | Saved. The provider has not answered yet. | Read again |
| `action_required` | Yes | The customer has a page to finish, or a [bank transfer](#bank-transfers) is waited for. A declined card stays here, so they can try another. | Canceled once its 30 minutes, or the days for a transfer, are over. For autopay at once, because nobody is there to finish it. |
| `submitted` | Yes | The money is on its way, for example a bank debit. The invoice's `pending_amount` holds it. | `succeeded` or `failed`, often days later. If it is canceled on its way, it is `failed` with the code `canceled`. |
| `unknown` | Yes | The provider did not answer. Nobody knows whether it happened. | Only a read settles it |
| `held` | Yes | The provider's record does not match ours. No money moved. | See [below](#when-a-person-is-needed) |
| `succeeded` | No | The money arrived, and there is a `Payment` | |
| `failed` | No | It did not go through. `failure_code` is `declined`, `insufficient_funds`, `expired_card`, `method_unusable`, `canceled` or `other`. `method_unusable` is a card or bank account that can never be charged again, such as a closed account or a stolen card. Autopay does not try it again. | |
| `canceled` | No | Closed without taking money. An autopay try whose bank wanted the customer has the `failure_code` `action_required`. | |

- An invoice has at most one open attempt. The database enforces it.
- When the provider knows nothing of an attempt, it stays open until its time is over, and then becomes `canceled`. That is 30 minutes, or 24 hours for autopay.
- `failed` and `canceled` are not the last word on money. If the provider later says it did arrive, it is recorded. What the invoice no longer owes becomes the account's credit.
- Money that goes back changes the `Payment` and the invoice. The attempt stays `succeeded`. See [below](#when-a-bank-takes-money-back).
- A bank debit or transfer gets a `hold_until`, the issuer's `bank_hold_days` after it cleared. Until then `funds_cleared` is false. A card payment has none. A customer can take a bank debit back for 60 days, which is longer than goods can wait. So a business that sells for large amounts may want a longer hold, or no debits above a limit.
- It never waits for a [second person](access.md#second-approval).

Voiding, crediting, using credit on, or recording a payment against an invoice with an open attempt has to close that attempt first. The REST endpoints do it by themselves. For your own code see [An open online payment](calls.md#an-open-online-payment).

### Charging without the customer

The [billing run](calls.md#the-billing-run) charges a saved method on the due date when the customer agreed to [autopay](calls.md#autopay), which says when it charges, tries again and gives up. For the provider it differs from a customer's own payment in three ways:

- `charge_saved_method` gets no `return_url`. That tells the provider that the customer is not there.
- When the bank wants the customer to confirm, the attempt is closed at once. Nothing is taken, `payment.action_required` is sent, and the customer pays by hand.
- The attempt has 24 hours, not 30 minutes. While nobody knows whether a charge happened, it blocks the invoice, so nothing charges twice. The sweep reads it again every 5 minutes, and mostly settles it long before.

A try with `source` `autopay` that failed is a new attempt the next time, with a new reference.

### The sweep

Every 5 minutes a job reads what a webhook missed, at most 200 attempts of each provider, the one that waited longest first.

| Attempt | Read again |
|---|---|
| `created`, `unknown` | After 5 minutes |
| `action_required` | Once it has expired. When that read shows no money and no bank transfer, it is canceled at the provider. |
| One that waits for a bank transfer | Every 6 hours, and once it has expired |
| `submitted`, `held` | Every 6 hours |

It skips the rest of a provider's attempts after the first one that gets no answer. An answer that cannot be used is logged, and the next attempt is read. It also queues webhooks and [events](calls.md#events-for-projects) again that were not handled.

After that come [refunds](#refunds), at most 200: those still `created` after 5 minutes are sent, unless the provider has them already, and those on their way are read every 6 hours.

### The daily check

Once a day a job for each provider compares its records with ours, and reads what it [paid out](records.md#money-that-goes-back). It finds what no webhook told us. Money still moves only by reading the payment again, as everywhere.

1. **The key.** When the provider refuses it, or it is for another account or mode, the check stops there with `billing:key_refused`.
2. **What moved.** It lists what moved the provider's balance since the last check, and three days before that. Billing reads again each payment it does not have yet, each one with a refund or a return, and each one with an open dispute.
3. **Our payments.** Each online payment that billing recorded in that time must be at the provider with the same amount. One that is not files `billing:check_mismatch`, and nothing is changed. A payment that is less than an hour old is compared the next day, because its row at the provider can come later.
4. **Bank transfers.** For customers who chose one in the last 90 days, and for those with unplaced money, it reads what arrived, what nobody used and what a bank took back.
5. **Payouts** of the last 30 days, with what is in them. One that is on its way, or cannot be read yet, is read again the next day.

- The provider's `checked_through` is how far the check has come. Without an answer it stays, and the next check starts from the same day. So nothing is left out, however long the provider was away.
- A provider that is switched off is checked too, until 90 days after its last payment. Without its key it is not.
- Payments that billing did not start are left alone. They still count in a payout, because their money is in it.
- `reconcile.run(provider)` checks one provider now. It is safe to repeat.

**A payout** has `contents`: `complete` when everything in it is here and adds up to its amount. Once it is also `paid`, billing sends the event `payout.paid`, and accounting gets [one document](accounting.md#the-documents). `mismatch` does not add up. `not_listed` can never be read, because somebody made it by hand at the provider. Both file `billing:payout_incomplete`, and no document goes, so book these by hand. The next automatic payout then holds everything since the one before, and has the payout made by hand as an item of kind `other`, below zero. Book both on the same clearing account.

### When a person is needed

There is no button for this in billing. Settle it at the provider, usually with a refund there.

A `held` attempt blocks its invoice, and `can_pay_online` is false. It closes as `failed` when a later read shows that none of the money is left with the business: the payment failed, was canceled, or was wholly returned or refunded. If the records match again, it goes on as normal. One that the provider no longer has closes as `failed` 14 days after it was started, because a bank debit could still arrive before that.

A `held` provider event says why in `error`:

| `error` | Meaning |
|---|---|
| `wrong_account` | The webhook is for another account at the provider, or for the other `mode` |
| `not_found` | Billing does not know this payment |
| `mismatch` | The account, mode, customer, reference, amount or currency differs from the attempt |
| `missing` | The provider no longer has a payment that was on its way |
| `closed` | A closed attempt shows as on its way again |
| `went_back` | A paid attempt no longer shows as paid |

Each of these also files an incident. Incidents hold record ids only, and belong to no group. `billing:webhook_held` comes at most once an hour for each payment, and the other three about held or refused webhooks at most once an hour for each provider.

| Incident category | When |
|---|---|
| `billing:payment_held` | An attempt became `held` |
| `billing:payment_left_over` | Money arrived that its invoice no longer owed. It is the account's credit. |
| `billing:transfer_short` | A bank transfer was less than its bill. See [Bank transfers](#bank-transfers). |
| `billing:payment_unplaced` | Money came by bank transfer that no payment took, or the provider moved such money to the business |
| `billing:return_unmatched` | A bank took a transfer back, and a person must say which payment it had paid |
| `billing:dispute_opened` | A customer's bank opened a dispute |
| `billing:refund_outside`, `billing:refund_failed` | A refund was made at the provider, or one failed |
| `billing:refund_stuck` | For a day nobody knows whether a refund was sent. At most once a day for each. It is still tried. |
| `billing:webhook_held`, `billing:webhook_unknown`, `billing:webhook_wrong_account` | A webhook was held |
| `billing:webhook_refused` | A webhook had a bad signature |
| `billing:webhook_stuck` | A webhook could not be handled for 3 days. One for each webhook. |
| `billing:event_unsent` | For 3 days a handler of a billing event failed, the project's own or the [email](calls.md#customer-emails), or the job process did not know it. One for each event. |
| `billing:key_refused` | The provider does not accept the key any more, or it is for another account. Nothing can be paid or read until there is a [new one](#add-the-row-and-its-keys). At most every 12 hours. |
| `billing:accounting_stopped`, `billing:accounting_failed`, `billing:accounting_stuck` | What waits for staff at an [accounting connection](accounting.md#a-connection). |
| `billing:check_mismatch` | The [daily check](#the-daily-check) found a payment that is not at the provider, or not with this amount. Or a payout failed after it was paid, and then accounting must be corrected by hand. |
| `billing:payout_incomplete` | What is in a payout is not known, or does not add up to it |
| `billing:run_failed` | The [billing run](calls.md#the-billing-run) failed for an account, for example when a line source raised. At most once a day for each account. It is tried again every hour. |
| `billing:email_not_ready` | A [customer email](calls.md#customer-emails) waits, because there is no mailbox that can send, no `BASE_URL`, or request bodies are not kept private. At most once a day for each issuer. |
| `billing:email_unknown` | Nobody knows whether a customer email went out. It is not sent again. One for each `Notice`. |

## Saved methods

The provider keeps the card or bank account. Billing stores what may be shown: kind, brand, last four digits and expiry.

| `methods` | What it does |
|---|---|
| `start_save(account, return_url)` | The provider's page where the customer adds a method |
| `customer(account, provider)` | The `ProviderCustomer`, made at the provider on first use. The provider gets the account's `uuid`, `name` and `email`. |
| `sync(customer)` | Make our list match the provider's |
| `set_default(method, request=None)` | Choose the default |
| `remove(method, request=None)` | Remove it at the provider, then here |

- A new method shows up when the provider's webhook arrives, or when the page asks for `my/methods` with `refresh=1`.
- The first usable method becomes the account's `default_payment_method`. So does the first one at a new provider. Removing the default leaves none. [Autopay](#charging-without-the-customer) charges the default, when the customer agreed. `start_payment` charges only the `method` it is given.
- Only the account's own `active` method at its active provider can be charged. Any other is `not_found`. `needs_action` means the customer must fix it at the provider first.
- `removed` is final. The row stays, because old attempts name it.

## Try it with the fake provider

Set `BILLING_ALLOW_FAKE_PROVIDER = True` and `MOJO_SENSITIVE_BODY_PATHS = ["/api/billing"]`. `bin/create_testproject` does this for the test project. This needs an `issuer` and a `group`:

```python
import uuid

from mojo.apps.billing.models import BillingProvider
from mojo.apps.billing.services import accounts, attempts, invoices, keys, methods
from mojo.apps.billing.services.providers import fake

issuer.return_origins = ["https://shop.example.com"]
issuer.set_expected_revision(issuer.revision)
issuer.atomic_save()

made = fake.new_account()                       # account_ref, api_key, webhook_secret, public_key
row = BillingProvider(issuer=issuer, kind="fake", mode="test")
row.atomic_save()
row = keys.set_keys(
    row, api_key=made.api_key, webhook_secret=made.webhook_secret, public_key=made.public_key)

account = accounts.get_account(group=group, issuer=issuer, mode="test", create=True, name="Acme Ltd")
bill = invoices.issue(invoices.create_invoice(
    account, [{"description": "Setup", "quantity": 1, "unit_amount": 5000}]))
attempt = attempts.start_payment(bill, "https://shop.example.com/billing", key=str(uuid.uuid4()))
attempt.status, attempt._redirect_url           # "action_required", and the page to send them to

bank = fake.Sandbox(made.account_ref)           # plays the customer and the bank
bank.complete(attempt.provider_ref, "succeeded")
attempts.sync(attempt).status                   # "succeeded"
invoices.status(bill).status                    # "paid"
```

The page it gives is not a real address, and with `embedded=True` there is a `_form` but no script to show it. `Sandbox` does what the customer or the bank would do:

| `complete(ref, outcome)` | From | What it plays |
|---|---|---|
| `declined` | An open page | A declined card. The page stays open. |
| `submitted` | An open page | A bank debit on its way |
| `succeeded` | An open page, or on its way | Paid |
| `failed` | An open page, or on its way | It can never be paid now |
| `canceled` | An open page | Closed |
| `returned`, `refunded` | Paid | Money back, by the bank or by the business. `amount` for a part. |

- `bank.add_method(methods.customer(account, row).provider_ref, "bank")` saves a method. A card is charged at once. A bank account is `submitted`. With `confirm=True` its bank wants the customer to confirm every charge.
- What a customer paid with is `visa` `4242`. `bank.complete(ref, "submitted", method_kind="bank")` is a bank debit, from `Test Bank` `6789`. With `method_kind="other"` the provider does not say.
- `bank.dispute(ref)` takes a card payment back, and `is_question=True` only asks about it. `bank.settle_dispute(dispute_ref, "won")` ends it. `bank.settle_refund(refund_ref, "failed")` brings a refund back.
- A payment with `transfer=True` waits for `bank.fund(attempt.customer.provider_ref, 5000)`, a bank transfer that arrives. `bank.take_back(customer_ref, 5000)` is one that the bank takes back, and `bank.keep(customer_ref)` moves unused money to the business.
- `bank.pay_out()` pays out what is waiting, and `bank.take_fee(500)` is a fee of its own. `bank.pay_out("waiting")` is a payout on its way, `"not_listed"` one made by hand, and `bank.change_payout(ref, status="paid", contents="ready")` changes one. Then `reconcile.run(row)` is the [daily check](#the-daily-check).
- `bank.fail_next("start_payment", "timeout_after")` makes the next such call time out after it took effect. `timeout_before` is before, and a failure code such as `"declined"` is a refusal.
- `bank.webhook(made.webhook_secret, "payment", attempt.provider_ref)` gives a signed body and its headers, to post to `webhook_path` as JSON.
- Its state is in Redis for a week, so web, job and test processes see the same payments. After that its payments are gone.
- There is no endpoint for any of this. It is Python only.

## Add a provider

1. Write `mojo/apps/billing/services/providers/<name>.py` with a class based on `BillingProviderBase`. Set its `capabilities`.
2. Add one line to `PROVIDERS` in `services/providers/__init__.py`. No migration is needed, because `kind` is checked against that list.
3. Run the [shared checks](#run-the-shared-checks) for it.

Keep the provider's own names, words and error text inside its module. A test checks that no name in `PROVIDERS` appears in a billing field, choice, graph or error code.

`providers.connect(row)` makes the object, with `mode`, `api_key`, `webhook_secret`, `live_enabled` and the stored `account_ref`, for a provider whose answers do not name the account. It is the only way to reach a provider. Every call then goes through `provider.call("<method>", ...)`.

| Capability | Method | Returns |
|---|---|---|
| Required | `check_connection()` | `account_ref` and `mode` of the key |
| Required | `create_customer(reference, name, email)` | The customer's reference. `name` and `email` may be empty. |
| Required | `offers(amount, currency)` | Which of `card`, `bank_debit` and `bank_transfer` can take this much. It asks nobody, so call it directly, without `call`. |
| Required | `get_payment(ref)` | A payment state, or `None`. `ref` is the payment's `ref` or `payment_ref`. |
| Required | `find_payment(reference, customer_ref, since)` | The same, by our `reference`. The other two say where to look: the customer it was started for, and when. |
| Required | `cancel_payment(ref)` | Nothing. Refused when it is too late. Billing reads again either way. |
| Required | `verify_webhook(body, headers)` | `event_ref`, `kind`, `object_kind`, `object_ref`, `account_ref`, `mode` |
| `hosted_payment` | `start_payment(reference, customer_ref, amount, currency, description, return_url, expires_at, methods, guest=False, embedded=False)` | A payment state. `methods` is what the page offers: `card`, `bank_debit` or both. |
| `embedded_form` | `check_public_key(public_key)` | Nothing. Refused when it is not for this `mode`. It asks nobody, so call it directly, without `call`. With this capability `start_payment` can be asked for `embedded=True`: a form for the project's page, with a `form_secret` and no `redirect_url`. |
| `charge_saved_method` | `charge_saved_method(reference, customer_ref, method_ref, amount, currency, description, return_url)` | A payment state |
| `save_method` | `start_save_method(customer_ref, return_url)` | The address of the page |
| `save_method` | `list_methods(customer_ref)` | Rows of `ref`, `kind`, `brand`, `last4`, `exp_month`, `exp_year`, `needs_action` |
| `save_method` | `remove_method(ref)` | Nothing. No error when it is already gone. |
| `refund` | `refund(reference, payment_ref, amount, currency, email)` | Nothing. No error means accepted. `get_payment` says what became of it. |
| `bank_transfer` | `start_transfer(reference, customer_ref, amount, currency, description, guest=False)` | A payment state. It waits with an `instructions_url`, or has `succeeded` when money that this customer sent earlier covers it. |
| `bank_transfer` | `get_transfer_details(ref)` | Where to send a transfer that is waited for: `bank_name`, `account_holder`, `routing_number`, `account_number` and `reference`. What the provider does not say is empty. `None` when it has only the page, or waits no more. |
| `bank_transfer` | `get_funds(customer_ref, currency)` | Money sent by bank transfer: `unused_amount`, which no payment has taken; `reversals`, taken back by the bank after a payment had used it; `kept`, moved to the business unused |
| `bank_transfer` | `charge_funds(reference, customer_ref, amount, currency, description)` | A payment state, paid from that unused money. With less than `amount` it takes nothing: `insufficient_funds`. |
| `transactions` | `list_transactions(since, until)` | What moved the balance: rows with `kind`, `gross`, `fee` and `net` |
| `payouts` | `list_payouts(since)`, `get_payout_items(ref)` | Payouts, and the transactions in one. `contents` is `ready`, `waiting`, or `not_listed` when they can never be read. |

- A method outside `capabilities` is refused with `not_supported` before it is called. The [daily check](#the-daily-check) needs `transactions` and `payouts`.
- The same `reference` never makes a second customer, payment, charge or refund. It returns the first one. A provider may forget a refund's after a day, so look for it in `get_payment(...).refunds` before sending one again.
- `guest=True` means that whoever pays came by a [pay link](access.md#pay-by-link) and is not signed in. The page must not show, use or save a payment method of this customer, and must not show an email. `customer_ref` must then be a customer made only for guests, without a name, an email or a saved method, because a provider can write what a guest types onto it. Take that off before the next guest's page or bank transfer.
- `charge_saved_method` without a `return_url` means the customer is not there. When the bank wants them, return the state `action_required`, not a refusal.
- Raise `ProviderRefused(failure_code)` for a definite no. Raise `ProviderUnavailable()` whenever the outcome is not known, such as a timeout. Raise `WebhookRefused()` for a signature that is wrong or too old. When a read is refused, billing treats it as no answer, because it says nothing about the payment.
- `object_kind` is `payment`, or `methods` or `funds` with the customer as `object_ref`. `funds` means that their bank transfers changed, and billing reads them again. Any other is stored as `ignored`. Report a refund, a dispute and a bank return as `payment`.

`payment_state(...)` in `providers/base.py` builds a payment state:

| Field | Meaning |
|---|---|
| `status` | `action_required`, `submitted`, `succeeded`, `failed` or `canceled`. The last two are final: this object can never take money. A declined card on an open page is `action_required`. |
| `ref`, `reference` | The provider's name for it, and ours. `reference` is empty for a payment billing did not start. |
| `account_ref`, `mode`, `customer_ref`, `amount`, `currency` | Compared with the attempt |
| `method_kind` | `card`, `bank` or `other`. Any other word becomes `other`. |
| `paid_with` | `card`, `bank_debit` or `bank_transfer`, once the customer chose one. Any other word becomes empty. |
| `brand`, `last4` | Of a card or a bank debit: the card's brand or the bank's name, and the last four digits. Leave out what the provider does not say. A `last4` that is not four digits becomes empty. Never pass on more of a card or bank account than this. |
| `payment_ref` | What a refund or a payout names, when it is not `ref` |
| `transaction_ref` | Its row in `list_transactions`, empty while there is none |
| `refunds` | Each refund: `ref`, `reference` (ours, or empty), `amount`, `status`, `failure_code`. A `succeeded` one can still become `failed`. |
| `disputes` | Each dispute, and each bank debit that was taken back (`kind` `return`): `ref`, `amount`, `taken_amount` (gone now, 0 again after a win), `reason`, `status`, `due_at`, `opened_at`, `closed_at` |
| `returned_amount`, `refunded_amount` | Taken back by the bank, and given back by the business. Worked out from those two lists. Never mix them. |
| `instructions_url`, `received_amount` | For a bank transfer that is waited for (`action_required`, without a `redirect_url`): the page that says where to send it, and how much has arrived |
| `failure_code` | One of the codes [above](#what-an-attempts-status-means). Any other word becomes `other`. |
| `redirect_url` | The page to send the customer to, or `None` |
| `form_secret` | What the provider's script needs to show the form of an `embedded` payment. The same each time while the form is open, otherwise empty. |
| `cleared_at` | When the money arrived. Its day in the issuer's time zone is the payment's `received_on`. |

### Run the shared checks

`tests/test_billing/_provider_suite.py` holds what every provider must do. Give it a driver for one test account at the provider:

```python
from testit import helpers as th
from tests.test_billing import _provider_suite as suite


class Driver:
    def __init__(self):
        self.provider = ...                     # your class, with test keys
        self.shown = {"card": ("visa", "4242"), "bank": ("Test Bank", "6789")}
                                                # brand and last4 of its test methods, "" when it never says

    def complete(self, ref, outcome, amount=None): ...
                                                # play the customer or the bank. False when it cannot happen
    def add_method(self, customer, kind, confirm=False): ...
                                                # save a "card" or a "bank", returns its reference.
                                                # With confirm its bank wants the customer every time
    def webhook(self, object_ref, age=0, object_kind="payment"): ...
                                                # a signed webhook, `age` seconds old: body, headers
    def guest_page(self, ref): ...              # True when the page of this payment is one for a guest
    ...                                         # and for refunds, disputes, bank transfers and payouts


@th.django_unit_test("my provider: every shared provider check")
def test_suite(opts):
    for check in suite.CHECKS:
        check(Driver())
```

`outcome` is one from the [table above](#try-it-with-the-fake-provider). A check is skipped when the provider does not have the capability. The top of `_provider_suite.py` lists every method of a driver. `tests/test_billing/fake_provider.py` is the example to copy, and `stripe_adapter.py` the one for a provider with an API of its own. Run one file with `bin/run_tests --agent -t test_billing.fake_provider`.

`tests/test_billing_stripe_sandbox/` holds the checks that only a real Stripe sandbox can answer. They are left out of every normal run, and need the key of a sandbox. The top of the package says how to run them.
