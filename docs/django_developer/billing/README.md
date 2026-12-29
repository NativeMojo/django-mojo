# Billing

One shared billing app for any django-mojo project. `mojo.apps.billing` holds accounts, plans, subscriptions, invoices, discounts, tax, credit notes, payments, online payment and account credit, with numbering, an audit trail and safe retries.

**Built now:** issuers, accounts, monthly and yearly plans with prices that can change on a future day, subscriptions, an hourly [billing run](calls.md#the-billing-run) that makes their invoices, sign-ups that start when the first invoice is paid, [autopay](calls.md#autopay) with the customer's consent, [changes of plan or quantity](calls.md#change-a-plan), a project's own usage lines, draft and issued invoices, [invoices that another system sent](calls.md#an-invoice-that-was-sent-elsewhere), discounts, charges for the next invoice, shipping options, [tax](calls.md#tax) with rates of your own or by Stripe Tax, tax exemptions, credit notes, [updated bills](calls.md#an-updated-bill) for an order that changed after it was paid, payments recorded by staff or an integration, account credit, goodwill, returned payments, write-offs, a second person for large amounts, customer pages where people see and pay their bills, use autopay and end a plan, online payment by card, bank debit and [bank transfer](providers.md#bank-transfers) and saved methods through a [provider](providers.md), on the provider's page or in [a form in the project's own](providers.md#a-payment-form-in-the-projects-page), with limits for each way to pay, disputes, returned payments and [refunds](providers.md#refunds), a [daily check](providers.md#the-daily-check) of the provider's records and what it paid out, [pay links](calls.md#pay-links-and-printed-bills) with invoices and receipts to print, [emails to customers](calls.md#customer-emails), with [reminders](calls.md#reminders) before and after the due date and a [notice before a yearly plan renews](calls.md#yearly-renewals), a [spreadsheet for accounting](accounting.md#the-spreadsheet) of every bill, credit, payment and payout, a queue that sends the same to QuickBooks Online once (test documents only), and events sent to the project's own code.

Online payment and Stripe Tax work with live money, but have been tried in test mode only. Make one small live payment yourself first and refund it: see [the providers](providers.md). [QuickBooks](accounting.md#quickbooks) can be connected for test documents only, and has not been tried with a real company.

**Not built yet:** everything else on these pages, such as income spread over a year. Those parts are a design contract. Each page marks what exists. A build task that needs a different rule changes the contract first.

## Turn it on

New to billing? [Add billing to a project](setup.md) goes from an empty project to the first real payment, with the pages of portal-mojo and the move from an older system. The list below is the server's part only.

1. Add `"mojo.apps.billing"` to `INSTALLED_APPS` and migrate.
2. List its path in `MOJO_SENSITIVE_BODY_PATHS`, for example `["/api/billing"]`. Without it, a failed request keeps its body in an incident, and no provider can be added. Billing warns at startup when it is missing.
3. Name the five staff permissions in `MEMBER_PERMS_PROTECTION` and `APIKEY_PERMS_PROTECTION`, and `groups`, `manage_groups`, `users` and `manage_users` in the second one too. Billing takes no live money before that, also after an update of a project that has live accounts. An account is live unless you make it with `mode="test"`. See [Who can grant them](access.md#who-can-grant-them).
4. Check which people and keys already hold one of the five, and which keys hold one of the other four. The settings take nothing away. `view_billing` opens the staff records, including internal notes. Give customers `view_account_billing` instead.
5. Create an issuer, the company that sends the invoices, with `POST /api/billing/issuer`.
6. If large amounts need a second person, set the issuer's `second_approval_amount` and give `approve_money` to whoever may approve. An integration that asks for such amounts needs an API key that acts as a person. See [Second approval](access.md#second-approval).
7. If customers pay online, add a [provider](providers.md#turn-it-on).
8. For [pay links](calls.md#pay-links-and-printed-bills) and printing, set `BASE_URL` to the public address of this server, and the issuer's `logo_url`, `brand_color` and `footer` as you like.
9. To email customers their bills, also set up a mailbox that can send and `BILLING_EMAIL_ENABLED = True`. See [Turn on email](#turn-on-email).
10. If the business must collect tax, [turn on tax](#turn-on-tax) before the first invoice. Until then no tax is added to any bill.
11. For subscriptions, make sure jobs and scheduled tasks run. Set the issuer's `auto_issue_days`, or staff must issue every invoice. To let customers end a plan themselves, set `customer_can_cancel` and give them `change_account_plan`. To let them change it, set `customer_can_change`, and `customer_can_choose` on the plans they may move to.

### Turn on email

Billing sends nothing until you do this:

1. Set `BASE_URL`, and check that `MOJO_SENSITIVE_BODY_PATHS` covers the billing path. The emails link to the bill.
2. Set up a mailbox that can send, as in [Email](../email/README.md) and [Admin email](../aws/admin_email.md). Billing sends from the one with the issuer's `email`, or else from the default one.
3. Set `BILLING_EMAIL_ENABLED = True` in the settings file of every process.

4. Look at three fields of the issuer. `reminder_days` says when customers are [reminded](calls.md#reminders) of an unpaid bill, and an empty list never. `renewal_notice_days` says how long before a [yearly renewal](calls.md#yearly-renewals) they are told. `customer_url` is your page where they see their subscriptions. It is a button in the emails about a change of plan, and in the notice of a renewal when `customer_can_cancel` is on.

From then on each new invoice, payment, failed payment and refund is emailed, and so are reminders, notices of a renewal and changes of plan that wait for their day. Nothing from before is, except that an unpaid bill is reminded of on its next day. A bill that was issued by a version without reminders has no such day. To remind of one, use the action `send`. What is sent, and when it is not, is in [Customer emails](calls.md#customer-emails).

**While email is off** nobody hears of a yearly renewal, so [autopay](calls.md#autopay) does not charge one before the customer says OK. Listen for `subscription.renewal_notice` and tell them yourself, or empty `renewal_notice_days`.

### Turn on tax

Billing adds no tax until the issuer has a `tax_provider`. It does not say where a business must register, and it files no returns. How it works is in [Tax](calls.md#tax). All fields below are on the issuer, and need `configure_billing`.

**With rates of your own.** This fits a business that collects in a few places and knows its rates.

1. Type the rates into [`tax_rates`](records.md#who-is-billing-and-who-pays), one row for each place. Give what is taxed in another way its own `category`.
2. Set `tax_provider` to `fixed`.

**With Stripe Tax.** Stripe knows the rates and gets a record of every sale, for its tax reports.

1. At Stripe, enter the head office and every registration. Where there is no registration, no tax is collected.
2. Add a [provider](providers.md#add-the-row-and-its-keys) of the kind `stripe` with its key. It also works for a business that is paid another way: switch the row off, and it is used for tax only.
3. Set `default_tax_category` to one of [Stripe's tax codes](https://docs.stripe.com/tax/tax-codes). Give a plan, a shipping option or a line its own `tax_category` where it is something else.
4. Set `ships_from` when goods leave from another place than the head office.
5. Set `tax_provider` to `stripe`.

Stripe charges for recorded sales, and an invoice can be two of them. Look at its prices first.

Do not use it for accounts in ISK or UGX. Stripe reads those amounts in hundredths, so its tax reports would show each sale 100 times too small.

**For both:**

1. Make sure customers have an address, with codes for `country` and `region`. A draft without a usable one is held.
2. Put the business's own tax numbers in `tax_ids`. They are printed on every bill.
3. Preview an invoice for a customer in each place where the business collects tax, and check the figures. Then look at the invoices with a `tax_warning`: those customers are in a place where the business is not registered. After you register there, use the action `calculate_tax` on their drafts.
4. Add the [exemptions](access.md#tax) of customers who have a certificate, and confirm the tax numbers of business customers in other countries.
5. Make sure jobs and scheduled tasks run. They ask again after an outage and report the sales.

Drafts that exist get the tax when they are issued. Issued invoices do not change.

## Use it

```python
import uuid

from mojo.apps.billing.services import accounts, invoices, payments

account = accounts.get_account(group=group, create=True, name="Acme Ltd", email="ap@example.com")
invoice = invoices.create_invoice(
    account, [{"description": "Setup", "quantity": 1, "unit_amount": 50000}], reference="ORDER-7")
invoice = invoices.issue(invoice)

payments.record_payment(
    account, 50000, "check", "2026-12-01", key=str(uuid.uuid4()), invoices=[{"invoice": invoice.pk}])

status = invoices.status(invoice)
if status.mode == "live" and status.funds_cleared:
    ...                                         # ship the goods. Ask again right before they leave
```

A test invoice is paid with test money, so always check `mode` too. Money can go back at any time, so never store that answer. When to ask, and why it can be no, is in [Has it been paid?](calls.md#has-it-been-paid).

Amounts are whole numbers in the currency's smallest unit: `50000` is 500.00 US dollars, and 50,000 yen, because yen has no smaller unit. See [Money and currency](records.md#money-and-currency). Discounts, shipping, credit notes and the rest have their own [examples](calls.md#examples).

To bill every month, start a plan. The invoices then make themselves:

```python
from mojo.apps.billing.services import subscriptions

subscriptions.subscribe(account, "kiosk", reference="K-1042")
```

See [the example with the plan and its prices](calls.md#examples), and [a sign-up](calls.md#a-sign-up) that is paid first.

To act when something happens, listen for it. This goes in your own `AppConfig.ready`:

```python
from mojo.apps import billing

billing.on("invoice.paid", start_the_job)       # called with the BillingEvent, in a job
billing.on("subscription.started", turn_service_on)
billing.on("subscription.ended", turn_service_off)
```

A test account sends the same events, so check `event.account.mode == "live"` before you turn anything on.

See [Events for projects](calls.md#events-for-projects).

| Page | What it settles |
|---|---|
| [setup.md](setup.md) | Start here: every step from installing to going live, on the server and in the portal |
| [pricing.md](pricing.md) | Order of calculation, rounding, discounts, shipping, tax, part periods, plan changes, worked examples |
| [records.md](records.md) | Every record and field, and payment and invoice states |
| [calls.md](calls.md) | Python calls with examples, sign-ups, your own lines, tax, the billing run, autopay, pay links and printed bills, customer emails, events for projects, settings, then the later calls |
| [providers.md](providers.md) | Online payment: which way to pay, bank transfers, money that a bank takes back, refunds, setup, Stripe, keys, webhooks, what each attempt status means, the daily check, incidents, charging without the customer, saved methods, the fake provider, adding a provider |
| [access.md](access.md) | Who can see and do what, second approval, parent and child groups, security rules |
| [accounting.md](accounting.md) | What goes to accounting, the spreadsheet, accounting codes, connections and how a document is sent once, then QuickBooks, annual income, and the defaults a business can change |
| [REST API](../../web_developer/billing/README.md) | Endpoints and the fields customers see |

## Boundaries

- One installation bills for one business or for several `IssuerProfile` rows run by the same staff. Businesses with separate staff use separate installations.
- Billing knows accounts, prices, invoices and money. It does not know about kiosks, identity checks or workspaces. The project passes a `reference` and frozen `detail`.
- Billing never suspends service. The project decides, by calling `invoices.status()` or by listening for [events](calls.md#events-for-projects).
- Catalog, cart, stock, carriers and fulfillment belong to a later, optional Store app.
- Billing works out tax and keeps why there is none. It does not decide where a business must register, file returns, or check that a certificate is genuine.
- A payment processor contract held by a customer of the project, such as a gaming operator's own processor, is outside this app.
