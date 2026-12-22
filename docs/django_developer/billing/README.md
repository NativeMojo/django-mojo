# Billing

One shared billing app for any django-mojo project. `mojo.apps.billing` holds accounts, invoices, discounts, credit notes, payments and account credit, with numbering, an audit trail and safe retries.

**Built now:** issuers, accounts, draft and issued invoices, discounts, charges for the next invoice, shipping options, credit notes, payments recorded by staff or an integration, account credit, goodwill, returned payments, write-offs, a second person for large amounts, and read-only customer pages.

**Not built yet:** everything else on these pages, such as plans, tax, card and bank payments through a provider, refunds, events sent to the project, email and accounting sync. Those parts are a design contract. Each page marks what exists. A build task that needs a different rule changes the contract first.

## Turn it on

1. Add `"mojo.apps.billing"` to `INSTALLED_APPS` and migrate.
2. List its path in `MOJO_SENSITIVE_BODY_PATHS`, for example `["/api/billing"]`. Without it, a failed request keeps its body in an incident. Billing warns at startup when it is missing.
3. Decide who may grant the billing permissions. See [Who can grant them](access.md#who-can-grant-them).
4. Check who already holds `view_billing`. It opens the staff records, including internal notes. Give customers `view_account_billing` instead.
5. Create an issuer, the company that sends the invoices, with `POST /api/billing/issuer`.
6. If large amounts need a second person, set the issuer's `second_approval_amount` and give `approve_money` to whoever may approve. See [Second approval](access.md#second-approval).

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
    ...                                         # ship the goods
```

Amounts are whole numbers in the currency's smallest unit: `50000` is 500.00 US dollars, and 50,000 yen, because yen has no smaller unit. See [Money and currency](records.md#money-and-currency). Discounts, shipping, credit notes and the rest have their own [examples](calls.md#examples).

| Page | What it settles |
|---|---|
| [pricing.md](pricing.md) | Order of calculation, rounding, discounts, shipping, plan changes, worked examples |
| [records.md](records.md) | Every record and field, and payment and invoice states |
| [calls.md](calls.md) | Python calls with examples, then the later provider interface, events, daily run and settings |
| [access.md](access.md) | Who can see and do what, second approval, parent and child groups, security rules |
| [accounting.md](accounting.md) | QuickBooks sync, annual income, open questions with safe defaults |
| [REST API](../../web_developer/billing/README.md) | Endpoints and the fields customers see |

## Boundaries

- One installation bills for one business or for several `IssuerProfile` rows run by the same staff. Businesses with separate staff use separate installations.
- Billing knows accounts, prices, invoices and money. It does not know about kiosks, identity checks or workspaces. The project passes a `reference` and frozen `detail`.
- Billing never suspends service. The project decides, today by calling `invoices.status()`. Later, #14831, billing also sends it events.
- Catalog, cart, stock, carriers and fulfillment belong to a later, optional Store app.
- A payment processor contract held by a customer of the project, such as a gaming operator's own processor, is outside this app.
