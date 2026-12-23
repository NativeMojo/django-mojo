# Billing

One shared billing app for any django-mojo project. `mojo.apps.billing` holds accounts, plans, subscriptions, invoices, discounts, credit notes, payments, online payment and account credit, with numbering, an audit trail and safe retries.

**Built now:** issuers, accounts, monthly and yearly plans with prices that can change on a future day, subscriptions, an hourly [billing run](calls.md#the-billing-run) that makes their invoices, sign-ups that start when the first invoice is paid, [autopay](calls.md#autopay) with the customer's consent, a project's own usage lines, draft and issued invoices, discounts, charges for the next invoice, shipping options, credit notes, payments recorded by staff or an integration, account credit, goodwill, returned payments, write-offs, a second person for large amounts, customer pages where people see and pay their bills, use autopay and end a plan, online payment by card, bank debit and [bank transfer](providers.md#bank-transfers) and saved methods through a [provider](providers.md), with limits for each way to pay, disputes, returned payments and [refunds](providers.md#refunds), a [daily check](providers.md#the-daily-check) of the provider's records and what it paid out, [pay links](calls.md#pay-links-and-printed-bills) with invoices and receipts to print, [emails to customers](calls.md#customer-emails), a [spreadsheet for accounting](accounting.md#the-spreadsheet) of every bill, credit, payment and payout, a queue that sends the same to an accounting system once, and events sent to the project's own code.

Online payment has been tried in test mode only. Do not use it with live money yet: see [the providers](providers.md). The only accounting system is a fake one.

**Not built yet:** everything else on these pages, such as tax, changing a plan or its quantity, reminders and QuickBooks. Those parts are a design contract. Each page marks what exists. A build task that needs a different rule changes the contract first.

## Turn it on

1. Add `"mojo.apps.billing"` to `INSTALLED_APPS` and migrate.
2. List its path in `MOJO_SENSITIVE_BODY_PATHS`, for example `["/api/billing"]`. Without it, a failed request keeps its body in an incident, and no provider can be added. Billing warns at startup when it is missing.
3. Decide who may grant the billing permissions. See [Who can grant them](access.md#who-can-grant-them).
4. Check who already holds `view_billing`. It opens the staff records, including internal notes. Give customers `view_account_billing` instead.
5. Create an issuer, the company that sends the invoices, with `POST /api/billing/issuer`.
6. If large amounts need a second person, set the issuer's `second_approval_amount` and give `approve_money` to whoever may approve. See [Second approval](access.md#second-approval).
7. If customers pay online, add a [provider](providers.md#turn-it-on).
8. For [pay links](calls.md#pay-links-and-printed-bills) and printing, set `BASE_URL` to the public address of this server, and the issuer's `logo_url`, `brand_color` and `footer` as you like.
9. To email customers their bills, also set up a mailbox that can send and `BILLING_EMAIL_ENABLED = True`. See [Turn on email](#turn-on-email).
10. For subscriptions, make sure jobs and scheduled tasks run. Set the issuer's `auto_issue_days`, or staff must issue every invoice. To let customers end a plan themselves, set `customer_can_cancel` and give them `change_account_plan`.

### Turn on email

Billing sends nothing until you do this:

1. Set `BASE_URL`, and check that `MOJO_SENSITIVE_BODY_PATHS` covers the billing path. The emails link to the bill.
2. Set up a mailbox that can send, as in [Email](../email/README.md) and [Admin email](../aws/admin_email.md). Billing sends from the one with the issuer's `email`, or else from the default one.
3. Set `BILLING_EMAIL_ENABLED = True` in the settings file of every process.

From then on each new invoice, payment, failed payment and refund is emailed. Nothing from before is. What is sent, and when it is not, is in [Customer emails](calls.md#customer-emails).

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

if invoices.status(invoice).funds_cleared:
    ...                                         # ship the goods. Ask again right before they leave
```

Money can go back at any time, so never store that answer. When to ask, and why it can be no, is in [Has it been paid?](calls.md#has-it-been-paid).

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

See [Events for projects](calls.md#events-for-projects).

| Page | What it settles |
|---|---|
| [pricing.md](pricing.md) | Order of calculation, rounding, discounts, shipping, part periods, plan changes, worked examples |
| [records.md](records.md) | Every record and field, and payment and invoice states |
| [calls.md](calls.md) | Python calls with examples, sign-ups, your own lines, the billing run, autopay, pay links and printed bills, customer emails, events for projects, settings, then the later calls |
| [providers.md](providers.md) | Online payment: which way to pay, bank transfers, money that a bank takes back, refunds, setup, Stripe, keys, webhooks, what each attempt status means, the daily check, incidents, charging without the customer, saved methods, the fake provider, adding a provider |
| [access.md](access.md) | Who can see and do what, second approval, parent and child groups, security rules |
| [accounting.md](accounting.md) | What goes to accounting, the spreadsheet, accounting codes, connections and how a document is sent once, then QuickBooks, annual income, and the defaults a business can change |
| [REST API](../../web_developer/billing/README.md) | Endpoints and the fields customers see |

## Boundaries

- One installation bills for one business or for several `IssuerProfile` rows run by the same staff. Businesses with separate staff use separate installations.
- Billing knows accounts, prices, invoices and money. It does not know about kiosks, identity checks or workspaces. The project passes a `reference` and frozen `detail`.
- Billing never suspends service. The project decides, by calling `invoices.status()` or by listening for [events](calls.md#events-for-projects).
- Catalog, cart, stock, carriers and fulfillment belong to a later, optional Store app.
- A payment processor contract held by a customer of the project, such as a gaming operator's own processor, is outside this app.
