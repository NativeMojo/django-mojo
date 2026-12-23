# AWS costs — last month, this month so far, and the projected month end

`mojo/apps/aws/services/costs.py` reads what this installation's AWS account
costs once a day and saves the answer. The API and the Admin page serve only
the saved answer.

**Off by default, because it costs money.** AWS charges
[$0.01 for each Cost Explorer request](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/pricing/),
and each page of a result is a request. A normal day makes two, about 60¢ a
month.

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

To read once by hand, for about two cents:

```bash
python manage.py shell -c "from mojo.apps.aws.services import costs; costs.read_costs()"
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

## The pieces

| Piece | Job |
|---|---|
| `costs.fetch_costs()` | Asks AWS and returns a plain dict. Never touches the database and never raises for an AWS failure. |
| `costs.read_costs()` | Calls `fetch_costs` for this installation's account and saves an `AWSCostRead` row. |
| `costs.summary()` | Builds the API answer from saved rows. Makes no AWS call. |
| `cronjobs.check_costs` | Daily at 14:40 server time. Publishes `asyncjobs.read_costs` on `cleanup` with `max_retries=0` and the UTC day as its idempotency key, so one day is paid for once. |
| `GET /api/aws/costs` | Serves `summary()`. Global `manage_aws` only. See the [web contract](../../web_developer/aws/costs.md). |

`AWSCostRead` keeps one row per attempt, failed ones included, so summing its
`requests` gives what was spent asking. A failed read is only another row and
can't disturb saved numbers. The model sets `RestMeta.NO_REST`: the endpoint is
the only way in, and the assistant's model tools can't reach it.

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

`AWSCostRead` holds this installation's own account only, and `summary()` shows
the latest good read whatever account it came from. Don't save other accounts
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
