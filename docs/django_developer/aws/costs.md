# AWS costs — this month, last month, and a statement for every month before

`mojo/apps/aws/services/costs.py` reads what this installation's AWS account
costs once a day and saves the answer. Every finished month is also saved as a
statement and kept for good. The API and the Admin page serve only what is
saved.

**Off by default, because it costs money.** AWS charges
[$0.01 for each Cost Explorer request](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/pricing/),
and each page of a result is a request. A normal day makes two, about 60¢ a
month. The past year's statements cost about two cents more, once, for an account
at least a year old. See [Monthly statements](#monthly-statements).

## Turning it on

1. Cost Explorer must have been opened once in the AWS console, by someone who
   may. It can't be switched on through the API, and django-mojo never tries.
   AWS needs [about 24 hours](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-enable.html)
   before it has data.
2. Give the installation's AWS identity these two permissions. Neither can be
   narrowed to a resource here.

   ```json
   {
     "Effect": "Allow",
     "Action": ["ce:GetCostAndUsage", "ce:GetCostForecast"],
     "Resource": "*"
   }
   ```

   A member account of an organization also needs its management account to
   [allow member access to Cost Explorer](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-access.html).
3. Set `AWS_COSTS_ENABLED = True` (file-only). The first read happens at the
   next 14:40 server time. Put any note on its own line: text after the value
   makes it unreadable, and an unreadable value counts as off.

Turn it on in **one** installation per AWS account. Each installation that reads
an account pays for its own requests.

To read once by hand, for about three cents with the past year's statements:

```bash
python manage.py shell -c "from mojo.apps.aws.services import costs; costs.read_costs(); costs.read_history(force=True)"
```

## What the figures mean

| Figure | Meaning |
|---|---|
| `cost` | Unblended cost **before credits and refunds**. The [AWS billing home page](https://docs.aws.amazon.com/cost-management/latest/userguide/view-billing-dashboard.html) excludes both too, so the two can be compared. Discounts and tax are included; tax is its own service row. |
| `credits` | The `Credit` and `Refund` record types together, normally negative. `cost + credits` is the net. |
| `projected` | This month's `cost` plus AWS's forecast from today to the end of the month, with credits and refunds left out of both. |

- **An unknown amount is `None`, never 0.** A month AWS returned nothing for has
  no known cost.
- **AWS runs behind.** It refreshes cost data at least once a day and some of it
  later than that, so yesterday is often incomplete and the projection is
  usually a little low.
- **An organization's management account includes its member accounts.** That is
  the bill it pays. Never add a member's costs on top of its payer's.
- A month stays `estimated` until AWS says it is final. `through` is the last day
  a month's number covers.
- A service that charged exactly nothing is left out of `services`.

## Monthly statements

`AWSCostMonth` holds one row per account and finished month: `cost`, `credits`,
`currency`, `through`, `estimated` and `services`. Nothing deletes these rows, so
the history grows past what AWS offers.

- **Last month comes from the daily read**, at no extra cost. Its statement
  appears on the 1st and is refreshed every day until the month after ends.
- **Older months come from a history read**, one request for the 12 months before
  last month. AWS offers
  [this month and the 13 before it](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-what-is.html),
  so statements start about a year before reading is turned on.
- **A history read happens twice, at least a week apart**, right after a good daily read.
  AWS needs [a few days](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-enable.html)
  to prepare older months, so a first answer can be short without saying so. A
  statement can therefore change at the second read.
- **After that it asks again only while a month is missing or not final**, at most
  once a week. Months older than the first one ever saved don't count as missing.
  A month with truly no cost can't be told from a missing one, so it is asked for
  weekly until AWS no longer offers it, at most about 50¢. A new account is asked
  weekly until its first finished month is older than last month.
- **After those two, a history read never changes a final statement.** The daily
  read still does while it is last month, so it always equals the costs page.
- A month AWS has no number for gets no row. It is never saved as zero, and a
  failed or empty answer never touches a saved statement.
- `estimated` is false once AWS says the month is final. AWS doesn't document
  when that happens.
- A statement is made from cost data. **AWS's own invoice stays the bill** and can
  differ slightly.

If the installation moves to another AWS account, the API shows the new account's
statements. The old account's rows stay in the table.

## The pieces

| Piece | Job |
|---|---|
| `costs.fetch_costs()` | Asks AWS and returns a plain dict. Never touches the database and never raises for an AWS failure. |
| `costs.fetch_history()` | The same for the 12 months before last month, without a projection. |
| `costs.read_costs()` | Calls `fetch_costs` for this installation's account, saves an `AWSCostRead` row, and saves last month's statement. |
| `costs.read_history()` | Calls `fetch_history` when that is due, and saves the statements. Returns None when nothing was due. `force=True` asks anyway. |
| `costs.summary()`, `costs.statement(month)` | Build the API answers from saved rows. Make no AWS call. |
| `cronjobs.check_costs` | Daily at 14:40 server time. Publishes `asyncjobs.read_costs` on `cleanup` with `max_retries=0` and the UTC day as its idempotency key, so one day is paid for once. |
| `GET /api/aws/costs`, `GET /api/aws/costs/statements/<month>` | Serve `summary()` and `statement()`. Global `manage_aws` only. See the [web contract](../../web_developer/aws/costs.md). |

`AWSCostRead` keeps one row per attempt, failed ones included, so summing its
`requests` gives what was spent asking. Its `kind` is `daily` or `history`. A
failed read is only another row and can't disturb saved numbers. Both models set
`RestMeta.NO_REST`: the endpoints are the only way in, and the assistant's model
tools can't reach them.

### Reading another account

An app that holds many AWS accounts calls `fetch_costs` with its own session and
saves the result in its own tables:

```python
from mojo.apps.aws.services import costs
from mojo.helpers.aws.client import get_assumed_session

session = get_assumed_session(role_arn, external_id=external_id, session_name="billing-42")
result = costs.fetch_costs(session=session)
if not result["ok"]:
    ...  # result["reason"] says why; result["requests"] was still paid for
```

`fetch_history` takes the same arguments and gives the older months. When to call
it is up to the app; see [Monthly statements](#monthly-statements) for why this
one asks twice.

`AWSCostRead` and `AWSCostMonth` hold this installation's own account only, and
the API shows the account of the latest good read. Don't save other accounts
there.

## When a read fails

| `reason` | Cause |
|---|---|
| `credentials_unavailable` | No keys, half a pair, or keys AWS no longer accepts. Found with a free STS call before anything is paid for. |
| `denied` | A permission is missing, **or** Cost Explorer was never opened in the account. |
| `cost_explorer_off` | AWS said outright that Cost Explorer isn't enabled. AWS doesn't document that wording, so this case may arrive as `denied`. |
| `data_not_ready` | AWS has no cost data for the period yet. |
| `network_unavailable` | AWS didn't answer. |
| `service_error` | Anything else, including more than ten pages of results. A partial total is never saved. |

`projection_reason` uses the same codes, plus `insufficient_history` when AWS
has [too little history to forecast](https://docs.aws.amazon.com/cost-management/latest/userguide/ce-forecast.html),
which is common in an account's first billing cycle. A failed forecast still
saves the costs.

A failed read is not retried the same day and files no incident. The page shows
the reason beside the last saved numbers.

A failed history read waits a week, and only the job log and its own
`AWSCostRead` row mention it. An answer that knows none of the months is
`data_not_ready`, and doesn't count as one of the two.
