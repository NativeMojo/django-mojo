"""Strict readers for posted values. Anything unexpected is `invalid_field`."""
import datetime
import json
import uuid

import pytz
from django.core.exceptions import ValidationError
from django.core.validators import validate_email
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from mojo.models.rest import REST_TRANSPORT_KEYS
from mojo.apps.billing.errors import BillingError

ADDRESS_KEYS = {"line1", "line2", "city", "region", "postal_code", "country"}
MAX_EXTRA_EMAILS = 20
MAX_DETAIL_BYTES = 4096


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


def pk(value, name="id"):
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) < 20:
        value = int(value)
    return _whole(value, name)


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
        if getattr(row, field.attname) is None and field.has_default() and not field.null:
            setattr(row, field.attname, field.get_default())
    try:
        row.clean_fields(exclude={name for name, f in fields.items() if f.is_relation})
        if "extra_emails" in fields:
            _clean_emails(row.extra_emails)
    except ValidationError as err:
        problems = getattr(err, "message_dict", None) or {"extra_emails": err.messages}
        _bad("; ".join(f"{name}: {' '.join(found)}" for name, found in problems.items()))
    for name in {"address", "billing_address"} & set(fields):
        value = getattr(row, name)
        if not isinstance(value, dict) or set(value) - ADDRESS_KEYS:
            _bad(f"{name} takes only {', '.join(sorted(ADDRESS_KEYS))}")
        if any(not isinstance(v, str) or len(v) > 255 for v in value.values()):
            _bad(f"{name} values must be text of at most 255 characters")
    if "detail" in fields and not _is_small_object(row.detail):
        _bad("detail must be an object of at most 4 KB")
    if "timezone" in fields and row.timezone not in pytz.all_timezones_set:
        _bad("timezone is not known")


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
