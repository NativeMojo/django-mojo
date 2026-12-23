# AWS costs API

What the installation's AWS account cost last month, what it has cost this
month so far, and what the month is expected to come to.

| Method | URL | Permission |
|---|---|---|
| GET | `/api/aws/costs` | `manage_aws`, as a **global** user permission. A group's own `manage_aws` grant and API keys are refused with 403. |

The endpoint takes no parameters. It serves numbers saved by a daily job, so
calling it never makes a (paid) AWS request, and polling it gains nothing: the
answer changes at most once a day. Daily reading is off until the installation
turns it on; see the [backend guide](../../django_developer/aws/costs.md).

## Response

```json
{
  "status": true,
  "data": {
    "enabled": true,
    "available": true,
    "reason": null,
    "account_id": "123456789012",
    "currency": "USD",
    "read_at": 1798036800,
    "attempted_at": 1798036800,
    "requests_this_month": 46,
    "current": {
      "month": "2026-12",
      "cost": "812.440000",
      "credits": "-50.000000",
      "through": "2026-12-22",
      "estimated": true,
      "services": [
        {"service": "Amazon Relational Database Service", "cost": "410.120000"},
        {"service": "Amazon Elastic Compute Cloud - Compute", "cost": "402.320000"}
      ]
    },
    "previous": {
      "month": "2026-11",
      "cost": "1104.020000",
      "credits": "0.000000",
      "through": "2026-11-30",
      "estimated": false,
      "services": [{"service": "Amazon Relational Database Service", "cost": "1104.020000"}]
    },
    "projection": {"cost": "1150.900000", "reason": null}
  }
}
```

| Field | Meaning |
|---|---|
| `enabled` | Daily reading is turned on. |
| `available` | At least one read has succeeded. |
| `reason` | `null`, or one code from the table below. `disabled` whenever reading is off, otherwise the result of the latest attempt. |
| `account_id`, `currency` | From the latest good read. |
| `read_at`, `attempted_at` | Epoch seconds of the latest good read and of the latest attempt, or `null`. |
| `requests_this_month` | Paid AWS requests this installation made this UTC month, at $0.01 each. |
| `current`, `previous` | This UTC month and the one before, or `null`. |
| `projection` | The expected month-end cost. `cost` is `null` exactly when `reason` is set. |

## Reading it correctly

- **Amounts are decimal strings in whole currency units**, or `null`. They are
  strings so no precision is lost.
- **`null` means not known. Never show it as zero.**
- `cost` is before credits and refunds. `credits` is those two together,
  normally negative, so `cost + credits` is the net.
- `services` is before credits too, largest first. A service that charged
  nothing isn't listed.
- **A failed read keeps the old numbers.** `reason` is set while `current` and
  `previous` still hold the last good read, dated by `read_at`. Show both.
- **A finished month may not be final.** If `through` is before the month's last
  day, or `estimated` is true, say so.
- On the 1st, `current.cost` and `current.through` are `null`, because no day is
  complete yet, and the projection is AWS's forecast for the whole month.
- If `current.cost` is `null` but `current.through` is a date, AWS had no number
  for those days yet.
- Before a new month's first good read, `current` is `null` and
  `projection.reason` is `not_read_yet`.
- If the account pays for other accounts, every figure includes them.
- `month` and `through` are UTC calendar dates, not times. Don't shift them to
  the viewer's time zone.

## Reason codes

| Code | Meaning |
|---|---|
| `disabled` | Daily reading is off. |
| `not_read_yet` | Turned on, but nothing has been read yet. |
| `credentials_unavailable` | AWS keys are missing or no longer valid. |
| `denied` | AWS refused: a permission is missing, or Cost Explorer was never opened in this account. |
| `cost_explorer_off` | Cost Explorer isn't enabled in this account. |
| `data_not_ready` | AWS has no cost data for the period yet. |
| `network_unavailable` | AWS didn't answer. |
| `service_error` | AWS answered with something else. Treat an unknown code like this one. |
| `insufficient_history` | `projection.reason` only: too little history to project the month. |
