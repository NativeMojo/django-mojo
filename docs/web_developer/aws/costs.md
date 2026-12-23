# AWS costs API

What the installation's AWS account cost last month, what it has cost this
month so far, what the month is expected to come to, and a statement for every
finished month.

| Method | URL | Permission |
|---|---|---|
| GET | `/api/aws/costs` | `manage_aws`, as a **global** user permission. A group's own `manage_aws` grant and API keys are refused with 403. |
| GET | `/api/aws/costs/statements/<month>` | The same. `<month>` is `YYYY-MM`. |

Neither takes other parameters. They serve numbers saved by a daily job, so
calling them never makes a (paid) AWS request, and polling them gains nothing:
the answers change at most once a day. Daily reading is off until the installation
turns it on; see the [backend guide](../../django_developer/aws/costs.md).

## The costs

`GET /api/aws/costs`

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
      "credits": "-50.000000",
      "through": "2026-11-30",
      "estimated": false,
      "services": [
        {"service": "Amazon Relational Database Service", "cost": "1012.020000"},
        {"service": "Tax", "cost": "92.000000"}
      ]
    },
    "projection": {"cost": "1150.900000", "reason": null},
    "statements": [
      {"month": "2026-11", "cost": "1104.020000", "estimated": false},
      {"month": "2026-10", "cost": "1098.310000", "estimated": false}
    ]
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
| `statements` | Every saved month of `account_id`, newest first, about 12 rows a year. `[]` when nothing is saved yet. |

## A statement

`GET /api/aws/costs/statements/2026-11`

```json
{
  "status": true,
  "data": {
    "account_id": "123456789012",
    "statement": {
      "month": "2026-11",
      "currency": "USD",
      "cost": "1104.020000",
      "credits": "-50.000000",
      "through": "2026-11-30",
      "estimated": false,
      "services": [
        {"service": "Amazon Relational Database Service", "cost": "1012.020000"},
        {"service": "Tax", "cost": "92.000000"}
      ]
    }
  }
}
```

- `statement` is `null`, with status 200, for a month that isn't saved or isn't a
  month. A month in the `statements` list always has one.
- Its fields mean the same as in `current` and `previous`, and `cost` equals the
  same month's figure there. `services` adds up to `cost`. Tax is one of the
  services, named `Tax`.
- **`estimated: true` means not final.** Say so on the page and on anything
  printed. A final statement rarely changes, but it can: while it is last month, if
  AWS corrects it, and in the first week or so after reading is turned on.
- Saved months are kept for good, so the list outgrows what AWS itself offers. It
  starts about a year before reading was turned on.
- A missing month isn't a month without costs. It may not have been saved.
- It is made from AWS's cost data. AWS's own invoice stays the bill and can
  differ slightly.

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
