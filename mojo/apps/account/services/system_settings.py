"""Protected installation settings used by the System Setup control plane.

These values deliberately do not share the generic ``Setting`` write path.
They influence platform ownership or global routing and may only be changed by
the dedicated service after proving the actor is a live, literal User
superuser.
"""

import json
import copy
import re
import uuid
from urllib.parse import urlsplit, urlunsplit

from django.db import transaction
from django.utils import timezone

from mojo import errors as merrors
from mojo.helpers import logit
from mojo.helpers.settings import settings


BASE_URL = "BASE_URL"
INSTALLATION_UUID = "MOJO_INSTALLATION_UUID"
INSTALLATION_SLUG = "MOJO_INSTALLATION_SLUG"
MONITORING_TOPICS = "AWS_CLOUDWATCH_ALARM_TOPIC_ARNS"
EXPECTED_EDGE_TOPOLOGY = "EDGE_EXPECTED_TOPOLOGY"
AUTH_CONFIG = "AUTH_CONFIG"
HEALTH_PUBLICATION_STATE = "MOJO_HEALTH_PUBLICATION_STATE"
LLM_GROUP_CAPS = "LLM_GROUP_CAPS"

_PROTECTED = {}
_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9-]{2,62}$")


def register_protected_setting(key, validator=None):
    """Register a global Setting key that generic writes must refuse."""
    if not isinstance(key, str) or not key.strip():
        raise ValueError("protected setting key must be a non-empty string")
    _PROTECTED[key] = validator


def protected_keys():
    return tuple(sorted(_PROTECTED))


def is_protected_setting(key):
    return key in _PROTECTED


def require_system_admin(actor):
    """Return a fresh User row or fail closed for non-person/admin actors."""
    from mojo.apps.account.models import User

    if not isinstance(actor, User) or not actor.pk:
        raise merrors.PermissionDeniedException("System Setup requires a superuser")
    current = User.objects.filter(
        pk=actor.pk, is_active=True, is_superuser=True).first()
    if current is None:
        raise merrors.PermissionDeniedException("System Setup requires an active superuser")
    return current


def can_system_admin(actor):
    """Advisory twin of require_system_admin, for capability advertisement.

    A plain attribute read, deliberately no per-request query: the writer's own
    re-read stays the authority, so a superuser deactivated since this response
    was built is still refused at write time. Keep the two in lockstep — a
    capability that outruns the writer advertises an editor that 403s.
    """
    return bool(getattr(actor, "is_superuser", False))


def validate_base_url(value):
    """Return one canonical public HTTPS origin suitable for BASE_URL."""
    if not isinstance(value, str):
        raise ValueError("BASE_URL must be an HTTPS origin")
    value = value.strip()
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise ValueError("BASE_URL contains an invalid hostname or port")
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        raise ValueError("BASE_URL must use https and include a hostname")
    if parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ValueError("BASE_URL cannot contain credentials, a query, or a fragment")
    if parsed.path not in ("", "/"):
        raise ValueError("BASE_URL must not include a path")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host or host == "localhost" or host.endswith(".localhost"):
        raise ValueError("BASE_URL must use a public hostname")
    try:
        import ipaddress
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None and not address.is_global:
        raise ValueError("BASE_URL cannot use a private or local IP address")
    if address is None:
        try:
            ascii_host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise ValueError("BASE_URL contains an invalid hostname")
        labels = ascii_host.split(".")
        if len(labels) < 2 or any(
                not label or len(label) > 63 or
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in labels):
            raise ValueError("BASE_URL must use a valid public hostname")
        host = ascii_host
    display_host = f"[{host}]" if ":" in host else host
    netloc = display_host if port in (None, 443) else f"{display_host}:{port}"
    return urlunsplit(("https", netloc, "", "", ""))


def validate_browser_origin(value):
    """Return a canonical HTTP(S) browser origin, including local bootstrap."""
    if not isinstance(value, str):
        raise ValueError("Origin header is required")
    try:
        parsed = urlsplit(value.strip())
        port = parsed.port
    except ValueError:
        raise ValueError("Origin contains an invalid hostname or port")
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError("Origin must be an HTTP(S) origin")
    if (parsed.username or parsed.password or parsed.query or parsed.fragment or
            parsed.path not in ("", "/")):
        raise ValueError("Origin must not contain credentials, a path, query, or fragment")
    host = (parsed.hostname or "").lower().rstrip(".")
    if not host:
        raise ValueError("Origin must include a hostname")
    try:
        import ipaddress
        ipaddress.ip_address(host)
    except ValueError:
        try:
            host = host.encode("idna").decode("ascii")
        except UnicodeError:
            raise ValueError("Origin contains an invalid hostname")
        if any(
                not label or len(label) > 63 or
                not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
                for label in host.split(".")):
            raise ValueError("Origin contains an invalid hostname")
    default_port = 443 if parsed.scheme.lower() == "https" else 80
    display_host = f"[{host}]" if ":" in host else host
    netloc = display_host if port in (None, default_port) else f"{display_host}:{port}"
    return urlunsplit((parsed.scheme.lower(), netloc, "", "", ""))


def _validate_string(key, value):
    if not isinstance(value, str) or not value.strip():
        raise ValueError(f"{key} must be a non-empty string")
    return value.strip()


def _validate_slug(key, value):
    value = _validate_string(key, value).lower()
    if not _SLUG_RE.fullmatch(value):
        raise ValueError(f"{key} must be 3-63 lowercase letters, digits, or hyphens")
    return value


def _validate_list(key, value):
    if not isinstance(value, list) or not all(
            isinstance(item, str) and item.strip() for item in value):
        raise ValueError(f"{key} must be a JSON list of non-empty strings")
    return [item.strip() for item in value]


def _validate_topology(key, value):
    if not isinstance(value, dict):
        raise ValueError(f"{key} must be a JSON object")
    nodes = value.get("nodes", [])
    pools = value.get("pools", [])
    if not isinstance(nodes, list) or not isinstance(pools, list):
        raise ValueError(f"{key} nodes and pools must be lists")
    clean_nodes = _validate_list(key, nodes) if nodes else []
    clean_pools = _validate_list(key, pools) if pools else []
    return {"nodes": sorted(set(clean_nodes)), "pools": sorted(set(clean_pools))}


def _normalize_value(key, value):
    validator = _PROTECTED.get(key)
    if validator is None and key not in _PROTECTED:
        raise merrors.ValueException(f"{key} is not an allowlisted system setting")
    if validator is None:
        return value
    try:
        return validator(key, value)
    except ValueError as exc:
        raise merrors.ValueException(str(exc))


def get_value(key, default=None):
    from mojo.apps.account.models import Setting
    value, found = Setting.get_from_db(key)
    if not found:
        return default
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
        except (json.JSONDecodeError, TypeError):
            return value
        if isinstance(parsed, (dict, list, bool, int, float, type(None))):
            return parsed
    return value


def set_value(actor, key, value):
    """Persist one protected global setting through the only allowed writer."""
    actor = require_system_admin(actor)
    if key in (INSTALLATION_UUID, INSTALLATION_SLUG, HEALTH_PUBLICATION_STATE):
        raise merrors.PermissionDeniedException(
            "Installation identity can only be created by its initializer")
    return _store(key, _normalize_value(key, value))


def _store(key, normalized):
    """Write one protected global row. Callers own the authorization check."""
    from mojo.apps.account.models import Setting

    with transaction.atomic():
        # A protected row may not exist yet, so lock one stable row shared by
        # every administrator before looking it up. Before migration 0055
        # (#8201) PostgreSQL let two global rows share a key, because NULLs
        # are not equal in Setting's unique_together constraint.
        from mojo.apps.account.models import User
        User.objects.select_for_update().order_by("pk").first()
        row = Setting.objects.select_for_update().filter(key=key, group=None).first()
        if row is None:
            row = Setting(key=key, group=None, is_secret=False)
            row.set_value(normalized)
            # Protected rows intentionally bypass Setting.save(): that method
            # refuses every protected write. This bulk primitive is private to
            # the dedicated allowlisted service and exposes no model flag a
            # generic caller can forge.
            Setting.objects.bulk_create([row])
        else:
            serialized = normalized if isinstance(normalized, str) else json.dumps(normalized)
            Setting.objects.filter(pk=row.pk).update(
                value=serialized, is_secret=False, mojo_secrets=None,
                modified=timezone.now())
            row.value = serialized
            row.is_secret = False
            row.mojo_secrets = None
        transaction.on_commit(row.push_to_cache)
    return normalized


# The protected keys whose value is a list AND is also read through the
# deployment-file plane. Only these may be merged by merge_protected_list.
MERGEABLE_LIST_KEYS = frozenset({MONITORING_TOPICS})


def _coerce_list(value):
    """Normalize either plane's stored shape into a list of clean strings."""
    if value is None:
        return []
    if isinstance(value, str):
        # A deployment file may hold a bare quoted string (the shape the tofu
        # django_conf_fragment emits) or a comma-separated list.
        return [item.strip() for item in value.split(",") if item.strip()]
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return []


def _valid_items(key, items):
    """Split candidates by the registered validator into (kept, dropped).

    Deliberately never raises: a typo in an operator's ``django.conf`` must not
    fail the whole reconciliation. The bad entry is dropped and reported.
    """
    validator = _PROTECTED.get(key)
    kept = []
    dropped = []
    for item in items:
        if item in kept or item in dropped:
            continue
        if validator is None:
            kept.append(item)
            continue
        try:
            cleaned = validator(key, [item])
        except Exception:
            dropped.append(item)
            continue
        if isinstance(cleaned, list) and len(cleaned) == 1 and cleaned[0]:
            kept.append(cleaned[0])
        else:
            dropped.append(item)
    return kept, dropped


def merge_protected_list(actor, key, additions):
    """Union a protected LIST setting across both planes, then persist it.

    Protected settings live on two planes. ``settings.get`` — which the runtime
    readers use — prefers a database row's *whole* value over the deployment
    file, while :func:`get_value` reads the database only. So a caller that
    reads with :func:`get_value`, appends, and writes back silently orphans a
    value that was configured in ``var/django.conf`` with no row behind it.
    This merges both planes so a file-configured entry survives, and so an
    installation already shadowed by an earlier write heals on the next one.

    Union-always is safe because nothing in the codebase can shrink one of
    these lists: every other write path refuses a protected key.

    Scope is deliberately narrow. ``validator(key, [item])`` is only meaningful
    for a list-valued protected setting, so this is NOT a general protected
    setting merge — see :data:`MERGEABLE_LIST_KEYS`.

    Returns ``(merged_value, recovered)``, where ``recovered`` names the
    deployment-file entries the stored row was missing.
    """
    if key not in MERGEABLE_LIST_KEYS:
        raise merrors.ValueException(
            f"{key} is not a mergeable protected list setting")
    # get_value, not settings.get: a stale Redis entry must never drive a write.
    # set_value pushes to cache on commit, so the cache is a subset of the row.
    stored = _coerce_list(get_value(key, None))
    deployed = _coerce_list(_static_value(key, [], kind="list"))
    kept, dropped = _valid_items(key, stored + deployed + _coerce_list(additions))
    if dropped:
        # One pre-formatted string: logit's module-level helpers forward *args
        # straight to logging, where a second positional becomes a format
        # argument and the whole record is dropped.
        logit.warning(
            f"{key}: dropped invalid allowlist entries {sorted(set(dropped))}")
    merged = sorted(set(kept))
    recovered = sorted((set(deployed) & set(kept)) - set(stored))
    set_value(actor, key, merged)
    return merged, recovered


AUTH_SAFE_PATHS = {
    "theme.app_title", "theme.auth_provider_name", "theme.logo_url",
    "theme.favicon_url", "theme.hero_image_url", "theme.hero_image_url_light",
    "theme.hero_image_url_dark", "theme.hero_headline", "theme.hero_subheadline",
    "theme.hero_image_position", "theme.back_to_website_label", "theme.layout",
    "theme.appearance", "theme.accent_color", "theme.custom_css",
    "login.heading", "login.supporting_copy", "login.methods",
    "registration.enabled", "registration.methods",
    "registration.passkey_prompt",
}


def set_auth_safe_fields(actor, patch):
    """Merge allowlisted presentation fields without replacing AUTH_CONFIG.

    The system login page is ordinary admin configuration, like a group's:
    global manage_settings or admin (or a superuser) may edit it.
    """
    from mojo.apps.account.services.admin_settings import require_catalog_writer
    require_catalog_writer(actor)
    if not isinstance(patch, dict) or not patch:
        raise merrors.ValueException("settings patch must be a non-empty object")
    unknown = set(patch) - AUTH_SAFE_PATHS
    if unknown:
        raise merrors.ValueException(
            f"setting is not editable here: {sorted(unknown)[0]}")
    current = get_value(AUTH_CONFIG, {})
    if not isinstance(current, dict):
        raise merrors.ValueException("Stored AUTH_CONFIG is not an object")
    candidate = copy.deepcopy(current)
    for path, value in patch.items():
        section, name = path.split(".", 1)
        bucket = candidate.setdefault(section, {})
        if not isinstance(bucket, dict):
            raise merrors.ValueException(f"Stored AUTH_CONFIG.{section} is not an object")
        bucket[name] = value
    from mojo.apps.account.services import auth_config
    auth_config.validate_auth_config(candidate, stored=current)
    login = candidate.get("login") or {}
    login_methods = login.get(
        "methods", auth_config.DEFAULT_AUTH_CONFIG["login"]["methods"])
    if "password" not in login_methods:
        raise merrors.ValueException(
            "AUTH_CONFIG must retain password login for administrative recovery")
    registration = candidate.get("registration") or {}
    registration_enabled = registration.get(
        "enabled", auth_config.DEFAULT_AUTH_CONFIG["registration"]["enabled"])
    if not isinstance(registration_enabled, bool):
        raise merrors.ValueException("AUTH_CONFIG registration.enabled must be boolean")
    registration_methods = registration.get(
        "methods", auth_config.DEFAULT_AUTH_CONFIG["registration"]["methods"])
    if registration_enabled and not registration_methods:
        raise merrors.ValueException(
            "AUTH_CONFIG must retain a registration method while registration is enabled")
    return _store(AUTH_CONFIG, _normalize_value(AUTH_CONFIG, candidate))


def _validate_identity_pair(current_uuid, current_slug):
    if bool(current_uuid) != bool(current_slug):
        raise merrors.ValueException("Stored installation identity is incomplete")
    if not current_uuid:
        return None
    try:
        identity = str(uuid.UUID(str(current_uuid)))
    except (ValueError, TypeError, AttributeError):
        raise merrors.ValueException("Stored installation UUID is invalid")
    try:
        slug = _validate_slug(INSTALLATION_SLUG, current_slug)
    except ValueError as exc:
        raise merrors.ValueException(str(exc))
    return {"uuid": identity, "slug": slug}


def _static_value(key, default=None, kind=None):
    """Read static configuration through a module-local test seam.

    The seam is module-local on purpose: patching ``django.conf.settings``
    instead is process-global, and test modules run as threads in one process.
    """
    return settings.get_static(key, default, kind=kind)


def _initialize_identity(actor):
    """Create the immutable identity under the shared protected-setting lock."""
    actor = require_system_admin(actor)
    with transaction.atomic():
        from mojo.apps.account.models import User
        from mojo.apps.account.models import Setting
        User.objects.select_for_update().order_by("pk").first()
        current_uuid = get_value(INSTALLATION_UUID)
        current_slug = get_value(INSTALLATION_SLUG)
        existing = _validate_identity_pair(current_uuid, current_slug)
        if existing:
            return existing

        identity = str(uuid.uuid4())
        configured = str(_static_value("AWS_MONITORING_NAME", "")).strip().lower()
        slug = configured or f"mojo-{identity.replace('-', '')[:12]}"
        slug = _validate_slug(INSTALLATION_SLUG, slug)
        rows = []
        for key, value in ((INSTALLATION_UUID, identity), (INSTALLATION_SLUG, slug)):
            row = Setting(key=key, group=None, is_secret=False)
            row.set_value(value)
            rows.append(row)
        Setting.objects.bulk_create(rows)
        for row in rows:
            transaction.on_commit(row.push_to_cache)
        return _validate_identity_pair(identity, slug)


def read_installation_identity():
    """Read and validate frozen ownership identity without creating it."""
    return _validate_identity_pair(
        get_value(INSTALLATION_UUID), get_value(INSTALLATION_SLUG))


def installation_identity(actor):
    """Validate or create the immutable ownership identity."""
    actor = require_system_admin(actor)
    current = read_installation_identity()
    return current or _initialize_identity(actor)


def _validate_llm_group_caps(key, value):
    from mojo.apps.account.services.llm_safety import validate_group_caps
    return validate_group_caps(value)


def _register_defaults():
    register_protected_setting(BASE_URL, lambda key, value: validate_base_url(value))
    # Per-group AI caps: refused by every generic writer in every scope, so a
    # group's own settings manager can never raise its group's cap.
    # llm_safety.set_group_caps is the writer.
    register_protected_setting(LLM_GROUP_CAPS, _validate_llm_group_caps)
    register_protected_setting(INSTALLATION_UUID, _validate_string)
    register_protected_setting(INSTALLATION_SLUG, _validate_slug)
    register_protected_setting(MONITORING_TOPICS, _validate_list)
    register_protected_setting(EXPECTED_EDGE_TOPOLOGY, _validate_topology)
    register_protected_setting(AUTH_CONFIG, lambda key, value: value)
    register_protected_setting(HEALTH_PUBLICATION_STATE)


_register_defaults()
