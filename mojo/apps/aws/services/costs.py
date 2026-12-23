"""What this installation's AWS account costs, read once a day and saved.

AWS charges $0.01 for every Cost Explorer request, and every page of a result
is a request. So exactly one thing here talks to Cost Explorer, the daily job
(``mojo.apps.aws.cronjobs.check_costs``, off by default), and everything else
reads the saved rows.

* ``fetch_costs`` and ``fetch_history`` ask AWS and return plain data. They
  never touch the database, so an app that holds many accounts can call them
  with an assumed-role session and keep the answers in its own tables.
* ``read_costs`` and ``read_history`` ask for this installation's own account.
  Every attempt is an ``AWSCostRead`` row, and every finished month they learn
  about is an ``AWSCostMonth`` row, which is kept for good.
* ``summary`` and ``statement`` are what the API serves. They make no AWS call.

``cost`` is unblended cost before credits and refunds, the figure the AWS
billing home page shows. ``credits`` is what those two came to, normally
negative, so ``cost + credits`` is the net. An unknown amount is None, never 0.
"""

import calendar
import datetime
import re
from decimal import Decimal

from botocore.exceptions import BotoCoreError, ClientError
from django.db.models import Max, Min, Sum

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
# AWS answers for this month and the 13 before it. The daily read covers last
# month, so a history read asks for the 12 before that.
HISTORY_MONTHS = 12
# AWS can take days to fill in the older months, and a short first answer looks
# complete. So the past year is trusted only after two good reads this far apart.
HISTORY_EVERY_DAYS = 7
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
    month_start = _month_start(today)
    result, ce = _begin(session, clients, settings_get)
    if ce is None:
        return result
    # End is exclusive. On the 1st this asks for last month alone.
    months = _try_months(ce, result, [_month_start(today, 1), month_start], today, today)
    if months is None:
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


def fetch_history(*, session=None, clients=None, today=None, settings_get=None):
    """Read the finished months older than last month, as far back as AWS goes.

    Same seams and same answer as ``fetch_costs``, without a projection. An
    answer that knows no month at all is ``data_not_ready``, not a success.
    """
    today = today or dates.utcnow().date()
    result, ce = _begin(session, clients, settings_get)
    if ce is None:
        return result
    months = _try_months(ce, result, _history_starts(today), _month_start(today, 1), today)
    if months is None:
        return result
    if all(entry["cost"] is None for entry in months.values()):
        result["reason"] = "data_not_ready"
        return result
    result["ok"] = True
    result["months"] = {key: _wire(entry) for key, entry in months.items()}
    return result


def _begin(session, clients, settings_get):
    """An empty result with the account filled in, and the client that is paid for.

    The client is None when the keys don't work, which is found out for free.
    """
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
        return result, None
    return result, ce


def _try_months(ce, result, starts, end, today):
    """The months asked for, or None with the reason in ``result``."""
    try:
        return _fetch_months(ce, result, starts, end, today)
    except Exception as exc:
        result["reason"] = _reason(
            exc, "ce.get_cost_and_usage", unavailable="data_not_ready")
        return None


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


def _fetch_months(ce, result, starts, end, today):
    """The months that begin on ``starts``, oldest first, keyed "YYYY-MM"."""
    months = {_key(start): {"credits": Decimal(0), "services": {}, "estimated": False}
              for start in starts}
    request = {
        "TimePeriod": {"Start": starts[0].isoformat(), "End": end.isoformat()},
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
    for start in starts:
        entry = months[_key(start)]
        last_day = _last_day(start)
        # Only on the 1st has this month no complete day to ask about.
        entry["through"] = min(yesterday, last_day).isoformat() if start <= yesterday else None
        if entry["services"]:
            entry["cost"] = sum(entry["services"].values(), Decimal(0))
        else:
            entry.update(cost=None, credits=None)
        # A month with days still to come is never final, whatever AWS says.
        entry["estimated"] = entry["estimated"] or start == _month_start(today)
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
    result = fetch_costs(**seams)
    row = AWSCostRead.objects.create(**result)
    if row.ok:
        _keep_months(result)
    return row


def read_history(*, force=False, today=None, **seams):
    """Save the past year's statements when they are due. Costs about a cent.

    Returns the ``AWSCostRead`` row, or None when nothing was due and so nothing
    was paid for. ``force`` asks anyway, for a person running it by hand.
    """
    from mojo.apps.aws.models import AWSCostRead

    today = today or dates.utcnow().date()
    if not force:
        # A good daily read proves the keys and the permission work.
        account_id = _account_id()
        if not account_id or not _history_due(account_id, today):
            return None
    result = fetch_history(today=today, **seams)
    settled = _history_settled(result["account_id"])
    # The months go in AWSCostMonth. The attempt is recorded first, because it
    # was paid for, but it only counts as good once its months are saved.
    row = AWSCostRead.objects.create(**dict(
        result, kind="history", months={}, ok=False,
        reason=result["reason"] or "service_error"))
    if result["ok"]:
        _keep_months(result, closed=not settled)
        row.ok, row.reason = True, ""
        row.save()
    return row


def _history_due(account_id, today):
    """Whether asking for the past year again could still teach us something."""
    from mojo.apps.aws.models import AWSCostMonth, AWSCostRead

    # Counted in days, not hours, so a run a minute earlier isn't a day late.
    recent = _midnight(today - datetime.timedelta(days=HISTORY_EVERY_DAYS - 1))
    if AWSCostRead.objects.filter(
            kind="history", account_id=account_id, created__gte=recent).exists():
        return False
    if not _history_settled(account_id):
        return True
    saved = AWSCostMonth.objects.filter(account_id=account_id)
    # Months from before the account's first cost will never arrive, so only
    # those after the oldest month ever saved are missed.
    oldest = saved.aggregate(oldest=Min("month"))["oldest"] or ""
    wanted = [_key(start) for start in _history_starts(today)]
    estimated = dict(saved.filter(month__in=wanted).values_list("month", "estimated"))
    return any(estimated.get(month, True) for month in wanted if month >= oldest)


def _history_settled(account_id):
    """Whether two good history reads, a week or more apart, were made."""
    from mojo.apps.aws.models import AWSCostRead
    good = AWSCostRead.objects.filter(
        kind="history", account_id=account_id, ok=True).aggregate(
            first=Min("created"), last=Max("created"))
    return good["first"] is not None and (
        good["last"].date() - good["first"].date()).days >= HISTORY_EVERY_DAYS


def _keep_months(result, closed=True):
    """Save each finished month in ``result`` as its statement.

    A month without a number, or not over yet, changes nothing. The newest
    answer wins, except that ``closed=False`` leaves alone the months AWS has
    already called final.
    """
    from mojo.apps.aws.models import AWSCostMonth

    final = set()
    if not closed:
        final.update(AWSCostMonth.objects.filter(
            account_id=result["account_id"], month__in=list(result["months"]), estimated=False,
        ).values_list("month", flat=True))
    for month, entry in result["months"].items():
        if entry["cost"] is None or month in final:
            continue
        last_day = _last_day(datetime.date.fromisoformat(f"{month}-01"))
        if entry["through"] != last_day.isoformat():
            continue
        AWSCostMonth.objects.update_or_create(
            account_id=result["account_id"], month=month,
            defaults={
                "currency": result["currency"],
                "cost": Decimal(entry["cost"]),
                "credits": Decimal(entry["credits"]),
                "through": last_day,
                "estimated": entry["estimated"],
                "services": entry["services"],
            })


def _daily_reads():
    """The daily reads, newest first. A history read never stands in for one."""
    from mojo.apps.aws.models import AWSCostRead
    return AWSCostRead.objects.filter(kind="daily").order_by("-created", "-id")


def _account_id():
    """The account the saved numbers are about, or None before the first good read."""
    return _daily_reads().filter(ok=True).values_list("account_id", flat=True).first()


def summary(*, today=None, settings_get=None):
    """The saved numbers as ``GET /api/aws/costs`` serves them. No AWS call."""
    from mojo.apps.aws.models import AWSCostRead

    today = today or dates.utcnow().date()
    month_start = _month_start(today)
    reading = enabled(settings_get)
    rows = _daily_reads()
    latest = rows.first()
    good = latest if latest is None or latest.ok else rows.filter(ok=True).first()
    requests = AWSCostRead.objects.filter(created__gte=_midnight(month_start)).aggregate(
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
        "previous": _month(good, _month_start(today, 1)),
        "projection": projection,
        "statements": _statements(good.account_id) if good else [],
    }


def _statements(account_id):
    """Every saved month, newest first, without loading any month's services."""
    from mojo.apps.aws.models import AWSCostMonth
    rows = AWSCostMonth.objects.filter(account_id=account_id).order_by("-month")
    return [{"month": month, "cost": _text(cost), "estimated": estimated}
            for month, cost, estimated in rows.values_list("month", "cost", "estimated")]


def statement(month):
    """One finished month as ``GET /api/aws/costs/statements/<month>`` serves it.

    ``statement`` is None for a month that isn't saved. No AWS call.
    """
    from mojo.apps.aws.models import AWSCostMonth

    account_id = _account_id()
    row = None
    if account_id and re.fullmatch(r"[0-9]{4}-[0-9]{2}", month):
        row = AWSCostMonth.objects.filter(account_id=account_id, month=month).first()
    return {
        "account_id": account_id,
        "statement": None if row is None else {
            "month": row.month,
            "currency": row.currency or None,
            "cost": _text(row.cost),
            "credits": _text(row.credits),
            "through": row.through.isoformat(),
            "estimated": row.estimated,
            "services": row.services,
        },
    }


def _month(row, day):
    entry = row.months.get(_key(day)) if row else None
    return dict(entry, month=_key(day)) if entry else None


def _key(day):
    return day.isoformat()[:7]


def _month_start(today, back=0):
    """The first day of today's month, or of the one ``back`` months before it."""
    months = today.year * 12 + today.month - 1 - back
    return datetime.date(months // 12, months % 12 + 1, 1)


def _last_day(start):
    return start.replace(day=calendar.monthrange(start.year, start.month)[1])


def _history_starts(today):
    """The months a history read covers, oldest first. Last month isn't one."""
    return [_month_start(today, back) for back in range(HISTORY_MONTHS + 1, 1, -1)]


def _midnight(day):
    return datetime.datetime.combine(day, datetime.time.min, tzinfo=datetime.timezone.utc)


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
