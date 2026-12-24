"""Strict readers for posted values. Anything unexpected is `invalid_field`."""
import datetime
import json
import re
import uuid
from decimal import Decimal

import pytz
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.db.models import JSONField
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from mojo.models.rest import REST_TRANSPORT_KEYS
from mojo.apps.billing.errors import BillingError

ADDRESS_FIELDS = {"address", "billing_address", "shipping_address", "ship_to", "ships_from"}
ADDRESS_KEYS = {"line1", "line2", "city", "region", "postal_code", "country"}
MAX_EXTRA_EMAILS = 20
MAX_DETAIL_BYTES = 4096
MAX_REGIONS = 300
MAX_ORIGINS = 20
REGION = re.compile(r"[A-Z]{2}(-[A-Z0-9]{1,3})?")
MAX_TAX_RATES = 300
MAX_TAX_IDS = 5
MAX_EXCHANGE_RATES = 50
MAX_REMINDERS = 12
PERCENT = re.compile(r"\d{1,3}(\.\d{1,4})?")
EXCHANGE_RATE = re.compile(r"\d{1,9}(\.\d{1,8})?")
CODE = re.compile(r"[A-Z]{3}")
ZERO_RATES = ("no_tax_here", "product_exempt", "zero_rated")     # why a rate can be 0


def _bad(message):
    raise BillingError("invalid_field", message)


def _whole(value, name):
    if isinstance(value, bool) or not isinstance(value, int):
        _bad(f"{name} must be a whole number")
    return value


def amount(value, name="amount"):
    return _whole(value, name)


def revision(value):
    return _whole(value, "expected_revision")


def pk(value, name):
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) < 20:
        value = int(value)
    return _whole(value, name)


def account(request, model, perms="CREATE_PERMS"):
    """The account named in a create. The framework only checked the group in
    the request, so this checks the permission on the account's own group."""
    from mojo.apps.billing.models import BillingAccount
    row = BillingAccount.get_instance_or_404(pk(request.DATA.get("account"), "account"))
    model.rest_check_permission_or_raise(request, perms, model(account=row))
    return row


def flag(value, name):
    if not isinstance(value, bool):
        _bad(f"{name} must be true or false")
    return value


def rows(value, name):
    if value is not None and not isinstance(value, (list, tuple)):
        _bad(f"{name} must be a list")
    return value or []


def decimal(value, name):
    """A number above zero with at most four decimal places."""
    try:
        found = Decimal(str(value))
        if found.is_finite() and 0 < found < 10 ** 10 and found == round(found, 4):
            return found
    except ArithmeticError:
        pass
    _bad(f"{name} must be a number above zero with at most four decimal places")


def day(value, name):
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        return value
    try:
        found = datetime.date.fromisoformat(value)
        if found.isoformat() == value:      # fromisoformat also takes 20261225 and week dates
            return found
    except (TypeError, ValueError):
        pass
    _bad(f"{name} must be YYYY-MM-DD")


def moment(value, name):
    """ISO text with a time zone, or an aware datetime. Returned in UTC.

    Not dates.parse_datetime: it reads `true` or `25` as 1970, and a payment
    hold would then already be over.
    """
    if value is None:
        return None
    try:
        found = value if isinstance(value, datetime.datetime) else parse_datetime(value)
        if found is not None and timezone.is_aware(found):
            return found.astimezone(datetime.timezone.utc)
    except (TypeError, ValueError, OverflowError):
        pass
    _bad(f"{name} must be a date and time with a time zone")


def text(value, name):
    if not isinstance(value, str) or not value.strip():
        _bad(f"{name} is required")
    return value


def request_key(value):
    if value in (None, ""):
        raise BillingError("idempotency_key_required", "idempotency_key is required")
    try:
        return uuid.UUID(str(value)).hex
    except ValueError:
        _bad("idempotency_key must be a UUID")


def only(data, *names):
    """The named keys of `data`. Any other key but the framework's own is refused,
    so a misspelled `hold_until` cannot release goods early."""
    if not isinstance(data, dict):
        _bad("Expected an object")
    unknown = set(data) - set(names) - REST_TRANSPORT_KEYS
    if unknown:
        _bad(f"Unknown field: {', '.join(sorted(map(str, unknown)))}")
    return {name: data[name] for name in names if name in data}


def action(value, *names):
    """Read an action's value. Every action needs a request ID and a revision."""
    data = only(value, "idempotency_key", "expected_revision", *names)
    data["key"] = request_key(data.pop("idempotency_key", None))
    data["expected_revision"] = revision(data.get("expected_revision"))
    return data


def clean(row):
    """Check a row before it is saved, with Django's own field rules."""
    fields = {f.name: f for f in row._meta.concrete_fields}
    for field in fields.values():
        value = getattr(row, field.attname)
        if value is None and field.has_default() and not field.null:
            setattr(row, field.attname, field.get_default())
        if isinstance(value, (list, dict)) and not isinstance(field, JSONField):
            _bad(f"{field.name} cannot be a list or an object")     # Django skips an empty one
    try:
        row.clean_fields(exclude={name for name, f in fields.items() if f.is_relation})
        if "extra_emails" in fields:
            _clean_emails(row.extra_emails)
    except ValidationError as err:
        problems = getattr(err, "message_dict", None) or {"extra_emails": err.messages}
        _bad("; ".join(f"{name}: {' '.join(found)}" for name, found in problems.items()))
    for name in ADDRESS_FIELDS & set(fields):
        value = getattr(row, name)
        if not isinstance(value, dict) or set(value) - ADDRESS_KEYS:
            _bad(f"{name} takes only {', '.join(sorted(ADDRESS_KEYS))}")
        if any(not isinstance(v, str) or len(v) > 255 for v in value.values()):
            _bad(f"{name} values must be text of at most 255 characters")
    if "detail" in fields and not _is_small_object(row.detail):
        _bad("detail must be an object of at most 4 KB")
    if "regions" in fields and not _is_region_list(row.regions):
        _bad("regions must be a list of codes such as US or US-CA")
    if "region" in fields and not REGION.fullmatch(row.region):
        _bad("region must be a code such as US or US-CA")
    if "tax_rates" in fields:
        _clean_taxes(row)
    if "return_origins" in fields and not _is_origin_list(row.return_origins):
        _bad("return_origins must be a list of addresses such as https://app.example.com")
    if "timezone" in fields and row.timezone not in pytz.all_timezones_set:
        _bad("timezone is not known")
    if "reminder_days" in fields:
        row.reminder_days = _reminder_days(row.reminder_days)
        if row.customer_url:
            return_url(row.customer_url, row, "customer_url")


def _reminder_days(value):
    if not isinstance(value, list) or len(value) > MAX_REMINDERS or any(
            isinstance(day, bool) or not isinstance(day, int) or not -90 <= day <= 365 for day in value):
        _bad(f"reminder_days must be a list of at most {MAX_REMINDERS} whole numbers from -90 to 365")
    return sorted(set(value))


def _is_region_list(value):
    return (isinstance(value, list) and len(value) <= MAX_REGIONS and
            all(isinstance(code, str) and REGION.fullmatch(code) for code in value))


def _clean_taxes(row):
    for name, limit, is_right, needs in (
            ("tax_rates", MAX_TAX_RATES, _is_tax_rate,
             "region, name and percent, and for 0 percent a zero_reason"),
            ("tax_ids", MAX_TAX_IDS, lambda each: _is_text(each, ("name", "value")),
             "name and value"),
            ("tax_exchange_rates", MAX_EXCHANGE_RATES, _is_exchange_rate,
             "country, from, to and rate")):
        value = getattr(row, name)
        if not isinstance(value, list) or len(value) > limit or not all(map(is_right, value)):
            _bad(f"{name} must be a list of at most {limit}, each with {needs}, all as text")


def _is_text(value, needed, optional=()):
    """An object with some text under each of `needed`, and maybe under `optional`."""
    return (isinstance(value, dict) and set(needed) <= set(value) <= {*needed, *optional}
            and all(isinstance(each, str) and len(each) <= 64 for each in value.values())
            and all(value[name].strip() for name in needed))


def _is_tax_rate(value):
    if not isinstance(value, dict) or not isinstance(value.get("reverse_charge", False), bool):
        return False
    words = {name: each for name, each in value.items() if name != "reverse_charge"}
    if not (_is_text(words, ("region", "name", "percent"), ("category", "zero_reason"))
            and REGION.fullmatch(words["region"]) and PERCENT.fullmatch(words["percent"])):
        return False
    percent = Decimal(words["percent"])
    return percent <= 100 and (percent > 0 or words.get("zero_reason") in ZERO_RATES)


def _is_exchange_rate(value):
    return bool(_is_text(value, ("country", "from", "to", "rate"))
                and re.fullmatch("[A-Z]{2}", value["country"]) and CODE.fullmatch(value["from"])
                and CODE.fullmatch(value["to"]) and EXCHANGE_RATE.fullmatch(value["rate"])
                and Decimal(value["rate"]) > 0)


def _is_origin_list(value):
    from mojo.apps.account.services.redirect_allowlist import matches_allowlist
    return (isinstance(value, list) and len(value) <= MAX_ORIGINS and
            all(isinstance(entry, str) and entry.startswith(("https://", "http://"))
                and matches_allowlist(entry, [entry], source="billing") for entry in value))


def return_url(value, issuer, name="return_url"):
    """An address a customer is sent back to. Only the issuer's own pages, and the
    page of our pay links."""
    from mojo.apps.account.services.redirect_allowlist import matches_allowlist
    from mojo.apps.billing.services import links
    if value and value == links.own_page():
        return value
    if not isinstance(value, str) or len(value) > 2000 or not matches_allowlist(
            value, issuer.return_origins, source="billing"):
        _bad(f"{name} is not one of the issuer's return_origins")
    return value


def _is_small_object(value):
    try:                                # PostgreSQL refuses NaN and Infinity in JSON
        return (isinstance(value, dict) and
                len(json.dumps(value, allow_nan=False).encode()) <= MAX_DETAIL_BYTES)
    except ValueError:
        return False


def _clean_emails(emails):
    if not isinstance(emails, list) or len(emails) > MAX_EXTRA_EMAILS:
        _bad(f"extra_emails must be a list of at most {MAX_EXTRA_EMAILS}")
    for email in emails:
        if not isinstance(email, str):
            _bad("extra_emails takes only text addresses")
        validate_email(email)
    if len({email.lower() for email in emails}) != len(emails):
        _bad("extra_emails has a repeat")
