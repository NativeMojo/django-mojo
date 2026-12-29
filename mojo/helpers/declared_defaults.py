"""Defaults an app declares in code and a framework reader applies at read time.

An app that needs a sensible starting value on somebody else's configurable
surface declares it from ``AppConfig.ready()``. Nothing is stored, so an
upgrade needs no data change and a stored value always wins. What "stored" and
"cleared" mean belongs to the reader of each kind.

Kinds in use:

- ``metrics.view_perms``: key is a metrics account, value the permissions that
  may read it (see ``mojo.apps.metrics.redis_metrics.view_perms_state``).

This module imports no app: the owner of the data declares, the reader reads.
"""
from collections import namedtuple

from django.core.exceptions import ImproperlyConfigured

DeclaredDefault = namedtuple("DeclaredDefault", "value owner platform_only")

_DEFAULTS = {}


def declare(kind, key, value, *, owner, platform_only=True):
    """Declare the default for ``key`` of ``kind``; ``value`` is kept as a tuple.

    ``platform_only`` marks data that spans every tenant. Declaring the same
    default again is a no-op; a different one raises ``ImproperlyConfigured``.
    """
    value = (value,) if isinstance(value, str) else tuple(value)
    current = _DEFAULTS.get((kind, key))
    if current is None:
        _DEFAULTS[(kind, key)] = DeclaredDefault(value, owner, platform_only)
    elif (current.value, current.platform_only) != (value, platform_only):
        raise ImproperlyConfigured(
            f"{owner} declares a different {kind} default for {key!r} than {current.owner}")


def get(kind, key):
    """The ``DeclaredDefault`` for ``key``, or None."""
    return _DEFAULTS.get((kind, key))


def items(kind=None):
    """``[(kind, key, DeclaredDefault), ...]``, optionally for one kind."""
    return [(k, key, entry) for (k, key), entry in sorted(_DEFAULTS.items())
            if kind is None or k == kind]
