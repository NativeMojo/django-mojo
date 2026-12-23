"""AWS costs: the paid reads, what gets saved, and who may see it.

AWS is faked with plain Mock clients passed through `clients=` or `session=`.
Nothing here patches a module attribute, so the package's cold_budget doesn't
move. Every paid request the code makes is counted, because AWS charges for it.
"""

TESTIT_TIER = "framework"

import datetime
from decimal import Decimal, InvalidOperation
from unittest import mock

from botocore.exceptions import ClientError, NoCredentialsError, ReadTimeoutError
from django.db import DataError

from testit import helpers as th


VIEWER = "aws_costs_viewer"
OUTSIDER = "aws_costs_outsider"
PWORD = "aws##mojo99"
ACCOUNT = "123456789012"
TODAY = datetime.date(2026, 12, 23)


def _on(name, default=None, kind=None):
    return {"AWS_COSTS_ENABLED": True}.get(name, default)


def _off(name, default=None, kind=None):
    return default


def _error(code, message="", status=400):
    return ClientError(
        {"Error": {"Code": code, "Message": message},
         "ResponseMetadata": {"HTTPStatusCode": status}}, "GetCostAndUsage")


def _group(service, amount, record_type="Usage"):
    return {"Keys": [service, record_type],
            "Metrics": {"UnblendedCost": {"Amount": amount, "Unit": "USD"}}}


def _period(month, groups=(), estimated=False):
    return {"TimePeriod": {"Start": f"{month}-01", "End": f"{month}-28"},
            "Estimated": estimated, "Groups": list(groups)}


def _page(*periods, token=None):
    page = {"ResultsByTime": list(periods)}
    if token:
        page["NextPageToken"] = token
    return page


def _normal_page():
    return _page(
        _period("2026-11", [
            _group("Amazon EC2", "100.10"),
            _group("AWS Support", "10"),
            _group("Tax", "5.005", "Tax"),
            _group("Amazon EC2", "-20.50", "Credit"),
            _group("AWS Support", "-1", "Refund")]),
        _period("2026-12", [
            _group("Amazon S3", "0.0000012345"),
            _group("AWS Glue", "0"),
            _group("Amazon EC2", "70.20"),
            _group("Amazon EC2", "-70.20", "Credit")], estimated=True))


def _clients(cost=None, forecast="30.00", sts=None):
    """Fake sts and ce clients. An exception stands for a refused call."""
    clients = {"sts": mock.Mock(), "ce": mock.Mock()}
    clients["sts"].get_caller_identity.side_effect = [sts or {"Account": ACCOUNT}]
    cost = _normal_page() if cost is None else cost
    clients["ce"].get_cost_and_usage.side_effect = cost if isinstance(cost, list) else [cost]
    clients["ce"].get_cost_forecast.side_effect = [
        forecast if isinstance(forecast, Exception)
        else {"Total": {"Amount": forecast, "Unit": "USD"}}]
    return clients


def _past_clients(amount="10", missing=(), estimated=()):
    """Clients that answer for whichever months they are asked about."""
    clients = _clients()

    def cost(**request):
        month, end = request["TimePeriod"]["Start"][:7], request["TimePeriod"]["End"]
        periods = []
        while f"{month}-01" < end:
            groups = [] if month in missing else [
                _group("Amazon EC2", amount), _group("Tax", "1", "Tax"),
                _group("Amazon EC2", "-2", "Credit")]
            periods.append(_period(month, groups, estimated=month in estimated))
            month = _next(month)
        return _page(*periods)

    clients["sts"].get_caller_identity.side_effect = lambda: {"Account": ACCOUNT}
    clients["ce"].get_cost_and_usage.side_effect = cost
    clients["ce"].get_cost_forecast.side_effect = lambda **request: {"Total": {"Amount": "1"}}
    return clients


def _next(month):
    year, number = int(month[:4]), int(month[5:])
    return f"{year + number // 12}-{number % 12 + 1:02d}"


def _history(created, force=False, clients=None, **answer):
    """Run the history read as if on that day. None when it wasn't due."""
    from mojo.apps.aws.models import AWSCostRead
    from mojo.apps.aws.services import costs
    row = costs.read_history(
        force=force, today=created.date(), clients=clients or _past_clients(**answer))
    if row:
        AWSCostRead.objects.filter(pk=row.pk).update(created=created)
    return row


def _months(**filters):
    """The saved statements as {month: cost}."""
    from mojo.apps.aws.models import AWSCostMonth
    rows = AWSCostMonth.objects.filter(**filters).order_by("month")
    return {row.month: str(row.cost) for row in rows}


def _reset(**row):
    """Leave exactly the given saved read and its statement, or nothing."""
    from mojo.apps.aws.models import AWSCostMonth, AWSCostRead
    AWSCostRead.objects.all().delete()
    AWSCostMonth.objects.all().delete()
    if row:
        return _saved(**row)


def _saved(created, clients=None, today=None):
    from mojo.apps.aws.models import AWSCostRead
    from mojo.apps.aws.services import costs
    row = costs.read_costs(clients=clients or _clients(), today=today or created.date())
    AWSCostRead.objects.filter(pk=row.pk).update(created=created)
    row.refresh_from_db()
    return row


def _at(year, month, day, hour=14):
    return datetime.datetime(year, month, day, hour, 40, tzinfo=datetime.timezone.utc)


@th.django_unit_setup()
def setup_costs(opts):
    from mojo.apps.account.models import User

    _reset()
    User.objects.filter(username__in=[VIEWER, OUTSIDER]).delete()
    for name in (VIEWER, OUTSIDER):
        user = User(username=name, display_name=name, email=f"{name}@example.com")
        user.save()
        user.is_email_verified = True
        if name == VIEWER:
            user.add_permission(["manage_aws"])
        user.save_password(PWORD)


# ── what is asked of AWS ────────────────────────────────────────────────────

@th.django_unit_test("costs: a normal read makes exactly the two paid requests it needs")
def test_request_shapes(opts):
    from mojo.apps.aws.services import costs

    clients = _clients()
    result = costs.fetch_costs(clients=clients, today=TODAY)
    asked = clients["ce"].get_cost_and_usage.call_args.kwargs
    assert asked["TimePeriod"] == {"Start": "2026-11-01", "End": "2026-12-23"}, (
        f"last month plus this month through yesterday (End is exclusive), got {asked['TimePeriod']}")
    assert (asked["Granularity"], asked["Metrics"]) == ("MONTHLY", ["UnblendedCost"]), \
        f"monthly unblended cost is the documented figure, got {asked}"
    assert [row["Key"] for row in asked["GroupBy"]] == ["SERVICE", "RECORD_TYPE"], \
        f"record type is what separates credits from cost, got {asked['GroupBy']}"

    forecast = clients["ce"].get_cost_forecast.call_args.kwargs
    assert forecast["TimePeriod"] == {"Start": "2026-12-23", "End": "2027-01-01"}, \
        f"the forecast must start where the cost stops, got {forecast['TimePeriod']}"
    assert (forecast["Granularity"], forecast["Metric"]) == ("DAILY", "UNBLENDED_COST"), \
        f"a MONTHLY forecast may double count the days spent, got {forecast}"
    assert forecast["Filter"] == {"Not": {"Dimensions": {
        "Key": "RECORD_TYPE", "Values": ["Credit", "Refund"]}}}, \
        f"the forecast must leave out what the cost leaves out, got {forecast['Filter']}"
    assert result["requests"] == 2, f"one page and one forecast are two requests, got {result['requests']}"
    assert (result["ok"], result["account_id"]) == (True, ACCOUNT), f"the read should succeed, got {result}"


@th.django_unit_test("costs: the months are right on the 1st, the last day and in January")
def test_month_boundaries(opts):
    from mojo.apps.aws.services import costs

    # The 1st: no complete day yet, so the forecast alone is the projection.
    clients = _clients(cost=_page(_period("2026-11", [_group("Amazon EC2", "100")])), forecast="310")
    first = costs.fetch_costs(clients=clients, today=datetime.date(2026, 12, 1))
    period = clients["ce"].get_cost_and_usage.call_args.kwargs["TimePeriod"]
    assert period == {"Start": "2026-11-01", "End": "2026-12-01"}, \
        f"on the 1st only last month can be asked for, got {period}"
    current = first["months"]["2026-12"]
    assert (current["cost"], current["through"]) == (None, None), \
        f"no complete day is not a cost of zero, got {current}"
    assert (first["projected"], first["projection_reason"]) == (Decimal("310"), ""), \
        f"on the 1st the forecast covers the whole month, got {first}"
    assert first["months"]["2026-11"]["through"] == "2026-11-30", \
        f"a finished month runs to its last day, got {first['months']['2026-11']}"

    clients = _clients(cost=_page(_period("2027-02", [_group("Amazon EC2", "9")])))
    costs.fetch_costs(clients=clients, today=datetime.date(2027, 2, 28))
    period = clients["ce"].get_cost_forecast.call_args.kwargs["TimePeriod"]
    assert period == {"Start": "2027-02-28", "End": "2027-03-01"}, \
        f"the last day still has one day to forecast, got {period}"

    clients = _clients(cost=_page(_period("2027-01", [_group("Amazon EC2", "9")])))
    january = costs.fetch_costs(clients=clients, today=datetime.date(2027, 1, 15))
    period = clients["ce"].get_cost_and_usage.call_args.kwargs["TimePeriod"]
    assert period["Start"] == "2026-12-01", f"January looks back to December, got {period}"
    assert sorted(january["months"]) == ["2026-12", "2027-01"], \
        f"both months must be saved, got {sorted(january['months'])}"


@th.django_unit_test("costs: the paid client waits long enough and never retries by itself")
def test_paid_client_is_bounded(opts):
    from mojo.apps.aws.services import costs

    fakes = _clients()
    session = mock.Mock()
    session.client.side_effect = lambda service, **kwargs: fakes[service]
    result = costs.fetch_costs(session=session, today=TODAY)
    assert result["ok"], f"a caller's own session must work end to end, got {result}"
    config = {call.args[0]: call.kwargs["config"] for call in session.client.call_args_list}["ce"]
    assert config.read_timeout == 30, \
        f"three seconds would abandon requests AWS still charges for, got {config.read_timeout}"
    assert config.retries["max_attempts"] == 0, \
        f"a hidden retry can be charged and isn't counted, got {config.retries}"


# ── the figures ─────────────────────────────────────────────────────────────

@th.django_unit_test("costs: credits and refunds are kept out of the cost and shown beside it")
def test_figures(opts):
    from mojo.apps.aws.services import costs

    result = costs.fetch_costs(clients=_clients(), today=TODAY)
    last = result["months"]["2026-11"]
    assert (last["cost"], last["credits"]) == ("115.105000", "-21.500000"), \
        f"cost is before credits and refunds and keeps every decimal, got {last}"
    assert last["services"] == [
        {"service": "Amazon EC2", "cost": "100.100000"},
        {"service": "AWS Support", "cost": "10.000000"},
        {"service": "Tax", "cost": "5.005000"}], \
        f"services are before credits, largest first, tax included, got {last['services']}"
    current = result["months"]["2026-12"]
    assert (current["cost"], current["credits"]) == ("70.200001", "-70.200000"), \
        f"an account living on credits must not look free, got {current}"
    assert [row["service"] for row in current["services"]] == ["Amazon EC2", "Amazon S3"], \
        f"a service that charged nothing is left out, got {current['services']}"
    assert (current["estimated"], current["through"]) == (True, "2026-12-22"), \
        f"a month under way is an estimate through yesterday, got {current}"
    assert (last["estimated"], last["through"]) == (False, "2026-11-30"), \
        f"a finished month AWS calls final is final, got {last}"
    assert result["projected"] == Decimal("100.200001"), \
        f"the projection is the cost so far plus the forecast, got {result['projected']}"
    assert result["currency"] == "USD", f"the currency comes from AWS, got {result['currency']}"


@th.django_unit_test("costs: no answer for a month is unknown, not zero")
def test_unknown_is_not_zero(opts):
    from mojo.apps.aws.services import costs

    clients = _clients(cost=_page(
        _period("2026-11", [_group("Amazon EC2", "100")]), _period("2026-12", estimated=True)))
    result = costs.fetch_costs(clients=clients, today=TODAY)
    current = result["months"]["2026-12"]
    assert (current["cost"], current["credits"], current["through"]) == (None, None, "2026-12-22"), \
        f"AWS was asked about 22 days and had no number, which is not the same as the 1st; got {current}"
    assert (result["projected"], result["projection_reason"]) == (None, "data_not_ready"), \
        f"a forecast of the days left would be far too low by itself, got {result}"
    assert clients["ce"].get_cost_forecast.call_count == 0 and result["requests"] == 1, \
        "a forecast that can't be used must not be paid for"

    zero = costs.fetch_costs(clients=_clients(cost=_page(
        _period("2026-12", [_group("Amazon EC2", "0")]))), today=TODAY)
    assert zero["months"]["2026-12"]["cost"] == "0.000000", \
        f"a real zero from AWS stays zero, got {zero['months']['2026-12']}"


@th.django_unit_test("costs: every page is counted and joined, and a cut-off total is refused")
def test_pages(opts):
    from mojo.apps.aws.services import costs

    clients = _clients(cost=[
        _page(_period("2026-12", [_group("Amazon EC2", "1.5")]), token="next"),
        _page(_period("2026-12", [_group("Amazon EC2", "2"), _group("Amazon S3", "3")]))])
    result = costs.fetch_costs(clients=clients, today=TODAY)
    assert result["months"]["2026-12"]["cost"] == "6.500000", \
        f"both pages belong to one total, got {result['months']['2026-12']}"
    assert result["requests"] == 3, f"two pages and a forecast are three requests, got {result['requests']}"
    assert clients["ce"].get_cost_and_usage.call_args.kwargs["NextPageToken"] == "next", \
        "the second request must continue the first"

    endless = _clients(cost=[
        _page(_period("2026-12", [_group("Amazon EC2", "1")]), token=str(n)) for n in range(50)])
    result = costs.fetch_costs(clients=endless, today=TODAY)
    assert (result["ok"], result["reason"], result["months"]) == (False, "service_error", {}), \
        f"a partial total is a wrong bill, got {result}"
    assert result["requests"] == costs.MAX_PAGES == endless["ce"].get_cost_and_usage.call_count, \
        f"the page cap bounds what one read can spend, got {result['requests']}"


# ── failures ────────────────────────────────────────────────────────────────

@th.django_unit_test("costs: each way AWS can fail has its own reason and still counts the request")
def test_failure_reasons(opts):
    from mojo.apps.aws.services import costs

    cases = (
        (_error("AccessDeniedException", "not authorized to perform ce:GetCostAndUsage"), "denied"),
        (_error("AccessDeniedException", "User not enabled for cost explorer access"), "cost_explorer_off"),
        (_error("DataUnavailableException", "data is not available"), "data_not_ready"),
        (ReadTimeoutError(endpoint_url="https://ce.us-east-1.amazonaws.com"), "network_unavailable"),
        (_error("LimitExceededException"), "service_error"),
        ({"ResultsByTime": [{"unexpected": True}]}, "service_error"),
    )
    for answer, expected in cases:
        clients = _clients(cost=answer)
        result = costs.fetch_costs(clients=clients, today=TODAY)
        assert (result["ok"], result["reason"]) == (False, expected), \
            f"{answer!r} should read as {expected}, got {result['reason']}"
        assert result["requests"] == 1 and result["months"] == {}, \
            f"a failed request may still be charged, and leaves no numbers; got {result}"
        assert clients["ce"].get_cost_forecast.call_count == 0, \
            f"no forecast should be paid for after {expected}"


@th.django_unit_test("costs: bad or missing keys are found for free, before any paid request")
def test_bad_credentials(opts):
    from mojo.apps.aws.services import costs

    for failure in (_error("InvalidClientTokenId", "The security token is invalid", 403),
                    NoCredentialsError()):
        clients = _clients(sts=failure)
        result = costs.fetch_costs(clients=clients, today=TODAY)
        assert result["reason"] == "credentials_unavailable", \
            f"STS needs no permission, so {failure!r} means the keys are bad; got {result['reason']}"
        assert result["requests"] == 0 and clients["ce"].get_cost_and_usage.call_count == 0, \
            "nothing may be paid for with keys that don't work"

    half = costs.fetch_costs(
        today=TODAY, settings_get=lambda name, default=None: {"AWS_KEY": "only-half"}.get(name, default))
    assert (half["reason"], half["requests"]) == ("credentials_unavailable", 0), \
        f"a key without its secret is missing credentials, got {half}"


@th.django_unit_test("costs: a failed forecast still leaves the costs")
def test_failed_forecast(opts):
    from mojo.apps.aws.services import costs

    for failure, expected in (
            (_error("DataUnavailableException", "Insufficient amount of historical data"), "insufficient_history"),
            (_error("AccessDeniedException", "not authorized to perform ce:GetCostForecast"), "denied")):
        result = costs.fetch_costs(clients=_clients(forecast=failure), today=TODAY)
        assert (result["ok"], result["reason"]) == (True, ""), f"the costs were read, got {result}"
        assert result["months"]["2026-11"]["cost"] == "115.105000", "the costs must survive the forecast"
        assert (result["projected"], result["projection_reason"]) == (None, expected), \
            f"the missing projection says why, got {result['projection_reason']}"
        assert result["requests"] == 2, "the failed forecast was still a request"


# ── what is served ──────────────────────────────────────────────────────────

@th.django_unit_test("costs: the summary serves saved numbers, and says why there are none")
def test_summary(opts):
    from mojo.apps.aws.services import costs

    _reset()
    empty = costs.summary(today=TODAY, settings_get=_off)
    assert (empty["enabled"], empty["available"], empty["reason"]) == (False, False, "disabled"), \
        f"reading is off by default, got {empty}"
    waiting = costs.summary(today=TODAY, settings_get=_on)
    assert (waiting["reason"], waiting["current"], waiting["projection"]) == (
        "not_read_yet", None, {"cost": None, "reason": "not_read_yet"}), \
        f"turned on but never read is its own state, got {waiting}"

    row = _reset(created=_at(2026, 12, 23))
    data = costs.summary(today=TODAY, settings_get=_on)
    assert (data["available"], data["reason"], data["account_id"], data["currency"]) == (
        True, None, ACCOUNT, "USD"), f"a good read is served plainly, got {data}"
    assert data["read_at"] == data["attempted_at"] == int(row.created.timestamp()), \
        f"both times are the one read, got {data}"
    assert (data["current"]["month"], data["current"]["cost"]) == ("2026-12", "70.200001"), \
        f"this month is this month, got {data['current']}"
    assert (data["previous"]["month"], data["previous"]["cost"]) == ("2026-11", "115.105000"), \
        f"last month is last month, got {data['previous']}"
    assert data["projection"] == {"cost": "100.200001", "reason": None}, \
        f"money travels as text, got {data['projection']}"
    assert data["requests_this_month"] == 2, f"two paid requests were made, got {data}"
    assert costs.summary(today=TODAY, settings_get=_off)["reason"] == "disabled", \
        "numbers saved earlier still show after reading is turned off, with the reason"


@th.django_unit_test("costs: a failed read never disturbs the numbers already saved")
def test_failed_read_keeps_numbers(opts):
    from mojo.apps.aws.models import AWSCostRead
    from mojo.apps.aws.services import costs

    good = _reset(created=_at(2026, 12, 22))
    before = costs.summary(today=TODAY, settings_get=_on)
    failed = _saved(_at(2026, 12, 23), clients=_clients(cost=_error("AccessDeniedException", "no")))
    after = costs.summary(today=TODAY, settings_get=_on)
    for name in ("current", "previous", "projection", "account_id", "read_at"):
        assert after[name] == before[name], f"{name} changed after a failed read: {after[name]}"
    assert (after["reason"], after["attempted_at"]) == ("denied", int(failed.created.timestamp())), \
        f"the failure is reported beside the numbers, got {after}"
    assert after["read_at"] == int(good.created.timestamp()), "the date must be the good read's"
    assert after["requests_this_month"] == 3, \
        f"the failed request was paid for too, got {after['requests_this_month']}"
    assert AWSCostRead.objects.count() == 2, "every attempt is its own row"


@th.django_unit_test("costs: a new month starts unknown, and an unfinished one never looks final")
def test_month_rollover(opts):
    from mojo.apps.aws.services import costs

    _reset(created=_at(2026, 12, 24))
    data = costs.summary(today=datetime.date(2027, 1, 5), settings_get=_on)
    assert (data["current"], data["projection"]) == (None, {"cost": None, "reason": "not_read_yet"}), \
        f"December's numbers must not stand in for January, got {data}"
    assert (data["previous"]["month"], data["previous"]["through"], data["previous"]["estimated"]) == (
        "2026-12", "2026-12-23", True), \
        f"December stopped being read on the 24th and must say so, got {data['previous']}"
    assert data["requests_this_month"] == 0, \
        f"December's requests are not January's, got {data['requests_this_month']}"
    stale = costs.summary(today=datetime.date(2027, 3, 5), settings_get=_on)
    assert (stale["available"], stale["current"], stale["previous"]) == (True, None, None), \
        f"numbers from months ago are neither month, got {stale}"


# ── statements ──────────────────────────────────────────────────────────────

@th.django_unit_test("statements: the daily read saves last month and never the month under way")
def test_daily_read_keeps_last_month(opts):
    from mojo.apps.aws.models import AWSCostMonth

    _reset(created=_at(2026, 12, 23))
    row = AWSCostMonth.objects.get()
    assert (row.account_id, row.month, row.currency) == (ACCOUNT, "2026-11", "USD"), \
        f"only the finished month becomes a statement, got {row.account_id} {row.month}"
    assert (row.cost, row.credits, row.estimated) == (
        Decimal("115.105"), Decimal("-21.5"), False), \
        f"the statement is the month's own figures, got {row.cost} {row.credits}"
    assert row.through == datetime.date(2026, 11, 30), f"it covers the whole month, got {row.through}"

    # The next month, on the 1st: December is over but AWS still calls it an estimate.
    page = _page(_period("2026-12", [_group("Amazon EC2", "80")], estimated=True))
    _saved(_at(2027, 1, 1), clients=_clients(cost=page))
    assert _months(estimated=True) == {"2026-12": "80.000000"}, \
        f"a month that just ended is saved as not final, got {_months()}"
    # Then final, and then a late charge while the costs page still shows it.
    for day, amount in ((6, "91"), (12, "95")):
        page = _page(_period("2026-12", [_group("Amazon EC2", amount)]),
                     _period("2027-01", [_group("Amazon EC2", "5")]))
        _saved(_at(2027, 1, day), clients=_clients(cost=page))
        assert _months(estimated=False) == {"2026-11": "115.105000", "2026-12": f"{amount}.000000"}, \
            f"the daily read keeps last month's statement equal to the page, got {_months()}"


@th.django_unit_test("statements: the past year is one paid request that touches no database")
def test_history_request(opts):
    from mojo.apps.aws.models import AWSCostRead
    from mojo.apps.aws.services import costs

    _reset()
    for today, start, end in ((TODAY, "2025-11-01", "2026-11-01"),
                              (datetime.date(2027, 1, 31), "2025-12-01", "2026-12-01"),
                              (datetime.date(2027, 3, 1), "2026-02-01", "2027-02-01")):
        clients = _past_clients()
        result = costs.fetch_history(clients=clients, today=today)
        asked = clients["ce"].get_cost_and_usage.call_args.kwargs["TimePeriod"]
        assert asked == {"Start": start, "End": end}, \
            f"on {today} the 12 months before last month are asked for, got {asked}"
        assert (result["ok"], result["requests"], len(result["months"])) == (True, 1, 12), \
            f"twelve months for one request, got {result}"
        assert clients["ce"].get_cost_forecast.call_count == 0, "the past needs no forecast"
    assert not AWSCostRead.objects.exists() and _months() == {}, \
        "another account's history must never land in this installation's tables"


@th.django_unit_test("statements: the past year is read twice, then only while something is missing")
def test_history_schedule(opts):
    from mojo.apps.aws.models import AWSCostRead

    _reset()
    assert _history(_at(2026, 12, 23)) is None, "no good daily read yet, so nothing is paid for"
    _saved(_at(2026, 12, 23))
    first = _history(_at(2026, 12, 23), missing=("2025-11", "2025-12"))
    assert (first.ok, first.kind, first.requests, first.months) == (True, "history", 1, {}), \
        f"the attempt and its price are recorded, got {first.kind} {first.requests} {first.months}"
    assert sorted(_months()) == ["2026-01", "2026-02", "2026-03", "2026-04", "2026-05", "2026-06",
                                 "2026-07", "2026-08", "2026-09", "2026-10", "2026-11"], \
        f"every month AWS knew is saved, got {sorted(_months())}"

    assert _history(_at(2026, 12, 29, hour=23)) is None, "six days later is too soon"
    assert _history(_at(2026, 12, 30, hour=1)), "the second read comes a week later, at any hour"
    assert len(_months()) == 13, f"it fills what AWS was still preparing, got {sorted(_months())}"
    assert _history(_at(2027, 1, 6)) is None, "a complete year is never paid for again"
    assert _history(_at(2027, 1, 6), force=True), "a person can still ask by hand"
    assert AWSCostRead.objects.filter(kind="history").count() == 3, "every paid read is a row"


@th.django_unit_test("statements: two reads on one day don't count as a week apart")
def test_history_needs_a_week(opts):
    _reset(created=_at(2026, 12, 23))
    not_ready = [f"2025-{n:02d}" for n in (11, 12)] + [f"2026-{n:02d}" for n in range(1, 9)]
    for hour in (14, 15):
        _history(_at(2026, 12, 23, hour=hour), force=True, amount="4", missing=not_ready)
    assert sorted(_months()) == ["2026-09", "2026-10", "2026-11"], f"AWS had three, got {_months()}"
    assert _history(_at(2026, 12, 30), amount="10"), \
        "AWS may still have been preparing the rest, so the read a week later is owed"
    saved = _months()
    assert len(saved) == 13 and saved["2026-09"] == "11.000000", \
        f"it fills the months that were not ready and corrects the short ones, got {saved}"
    assert _history(_at(2027, 1, 6)) is None, "and then the year is settled"


@th.django_unit_test("statements: a read whose months could not be saved is not a good read")
def test_history_counts_only_when_saved(opts):
    from mojo.apps.aws.models import AWSCostRead

    _reset(created=_at(2026, 12, 23))
    # An amount the column can't hold stands for any failure while saving.
    failed = False
    try:
        _history(_at(2026, 12, 23), amount="1000000000000000")
    except (InvalidOperation, DataError):
        failed = True
    assert failed and _months() == {"2026-11": "115.105000"}, \
        f"a statement that can't be saved must not pass silently, got {_months()}"
    assert AWSCostRead.objects.get(kind="history").requests == 1, "what it cost is still recorded"
    assert not AWSCostRead.objects.filter(kind="history", ok=True).exists(), \
        "a read that saved no months must not count towards the two"


@th.django_unit_test("statements: a hole or an unfinished month is asked for again, once a week")
def test_history_asks_again(opts):
    from mojo.apps.aws.models import AWSCostMonth

    def settled():
        _reset(created=_at(2026, 12, 9))
        _history(_at(2026, 12, 9))
        _history(_at(2026, 12, 16))

    settled()
    AWSCostMonth.objects.filter(month="2026-05").delete()
    assert _history(_at(2026, 12, 22)) is None, "a hole does not break the once-a-week rule"
    assert _history(_at(2026, 12, 23)), "a hole is asked for again"
    assert "2026-05" in _months(), f"and filled, got {sorted(_months())}"

    settled()
    AWSCostMonth.objects.filter(month="2026-10").update(estimated=True)
    assert _history(_at(2026, 12, 23)), "a month that never became final is asked for again"
    assert _months(estimated=True) == {}, "and is final once AWS says so"

    # An account whose first cost was in June: nothing earlier will ever arrive.
    settled()
    AWSCostMonth.objects.filter(month__lt="2026-06").delete()
    assert _history(_at(2026, 12, 23)) is None, "months from before the account aren't missing"

    # Back after more than a year off, when no saved month is recent enough to
    # stand next to the missing ones.
    _saved(_at(2028, 2, 20), clients=_past_clients())
    assert _history(_at(2028, 2, 20)), "the months missed while reading was off are asked for"
    assert {"2027-01", "2027-12", "2028-01"} <= set(_months()), \
        f"as far back as AWS goes, got {sorted(_months())}"


@th.django_unit_test("statements: once the past year is read twice, a final statement never changes")
def test_final_statement_is_kept(opts):
    from mojo.apps.aws.models import AWSCostMonth

    _reset(created=_at(2026, 12, 9))
    _history(_at(2026, 12, 9), amount="10")
    _history(_at(2026, 12, 16), amount="20")
    assert _months()["2026-03"] == "21.000000", \
        f"the first answer may be short, so the second one replaces it, got {_months()}"
    AWSCostMonth.objects.filter(month="2026-05").delete()
    AWSCostMonth.objects.filter(month="2026-06").update(estimated=True)
    _history(_at(2026, 12, 23), amount="30")
    saved = _months()
    assert (saved["2026-05"], saved["2026-06"]) == ("31.000000", "31.000000"), \
        f"the missing and the unfinished month take the new answer, got {saved}"
    assert saved["2026-03"] == "21.000000", \
        f"a statement someone may have printed as final stays as it was, got {saved}"


@th.django_unit_test("statements: a failed or empty answer leaves every statement as it was")
def test_failures_keep_statements(opts):
    from mojo.apps.aws.services import costs

    _reset(created=_at(2026, 12, 9))
    _history(_at(2026, 12, 9))
    before, page = _months(), costs.summary(today=TODAY, settings_get=_on)

    refused = _history(_at(2026, 12, 16), clients=_clients(cost=_error("AccessDeniedException", "no")))
    assert (refused.ok, refused.reason, refused.requests) == (False, "denied", 1), \
        f"the refusal is recorded and was paid for, got {refused.reason}"
    after = costs.summary(today=TODAY, settings_get=_on)
    assert after == dict(page, requests_this_month=page["requests_this_month"] + 1), \
        f"a failed history read changes nothing on the page but what was spent, got {after}"
    assert _history(_at(2026, 12, 17)) is None, "a failed read isn't repeated the next day either"
    every = [f"2025-{n:02d}" for n in (11, 12)] + [f"2026-{n:02d}" for n in range(1, 13)]
    empty = _history(_at(2026, 12, 23), missing=every)
    assert (empty.ok, empty.reason) == (False, "data_not_ready"), \
        f"an answer without a month is not one of the two good reads, got {empty.reason}"
    _saved(_at(2026, 12, 24), clients=_clients(cost=_error("DataUnavailableException")))
    _saved(_at(2026, 12, 25), clients=_past_clients(missing=("2026-11",)))
    assert _months() == before, f"no statement may be lost or emptied, got {_months()}"
    assert _history(_at(2026, 12, 30)), "with one good read so far, the second is still owed"


@th.django_unit_test("statements: the costs answer lists every month without its services")
def test_statement_list(opts):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext
    from mojo.apps.aws.models import AWSCostMonth, AWSCostRead
    from mojo.apps.aws.services import costs

    _reset()
    assert costs.summary(today=TODAY, settings_get=_on)["statements"] == [], \
        "nothing saved is an empty list, so a page can tell it from an older server"
    assert costs.statement("2026-11") == {"account_id": None, "statement": None}, \
        "nothing was ever read, so there is no account to name"

    daily = _saved(_at(2026, 12, 9))
    _history(_at(2026, 12, 9), estimated=("2026-10",))
    AWSCostMonth.objects.create(
        account_id="999999999999", month="2026-09", cost=1, credits=0,
        through=datetime.date(2026, 9, 30))
    with CaptureQueriesContext(connection) as queries:
        data = costs.summary(today=TODAY, settings_get=_on)
    months = [row["month"] for row in data["statements"]]
    assert months == sorted(months, reverse=True) and len(months) == 13, \
        f"every month of this account, newest first, got {months}"
    assert data["statements"][:2] == [
        {"month": "2026-11", "cost": "115.105000", "estimated": False},
        {"month": "2026-10", "cost": "11.000000", "estimated": True}], \
        f"only what a list needs, got {data['statements'][:2]}"
    assert data["statements"][0]["cost"] == data["previous"]["cost"], \
        "the list and the costs page show the same total"
    listing = [q["sql"] for q in queries if AWSCostMonth._meta.db_table in q["sql"]]
    assert len(listing) == 1 and "services" not in listing[0], \
        f"one query, and no month's services are loaded for the list, got {listing}"
    assert (data["read_at"], data["requests_this_month"]) == (int(daily.created.timestamp()), 3), \
        f"a history read is paid for but is never the page's own read, got {data['read_at']}"
    assert AWSCostRead.objects.count() == 2, "listing asks AWS nothing"


@th.django_unit_test("statements: one month carries its services, and an unknown month is null")
def test_statement(opts):
    from mojo.apps.aws.services import costs

    _reset(created=_at(2026, 12, 23))
    assert costs.statement("2026-11") == {"account_id": ACCOUNT, "statement": {
        "month": "2026-11", "currency": "USD", "cost": "115.105000", "credits": "-21.500000",
        "through": "2026-11-30", "estimated": False, "services": [
            {"service": "Amazon EC2", "cost": "100.100000"},
            {"service": "AWS Support", "cost": "10.000000"},
            {"service": "Tax", "cost": "5.005000"}]}}, \
        f"a statement is the whole month, tax included, got {costs.statement('2026-11')}"
    for month in ("2026-12", "2023-03", "2026-13", "2026-1", "november", "2026-11\x00", "2026-11\n"):
        assert costs.statement(month) == {"account_id": ACCOUNT, "statement": None}, \
            f"{month!r} has no statement and must say so, got {costs.statement(month)}"


# ── when it runs, and who may look ──────────────────────────────────────────

@th.django_unit_test("costs: the daily job is off by default and can't pay twice")
def test_daily_job(opts):
    from mojo.apps.aws import cronjobs
    from mojo.decorators.cron import schedule
    from mojo.helpers import dates

    specs = [spec for spec in schedule.scheduled_functions
             if spec["func"].__module__ == "mojo.apps.aws.cronjobs"
             and spec["func"].__name__ == "check_costs"]
    assert [(s["minutes"], s["hours"], s["days"], s["months"], s["weekdays"]) for s in specs] == [
        ("40", "14", "*", "*", "*")], f"one read a day, registered once, got {specs}"

    with th.capture_publishes(lambda call: call["func"] == cronjobs.COSTS_JOB) as calls:
        cronjobs.check_costs(settings_get=_off)
        assert calls == [], f"nothing may be read, or paid for, until it is turned on; got {calls}"
        cronjobs.check_costs(settings_get=_on)
    assert len(calls) == 1, f"turned on, it publishes one job, got {calls}"
    assert (calls[0]["channel"], calls[0]["max_retries"], calls[0]["idempotency_key"]) == (
        "cleanup", 0, f"aws-costs:{dates.utcnow().date().isoformat()}"), \
        f"the day's key and no retries are what stop a second charge, got {calls[0]}"


@th.django_unit_test("costs: only a real yes in the config starts paid reads")
def test_enabled_is_a_real_boolean(opts):
    from mojo.apps.aws.services import costs
    from mojo.helpers.settings.helper import SettingsHelper

    # A private helper with its own values, so the shared settings stay untouched.
    for value, expected in ((True, True), ("true", True), (False, False), ("False", False),
                            ("off", False), ("False  # 60c a month", False)):
        local = SettingsHelper({"AWS_COSTS_ENABLED": value})
        assert costs.enabled(local.get_static) is expected, \
            f"{value!r} should read as {expected}, because yes means AWS charges"


@th.django_unit_test("costs: the job reads and logs once when on, and pays nothing when off")
def test_job(opts):
    from mojo.apps.aws import asyncjobs
    from mojo.apps.aws.models import AWSCostRead

    _reset()
    job, clients = mock.Mock(), _clients()
    assert asyncjobs.read_costs(job, settings_get=_off, clients=clients) == "disabled", \
        "a job started some other way must respect the setting too"
    assert clients["ce"].get_cost_and_usage.call_count == 0 and not AWSCostRead.objects.exists(), \
        "nothing may be paid for or saved while reading is off"

    failing = _clients(cost=_error("AccessDeniedException", f"arn:aws:iam::{ACCOUNT}:user/x may not"))
    assert asyncjobs.read_costs(job, settings_get=_on, clients=failing) == "failed (denied)", \
        "a failed read ends the job with its reason instead of raising, so it is never retried"
    logged = " ".join(str(call.args[0]) for call in job.add_log.call_args_list)
    assert "1 paid request" in logged and ACCOUNT not in logged, \
        f"the job log says what was spent and nothing AWS said, got {logged}"
    assert AWSCostRead.objects.get().reason == "denied", "the failed attempt is saved"

    # The job runs on the real clock, so these clients answer for any month.
    _reset()
    job, clients = mock.Mock(), _past_clients()
    assert asyncjobs.read_costs(job, settings_get=_on, clients=clients) == "saved", "a good day"
    paid = clients["ce"].get_cost_and_usage.call_count + clients["ce"].get_cost_forecast.call_count
    assert paid == 3 == sum(AWSCostRead.objects.values_list("requests", flat=True)), \
        f"the first day pays for the past year too, and records it, got {paid}"
    logged = " ".join(str(call.args[0]) for call in job.add_log.call_args_list)
    assert "past year saved with 1 paid request" in logged, f"the log says so, got {logged}"
    clients = _past_clients()
    asyncjobs.read_costs(mock.Mock(), settings_get=_on, clients=clients)
    paid = clients["ce"].get_cost_and_usage.call_count + clients["ce"].get_cost_forecast.call_count
    assert paid == 2, f"a normal day still makes two paid requests, got {paid}"

    AWSCostRead.objects.filter(kind="history").delete()
    clients = _clients(cost=_error("AccessDeniedException", "no"))
    asyncjobs.read_costs(mock.Mock(), settings_get=_on, clients=clients)
    assert clients["ce"].get_cost_and_usage.call_count == 1, \
        "the past year is owed, but not asked for on a day the daily read is refused"


@th.django_unit_test("costs: only the global AWS permission opens the endpoint, and it reads nothing from AWS")
def test_endpoint_access(opts):
    from mojo.apps.aws.models import AWSCostRead

    _reset(created=datetime.datetime.now(datetime.timezone.utc))
    opts.client.logout()
    resp = opts.client.get("/api/aws/costs")
    assert resp.status_code in (401, 403), f"anonymous must be refused, got {resp.status_code}"
    opts.client.login(OUTSIDER, PWORD)
    resp = opts.client.get("/api/aws/costs")
    assert resp.status_code == 403, f"a user without manage_aws must be refused, got {resp.status_code}"
    opts.client.logout()

    opts.client.login(VIEWER, PWORD)
    before = AWSCostRead.objects.count()
    for _ in range(2):
        resp = opts.client.get("/api/aws/costs")
        assert resp.status_code == 200, f"manage_aws opens the page, got {resp.status_code}"
    data = resp.response.data
    assert data.account_id == ACCOUNT, f"the saved read is what is served, got {data}"
    assert (data.enabled, data.reason) == (False, "disabled"), \
        f"the test install never turned reading on, got {data}"
    assert AWSCostRead.objects.count() == before, "opening or refreshing the page must read nothing"
    opts.client.logout()


@th.django_unit_test("statements: only the global AWS permission opens one, never a group's API key")
def test_statement_access(opts):
    from mojo.apps.account.models import ApiKey, Group
    from mojo.apps.aws.models import AWSCostRead

    _reset(created=_at(2026, 12, 23))
    url = "/api/aws/costs/statements/2026-11"
    opts.client.logout()
    assert opts.client.get(url).status_code in (401, 403), "anonymous must be refused"
    opts.client.login(OUTSIDER, PWORD)
    assert opts.client.get(url).status_code == 403, "a user without manage_aws must be refused"
    opts.client.logout()

    Group.objects.filter(name="aws_costs_group").delete()
    group = Group.objects.create(name="aws_costs_group", kind="organization")
    try:
        _, token = ApiKey.create_for_group(
            group=group, name="aws_costs_key", permissions={"manage_aws": True})
        opts.client.is_authenticated = True
        opts.client.bearer, opts.client.access_token = "apikey", token
        resp = opts.client.get(url)
        assert resp.status_code == 403, \
            f"a group's key must not open the installation's bill, got {resp.status_code}"
    finally:
        opts.client.logout()
        opts.client.bearer = "bearer"
        group.delete()

    opts.client.login(VIEWER, PWORD)
    before = AWSCostRead.objects.count()
    resp = opts.client.get(url)
    assert resp.status_code == 200, f"manage_aws opens a statement, got {resp.status_code}"
    data = resp.response.data
    assert (data.account_id, data.statement.month, data.statement.cost) == (
        ACCOUNT, "2026-11", "115.105000"), f"the saved month is what is served, got {data}"
    resp = opts.client.get("/api/aws/costs/statements/2023-03")
    assert (resp.status_code, resp.response.data.statement) == (200, None), \
        f"a month that isn't saved is an answer, not an error, got {resp.status_code}"
    assert AWSCostRead.objects.count() == before, "opening a statement must read nothing from AWS"
    opts.client.logout()


@th.django_unit_test("costs: the generic model tools can't reach the saved reads or statements")
def test_no_generic_access(opts):
    from mojo.apps.assistant.services.tools import models as model_tools
    from mojo.apps.aws import models

    for name in ("AWSCostRead", "AWSCostMonth"):
        assert getattr(models, name).get_rest_meta_prop("NO_REST", False) is True, \
            f"the endpoints must be the only way into {name}"
        model, error = model_tools._resolve_model("aws", name)
        assert model is None and error, f"the assistant's model tools must refuse {name}, got {model}"


@th.django_unit_test("costs: serving the summary needs no AWS keys")
def test_summary_needs_no_keys(opts):
    from mojo.apps.aws.services import costs

    asked = []

    def record(name, default=None, kind=None):
        asked.append(name)
        return default

    costs.summary(today=TODAY, settings_get=record)
    assert asked == ["AWS_COSTS_ENABLED"], \
        f"serving reads one setting and never the AWS keys, got {asked}"
