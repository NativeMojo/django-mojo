# Add billing to a project

From nothing to the first real payment, on the server and in the portal. Each step links to the page with the details. To know what billing can do first, read [Billing](README.md).

You need django-mojo 1.47.0 or later, and portal-mojo 0.2.35 or later for the pages.

| Part | Where | You are done when |
|---|---|---|
| [1. Decide](#1-decide) | With the business | The table is filled in |
| [2. Install](#2-install) | Server | The server starts without a billing warning |
| [3. Set up the company](#3-set-up-the-company) | Server | A test bill can be issued |
| [4. Take test payments](#4-take-test-payments) | Server and Stripe | A test card pays a bill |
| [5. Add the pages](#5-add-the-pages) | Portal | A customer pays a test bill in your portal |
| [6. Connect your product](#6-connect-your-product) | Server | A paid bill turns service on |
| [7. Move from the old billing](#7-move-from-the-old-billing) | Server | Nobody is billed twice. Skip it for a new business. |
| [8. Go live](#8-go-live) | All | One small real payment came in and was refunded |

## 1. Decide

Every project answers these for itself. All of them can be changed later, for new bills. The defaults are on the company's record, the [issuer](records.md#who-is-billing-and-who-pays).

| Question | Field | Default |
|---|---|---|
| Legal name, address and email on the bills | `legal_name`, `address`, `email` | |
| Which day it is, for billing dates | `timezone` | `UTC` |
| Days to pay | `terms_days` | 30 |
| Do bills go out by themselves, and after how many days | `auto_issue_days` | Empty: staff send each one |
| Largest bill by card or bank debit | `card_max_amount`, `bank_debit_max_amount` | No limit |
| Smallest bill by bank transfer | `bank_transfer_min_amount` | Empty: no bank transfers |
| May customers end or change a plan themselves | `customer_can_cancel`, `customer_can_change` | No |
| When to remind of an unpaid bill, in days from the due date | `reminder_days` | -3, 0, 7, 14, 30 |
| From which amount a second person must approve | `second_approval_amount` | Empty: never |
| Who works out sales tax | `tax_provider` | Empty: no tax is added |

An unpaid bill never stops service by itself. If it should, that is your own code in [step 6](#6-connect-your-product).

## 2. Install

In the settings file:

```python
INSTALLED_APPS = [
    # what you have
    "mojo.apps.billing",
]
BASE_URL = "https://api.example.com"            # the public address of this server
MOJO_SENSITIVE_BODY_PATHS = ["/api/billing"]    # keeps keys and payment details out of logs

BILLING_STAFF = ("view_billing", "manage_billing", "record_payments", "refund_payments", "approve_money")
MEMBER_PERMS_PROTECTION = {name: "sys.manage_users" for name in BILLING_STAFF}
APIKEY_PERMS_PROTECTION = {
    **MEMBER_PERMS_PROTECTION,
    **{name: "sys.manage_users" for name in ("groups", "manage_groups", "users", "manage_users")},
}
```

Add to these settings when the project already has them. Do not replace what is there. Then:

1. Run the migrations.
2. Make sure the job engine and its schedule run. Bills, autopay, webhooks and emails need both.
3. Look who already holds one of the staff permissions. The settings take nothing away. See [Who can grant them](access.md#who-can-grant-them).
4. Give your own staff what they need. `configure_billing`, held globally, is for whoever does the setup.

**On every copy of a live database**, such as staging or a developer's own, also set `BILLING_LIVE_ENABLED = False`. The copy holds the live keys, so without it autopay there charges real customers.

## 3. Set up the company

In the staff pages this is Setup → Companies, or `POST /api/billing/issuer`. A project that wants to repeat it on each server can put it in a management command:

```python
from mojo.apps.billing.models import IssuerProfile, Plan
from mojo.apps.billing.services import plans

issuer = IssuerProfile(
    slug="main", legal_name="Example Inc.", email="billing@example.com", timezone="America/New_York",
    address={"line1": "1 Main St", "city": "Oakland", "region": "CA", "postal_code": "94607", "country": "US"},
    terms_days=14, return_origins=["https://app.example.com"])
issuer.atomic_save()

plan = Plan(issuer=issuer, slug="pro", name="Pro", interval="month", calendar_month=True)
plan.atomic_save()
plans.add_price(plan, "USD", 4900, "2026-01-01")
```

- `return_origins` is where customers come back to after paying. Without it nobody can pay online.
- Amounts are in cents. `4900` is $49.00.
- The date is the first day the price counts. No plan can start before its first price, so take a day that has come.
- `calendar_month` bills everybody on the 1st. Without it, each customer is billed on the day of the month they started.
- If the business collects sales tax, [turn on tax](README.md#turn-on-tax) now, before the first bill.

Then make an account for a customer, with `mode="test"`, and issue a first bill. `group` is the customer's group. For a customer who is one person, send `user` instead.

```python
from mojo.apps.billing.services import accounts, invoices

account = accounts.get_account(
    group=group, issuer=issuer, mode="test", create=True, name="Acme Ltd", email="ap@example.com")
bill = invoices.issue(invoices.create_invoice(
    account, [{"description": "Setup", "quantity": 1, "unit_amount": 5000}]))
```

**An account is live unless you say `mode="test"`.** A test account and a live one of the same customer are two accounts. Test money never pays a live bill.

## 4. Take test payments

1. **In your own tests**, use the [fake provider](providers.md#try-it-with-the-fake-provider). It needs no account anywhere.
2. **At Stripe**, open the business's own account and use test mode. Never share one Stripe account between two businesses. [Set up Stripe](providers.md#set-up-stripe) says what to switch on.
3. **Add the provider**, `stripe` and `test`, at Setup → Providers. Its record shows the address for Stripe's webhooks.
4. **Enter that address at Stripe**, and copy the signing secret that Stripe gives you.
5. **Set the keys**: the secret key and the signing secret. The publishable key is optional. With it customers pay inside your portal, without it on Stripe's page.
6. **Pay the bill** of step 3 with a [Stripe test card](https://docs.stripe.com/testing), then refund it.

On your own computer Stripe cannot reach the server. Its command-line tool passes the webhooks on:

```bash
stripe listen --all-snapshot --forward-to http://127.0.0.1:9009/api/billing/webhook/<provider uuid>
```

Use the port of your own server. The tool prints a signing secret of its own, so set that one while you use it.

Keys never go in the settings file, the repository or a chat. They are typed in the Setup page and stored encrypted.

## 5. Add the pages

The pages are ready-made in portal-mojo. The guides below are in its package, under `docs/`, and in [its repository](https://github.com/NativeMojo/portal-mojo/tree/main/packages/portal-mojo/docs).

**For customers**: what they owe, bills and receipts, paying, saved cards, automatic payment and plans.

```tsx
import { BillingPages } from 'portal-mojo/billing';

{ path: 'billing/*', element: <BillingPages basePath="/billing" /> }
```

`billing-pages.md` lists what the portal must have for it. Two are easy to miss: `setFreshAuthHandler`, and the content policy for Stripe's form.

**For staff**: bills, customers, payments, refunds, plans, follow-up, accounting and Setup.

```tsx
import { ADMIN_SECTIONS } from 'portal-mojo/admin/registry';
import { adminSectionRoutes, adminSectionsMenu } from 'portal-mojo/admin/core';
import { BILLING_ADMIN_SECTION } from 'portal-mojo/admin/billing';

const sections = [...ADMIN_SECTIONS, BILLING_ADMIN_SECTION];
const routes = adminSectionRoutes(sections, { mount: '/system' });
const menu = adminSectionsMenu(sections, { mount: '/system', grouped: true });
```

`admin-billing.md` has the rest, and how to give the pages to one business only.

**Keep a way into Setup.** Only `BILLING_ADMIN_SECTION` has it. `billingPortalPages`, the pages for one business, leaves it out. A project with only those has no screen for the company's details or the live keys, and needs the REST API for them.

**Who sees what.** Customers get these on their own group, never `view_billing`, which shows staff notes:

| Permission | Lets a customer |
|---|---|
| `view_account_billing` | See and print bills |
| `pay_account_billing` | Pay, save cards, turn on automatic payment |
| `change_account_plan` | End or change a plan, when the business allows it |

A project that needs its own pages uses the hooks in `billing.md`, or the [REST API](../../web_developer/billing/README.md). MojoWare does that for its orders and kiosk packages.

## 6. Connect your product

Billing knows accounts, prices and money. Your code says what was bought, and what to do when it is paid.

**Something sold once.** Create and issue a bill as in step 3, with your order's number as `reference`. Ask right before you ship:

```python
status = invoices.status(bill)
if status.mode == "live" and status.funds_cleared:
    ...                                         # ship
```

Never store that answer. A bank can take money back. See [Has it been paid?](calls.md#has-it-been-paid).

**A plan.** Start it, and billing makes each bill:

```python
from mojo.apps.billing.services import subscriptions

subscriptions.subscribe(account, "pro", reference="TEAM-42")                # billed by your terms
subscriptions.subscribe(account, "pro", reference="TEAM-43", pay_first=True)    # starts when it is paid
```

`reference` is how you find your own record again.

**Use on top of a plan**, such as checks or credits: [your own lines](calls.md#your-own-lines) for what is counted each period, or `pending.add_pending` for a single charge.

**When something happens**, in your own `AppConfig.ready`:

```python
from mojo.apps import billing

billing.on("subscription.started", turn_service_on)
billing.on("subscription.ended", turn_service_off)
billing.on("invoice.final_notice", tell_staff)  # the last reminder went out and it is not paid
```

- A handler can run twice, and events can arrive in any order. Read the record as it is now, and make it safe to repeat.
- Check `event.account.mode == "live"` first. Test accounts send the same events.

**Emails.** Billing sends none until you [turn them on](README.md#turn-on-email). Either billing or your project emails about bills, never both.

## 7. Move from the old billing

Do this for a business that bills customers today. Old payments, paid bills and saved cards stay in the old system. Only an unpaid bill can be [brought over](calls.md#an-invoice-that-was-sent-elsewhere), one at a time.

**The rule: each period is billed by one system only.** Choose one day for the switch. The old system bills every period that starts before it, and the new one every period from it on.

1. **Block the old system** from billing a period that starts on or after that day. Do it in code, not by agreement.
2. **Make the live accounts**, with the full address and billing email of each customer. A draft without a usable address is held when tax is on.
3. **Start each plan on the first day the old system did not bill**:

   ```python
   subscriptions.subscribe(
       account, "pro", starts_on="2027-02-01", reference="TEAM-42", key=key_for_this_customer)
   ```

   - `key` is a UUID that you keep or work out for each customer, for example with `uuid.uuid5`. Then the command can run again without a second plan.
   - A customer with a price of their own gets `custom_unit_amount`.
   - Without `calendar_month`, `starts_on` also sets the day of the month they are billed.
   - `subscription.started` arrives on that day, for customers who have service already. Your handler must not set them up again.
4. **Compare both systems**, customer by customer: who is billed, for what, and how much. Do not go on while one differs without a reason. `recurring.upcoming(account)` gives the date and the estimate of the next bill.
5. **Leave `auto_issue_days` empty** for the first bills. Staff check them and send them by hand. Then set it.
6. **Collect old unpaid bills in one system only.** Either leave them in the old one, or [import](calls.md#an-invoice-that-was-sent-elsewhere) those on which nothing was paid yet. For each one you import, switch off online payment and reminders in the old system first, so that nobody pays it twice. From then on record its payments in billing. Billing sends no reminder of it, so it is never in Follow-up: look for late ones in the list of invoices. Keep the old system readable: it is the record of everything before the switch.
7. **Ask customers to save a card again** and to turn on automatic payment. Nobody else can agree for them.

Write the way back before you start. Until the first bill is sent, ending the new plans and unblocking the old system is enough. After that, let the old system take over from a later period, never from one that was billed.

MojoWare's `switch_monthly_billing` command is a worked example, with `prepare`, `compare`, `automatic`, `check` and `undo`.

## 8. Go live

Online payment has been tried in Stripe's test mode only, so the small real payment below matters.

**Before real money**

- [ ] A card, a bank debit, a refund and a declined card were tried in your own portal, in test mode, on a phone too
- [ ] The job engine and its schedule run on the live server
- [ ] `BASE_URL` is the public https address, and a pay link opens from outside
- [ ] Both permission settings of [step 2](#2-install) are on the live server
- [ ] `BILLING_LIVE_ENABLED = False` is set on every copy of the live database
- [ ] The company's address, email, terms and reminders are right
- [ ] Tax: Stripe has every registration, or your rates are entered, and a test bill for each place is right
- [ ] Somebody is named to look at failed payments, disputes and Follow-up in the staff pages
- [ ] The words of automatic payment and of the renewal notice were read by whoever is responsible for them

**Turn it on**

1. At Stripe, do [the setup](providers.md#set-up-stripe) again in live mode. Test settings are not copied.
2. Add a second provider, `stripe` and `live`, with its own webhook address and signing secret. **From the moment it has its keys, real money can move.** There is no other switch.
3. Send a small real bill to yourself. Pay it, see that it shows as paid, and refund it.
4. Check that Stripe's webhooks arrived: the provider's events should be `done` or `ignored`.
5. Send the first real bills. Look at Follow-up every day in the first weeks.

**To stop.** Set `BILLING_LIVE_ENABLED = False` and restart every process. No new payment, charge or refund starts. What was started before is still read, and bills and records stay.

## Which version this describes

django-mojo 1.47.0 and portal-mojo 0.2.35. MojoWare is the first project that uses it. Not built yet: QuickBooks.
