"""What this installation's AWS account costs, read once a day and saved.

AWS charges $0.01 for every Cost Explorer request, and every page of a result
is a request. So exactly one thing here talks to Cost Explorer, the daily job
(``mojo.apps.aws.cronjobs.check_costs``, off by default), and everything else
reads the saved ``AWSCostRead`` rows.

* ``fetch_costs`` asks AWS and returns plain data. It never touches the
  database, so an app that holds many accounts can call it with an assumed-role
  session and keep the answer in its own tables.
* ``read_costs`` asks AWS for this installation's own account and saves a row.
* ``summary`` is what the API serves. It makes no AWS call.

``cost`` is unblended cost before credits and refunds, the figure the AWS
billing home page shows. ``credits`` is what those two came to, normally
negative, so ``cost + credits`` is the net. An unknown amount is None, never 0.
"""

import calendar
import datetime
from decimal import Decimal

from botocore.exceptions import BotoCoreError, ClientError
from django.db.models import Sum

from mojo.helpers import dates, logit
from mojo.helpers.aws.client import get_client, get_session
from mojo.helpers.aws.provider_call import ProviderCallError, ProviderClient, map_error
from mojo.helpers.settings import settings


logger = logit.get_logger("aws_costs", "aws.log")

# Grouping by service and record type can be slow to answer, and a paid request
# that is abandoned is money spent on nothing.
COST_TIMEOUT = 30
# Two months of services fit on one page. The cap bounds the bill if they don't.
MAX_PAGES = 10
CREDIT_TYPES = ("Credit", "Refund")
PLACES = Decimal("0.000001")
# AWS doesn't document this text. A denial without it stays `denied`.
NOT_ENABLED = "not enabled for cost explorer"


def _setting(name, default=None, kind=None):
    try:
        return settings.get_static(name, default, kind=kind)
    except Exception:
        return default


def enabled(settings_get=None):
    """Whether this installation agreed to pay for daily reads.

    Read as a real boolean: text such as "off" or "False  # note" would
    otherwise count as yes, and AWS would charge for it.
    """
    return bool((settings_get or _setting)("AWS_COSTS_ENABLED", False, kind="bool"))


# ── asking AWS ──────────────────────────────────────────────────────────────

def fetch_costs(*, session=None, clients=None, today=None, settings_get=None):
    """Read last month, this month so far and the month-end projection.

    Returns the ``AWSCostRead`` fields as a dict. An AWS failure is an answer,
    not an exception: ``ok`` is False, ``reason`` says why, and ``requests``
    still counts what was paid for. ``session``, ``clients`` ({"sts", "ce"}),
    ``today`` (a UTC date) and ``settings_get`` are injection seams.
    """
    today = today or dates.utcnow().date()
    month_start = today.replace(day=1)
    result = {
        "ok": False, "reason": "", "account_id": "", "requests": 0,
        "currency": "", "months": {}, "projected": None, "projection_reason": "",
    }
    try:
        sts, ce = _clients(session, clients or {}, settings_get or _setting)
        result["account_id"] = str(sts.get_caller_identity()["Account"])
    except Exception as exc:
        reason = _reason(exc, "sts.get_caller_identity")
        # Asking who you are needs no permission, so a refusal here means the
        # keys themselves are bad.
        result["reason"] = "credentials_unavailable" if reason == "denied" else reason
        return result

    try:
        months = _fetch_months(ce, result, today)
    except Exception as exc:
        result["reason"] = _reason(
            exc, "ce.get_cost_and_usage", unavailable="data_not_ready")
        return result
    result["ok"] = True
    result["months"] = {key: _wire(entry) for key, entry in months.items()}

    spent = months[_key(month_start)]["cost"]
    if spent is None and today != month_start:
        # The forecast covers only the days left, so alone it would be far too low.
        result["projection_reason"] = "data_not_ready"
        return result
    try:
        result["projected"] = _round((spent or Decimal(0)) + _fetch_forecast(ce, result, today))
    except Exception as exc:
        result["projection_reason"] = _reason(
            exc, "ce.get_cost_forecast", unavailable="insufficient_history")
    return result


def _clients(session, clients, settings_get):
    if session is None and not ("sts" in clients and "ce" in clients):
        session = get_session(
            access_key=settings_get("AWS_KEY"), secret_key=settings_get("AWS_SECRET"),
            region=settings_get("AWS_REGION", "us-east-1"))
    sts = clients.get("sts") or get_client("sts", session=session)
    # max_attempts=0 is one attempt. 1 would still allow a retry, which AWS can
    # charge for and `requests` would not see.
    ce = clients.get("ce") or get_client(
        "ce", session=session, timeout=COST_TIMEOUT, max_attempts=0)
    return ProviderClient(sts, "sts"), ProviderClient(ce, "ce")


def _fetch_months(ce, result, today):
    """Last month and this month, keyed "YYYY-MM"."""
    month_start = today.replace(day=1)
    previous_start = (month_start - datetime.timedelta(days=1)).replace(day=1)
    months = {_key(start): {"credits": Decimal(0), "services": {}, "estimated": False}
              for start in (previous_start, month_start)}
    request = {
        # End is exclusive. On the 1st this is last month alone.
        "TimePeriod": {"Start": previous_start.isoformat(), "End": today.isoformat()},
        "Granularity": "MONTHLY",
        "Metrics": ["UnblendedCost"],
        "GroupBy": [{"Type": "DIMENSION", "Key": "SERVICE"},
                    {"Type": "DIMENSION", "Key": "RECORD_TYPE"}],
    }
    for _ in range(MAX_PAGES):
        result["requests"] += 1
        page = ce.get_cost_and_usage(**request)
        for period in page["ResultsByTime"]:
            entry = months[period["TimePeriod"]["Start"][:7]]
            entry["estimated"] = entry["estimated"] or bool(period.get("Estimated"))
            for group in period["Groups"]:
                service, record_type = group["Keys"]
                metric = group["Metrics"]["UnblendedCost"]
                amount = Decimal(metric["Amount"])
                result["currency"] = metric["Unit"]
                if record_type in CREDIT_TYPES:
                    entry["credits"] += amount
                    amount = Decimal(0)
                entry["services"][service] = entry["services"].get(service, Decimal(0)) + amount
        if not page.get("NextPageToken"):
            break
        request["NextPageToken"] = page["NextPageToken"]
    else:
        # A total that stops part way is a wrong bill. Say nothing instead.
        raise ProviderCallError("ce.get_cost_and_usage", "too_many_pages")

    yesterday = today - datetime.timedelta(days=1)
    for start in (previous_start, month_start):
        entry = months[_key(start)]
        last_day = start.replace(day=calendar.monthrange(start.year, start.month)[1])
        # Only on the 1st has this month no complete day to ask about.
        entry["through"] = min(yesterday, last_day).isoformat() if start <= yesterday else None
        if entry["services"]:
            entry["cost"] = sum(entry["services"].values(), Decimal(0))
        else:
            entry.update(cost=None, credits=None)
        # A month with days still to come is never final, whatever AWS says.
        entry["estimated"] = entry["estimated"] or start == month_start
    return months


def _fetch_forecast(ce, result, today):
    """What AWS expects from today to the end of the month."""
    next_month = (today.replace(day=28) + datetime.timedelta(days=4)).replace(day=1)
    result["requests"] += 1
    answer = ce.get_cost_forecast(
        TimePeriod={"Start": today.isoformat(), "End": next_month.isoformat()},
        # DAILY, because AWS doesn't say whether a MONTHLY forecast for a month
        # already under way includes the days spent.
        Granularity="DAILY",
        Metric="UNBLENDED_COST",
        Filter={"Not": {"Dimensions": {
            "Key": "RECORD_TYPE", "Values": list(CREDIT_TYPES)}}},
    )
    return Decimal(answer["Total"]["Amount"])


def _reason(exc, operation, unavailable="service_error"):
    """The public reason code for one failed step."""
    if not isinstance(exc, (ProviderCallError, BotoCoreError, ClientError)):
        # Not a refusal: an answer in a shape this code doesn't know. The read
        # must still be recorded, because the requests were still paid for.
        logger.exception(f"AWS costs: {operation} gave an answer that could not be read")
        return "service_error"
    error = map_error(exc, operation)
    if error.provider_code in ("credentials_unavailable", "network_unavailable"):
        return error.provider_code
    if error.provider_code == "DataUnavailableException":
        return unavailable
    if error.denied:
        if NOT_ENABLED in error.provider_message.lower():
            return "cost_explorer_off"
        return "denied"
    return "service_error"


# ── saved numbers ───────────────────────────────────────────────────────────

def read_costs(**seams):
    """Ask AWS for this installation's costs and save the answer.

    Costs about two cents. Every attempt is saved, failed ones included, so the
    rows are also the record of what was spent asking.
    """
    from mojo.apps.aws.models import AWSCostRead
    return AWSCostRead.objects.create(**fetch_costs(**seams))


def summary(*, today=None, settings_get=None):
    """The saved numbers as ``GET /api/aws/costs`` serves them. No AWS call."""
    from mojo.apps.aws.models import AWSCostRead

    today = today or dates.utcnow().date()
    month_start = today.replace(day=1)
    reading = enabled(settings_get)
    rows = AWSCostRead.objects.order_by("-created", "-id")
    latest = rows.first()
    good = latest if latest is None or latest.ok else rows.filter(ok=True).first()
    midnight = datetime.datetime.combine(
        month_start, datetime.time.min, tzinfo=datetime.timezone.utc)
    requests = AWSCostRead.objects.filter(created__gte=midnight).aggregate(
        total=Sum("requests"))["total"]

    if not reading:
        reason = "disabled"
    elif latest is None:
        reason = "not_read_yet"
    else:
        reason = latest.reason or None

    current = _month(good, month_start)
    projection = {"cost": None, "reason": "not_read_yet"}
    if current is not None:
        projection = {"cost": _text(good.projected), "reason": good.projection_reason or None}
    return {
        "enabled": reading,
        "available": good is not None,
        "reason": reason,
        "account_id": good.account_id if good else None,
        "currency": good.currency or None if good else None,
        "read_at": int(good.created.timestamp()) if good else None,
        "attempted_at": int(latest.created.timestamp()) if latest else None,
        "requests_this_month": requests or 0,
        "current": current,
        "previous": _month(good, month_start - datetime.timedelta(days=1)),
        "projection": projection,
    }


def _month(row, day):
    entry = row.months.get(_key(day)) if row else None
    return dict(entry, month=_key(day)) if entry else None


def _key(day):
    return day.isoformat()[:7]


def _round(amount):
    # Adding zero turns -0.000000 into 0.000000.
    return amount.quantize(PLACES) + 0


def _text(amount):
    """Money travels as text: a JSON number would turn it into a float."""
    return None if amount is None else format(_round(amount), "f")


def _wire(entry):
    services = sorted(entry["services"].items(), key=lambda row: (-row[1], row[0]))
    return {
        "cost": _text(entry["cost"]),
        "credits": _text(entry["credits"]),
        "through": entry["through"],
        "estimated": entry["estimated"],
        # AWS lists services that charged nothing. Leave them out.
        "services": [{"service": name, "cost": _text(cost)}
                     for name, cost in services if _round(cost)],
    }
