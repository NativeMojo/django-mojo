# Billing (design contract, not built yet)

One shared billing app for any django-mojo project: one-time purchases, monthly and annual plans, invoices, receipts, discounts, shipping choices, tax, saved payment methods and accounting sync. Stripe is the first provider. Others fit behind the same interface.

**Nothing on these pages exists in the code yet.** They fix the rules that the server, portal-mojo pages and adopting projects all build from. A build task that needs a different rule changes this contract first.

| Page | What it settles |
|---|---|
| [pricing.md](pricing.md) | Order of calculation, rounding, plan changes, worked examples |
| [records.md](records.md) | Every record and field, and payment and invoice states |
| [calls.md](calls.md) | Python calls, provider interface, events, daily run, settings |
| [access.md](access.md) | Who can see and do what, parent and child groups, security rules |
| [accounting.md](accounting.md) | QuickBooks sync, annual income, open questions with safe defaults |
| [REST API](../../web_developer/billing/README.md) | Endpoints and the fields customers see |

## Boundaries

- One installation bills for one business or for several `IssuerProfile` rows run by the same staff. Businesses with separate staff use separate installations.
- Billing knows accounts, prices, invoices and money. It does not know about kiosks, identity checks or workspaces. The project passes a `reference` and frozen `detail`, and listens for events.
- Billing never suspends service. It sends an event and the project decides.
- Catalog, cart, stock, carriers and fulfillment belong to a later, optional Store app.
- A payment processor contract held by a customer of the project, such as a gaming operator's own processor, is outside this app.
