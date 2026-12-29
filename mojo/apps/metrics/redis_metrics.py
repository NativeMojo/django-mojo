from . import gauges, utils
from mojo.helpers import declared_defaults, redis, dates
from mojo.helpers.settings import settings
import datetime
from objict import objict, nobjict

# =========================
# Hash-slot tagging helpers
# =========================

# redis-py's scan_iter defaults to COUNT 10 — one network round trip per ten
# keys. The metrics keyspace is the largest one this process owns (a
# long-lived install accumulates tens of thousands of permanent `perm:`
# keys), so the default turns every sweep below into thousands of round
# trips. Measured on a 74,734-key db: 0.885s at COUNT 10, 0.023s at 1000.
_SCAN_COUNT = 1000


def _tag(account: str) -> str:
    """Constant hash tag per account so all that account's keys share one slot."""
    # Anything inside {...} is the cluster hash-tag.
    return f"{{mets:{account}}}"

def tkey(account: str, key: str) -> str:
    """Prefix a key with the account tag if not already tagged."""
    if key.startswith("{"):
        return key
    return f"{_tag(account)}:{key}"

def tkeys(account: str, keys):
    return [tkey(account, k) for k in keys]


# ==================================
# Cluster-safe multi-key read helper
# ==================================

def mget_any(r, keys):
    """
    Cluster-safe MGET that preserves order:
      - Standalone: r.mget(keys)
      - Cluster: if keys span slots, run MGET per slot and stitch results
    """
    if not keys:
        return []
    try:
        return r.mget(keys)
    except Exception as e:
        msg = str(e)
        if ("same key slot" not in msg) and ("CROSSSLOT" not in msg):
            # Not a slot error; surface it.
            raise

    # Fallback path for cluster: group keys by slot and scatter/gather.
    try:
        from redis.cluster import keyslot
    except Exception:
        # Old redis-py without cluster helpers: re-raise original
        raise

    groups = {}
    for idx, k in enumerate(keys):
        groups.setdefault(keyslot(k), []).append((idx, k))

    out = [None] * len(keys)
    for items in groups.values():
        idxs, ks = zip(*items)
        vals = r.mget(list(ks))
        for i, v in zip(idxs, vals):
            out[i] = v
    return out


# =========
# Recording
# =========

def record(slug, when=None, count=1, category=None, account="global",
           min_granularity="hours", max_granularity="years", timezone=None,
           expires_at=None, disable_expiry=False):
    """
    Records metrics by incrementing counters for various time granularities.
    Keys are hash-tagged per account to keep them in a single cluster slot.
    """
    when = utils.normalize_datetime(when, timezone)
    r = redis.get_connection()
    p = r.pipeline(transaction=False)

    if category is not None:
        add_category_slug(category, slug, p, account)

    add_metrics_slug(slug, p, account)

    granularities = utils.generate_granularities(min_granularity, max_granularity)
    for granularity in granularities:
        base_key = utils.generate_slug(slug, when, granularity, account)
        k = tkey(account, base_key)
        p.incr(k, count)
        exp_at = expires_at if expires_at is not None else utils.get_expires_at(granularity, slug, category)
        if not disable_expiry and exp_at:
            p.expireat(k, exp_at)
    p.execute()


# ========
# Reading
# ========

def fetch(slug, dt_start=None, dt_end=None, granularity="hours",
          redis_con=None, account="global", with_labels=False,
          dr_slugs=None, allow_empty=True):
    """
    Fetches metrics for a slug/list of slugs. Uses cluster-safe MGET.
    """
    if redis_con is None:
        redis_con = redis.get_connection()

    if not slug:
        slug = "no_slugs_found"

    if isinstance(slug, (list, set)):
        resp = nobjict()
        if with_labels:
            resp.data = {}
            resp.labels = utils.periods_from_dr_slugs(
                utils.generate_slugs_for_range(slug[0], dt_start, dt_end, granularity, account)
            )
        for s in slug:
            values = fetch(s, dt_start, dt_end, granularity, redis_con, account)
            if not allow_empty and not any(values) and len(resp.data):
                continue
            trunc_slug = s.split(":")[-1]
            if with_labels:
                resp.data[trunc_slug] = values
            else:
                resp[trunc_slug] = values
        return resp

    dr_slugs = utils.generate_slugs_for_range(slug, dt_start, dt_end, granularity, account)
    tagged = tkeys(account, dr_slugs)
    raw = mget_any(redis_con, tagged)
    values = [int(v) if v is not None else 0 for v in raw]

    if not with_labels:
        return values
    trunc_slug = slug.split(":")[-1]
    return nobjict(labels=utils.periods_from_dr_slugs(dr_slugs), data={trunc_slug: values})


def fetch_values(slugs, when=None, granularity="hours", redis_con=None, account="global", timezone=None, with_delta=False):
    """
    Fetch multiple slugs at a single point in time. Uses cluster-safe MGET.

    When ``with_delta=True``, also fetch the previous bucket's value for each
    slug and return ``prev_data`` plus a ``deltas`` map. The deltas map carries
    ``{delta, delta_pct}`` per slug; ``delta_pct`` is only included when the
    previous value is non-zero (avoids divide-by-zero / Infinity in JSON).
    """
    if redis_con is None:
        redis_con = redis.get_connection()
    when = utils.normalize_datetime(when, timezone)

    # Normalize slugs to list
    if isinstance(slugs, str):
        slugs = [s.strip() for s in slugs.split(',')] if ',' in slugs else [slugs]

    # Build keys and tag them
    redis_keys = [utils.generate_slug(s, when, granularity, account) for s in slugs]
    tagged = tkeys(account, redis_keys)

    raw = mget_any(redis_con, tagged)
    data = {}
    for i, s in enumerate(slugs):
        v = raw[i]
        data[s] = int(v) if v is not None else 0

    response = {
        'data': data,
        'slugs': slugs,
        'when': when.isoformat() if hasattr(when, 'isoformat') else str(when),
        'granularity': granularity,
        'account': account
    }

    if with_delta:
        prev_when = utils.previous_bucket(when, granularity)
        prev_keys = [utils.generate_slug(s, prev_when, granularity, account) for s in slugs]
        prev_raw = mget_any(redis_con, tkeys(account, prev_keys))
        prev_data = {}
        deltas = {}
        for i, s in enumerate(slugs):
            v = prev_raw[i]
            prev_val = int(v) if v is not None else 0
            prev_data[s] = prev_val
            cur_val = data[s]
            delta_entry = {'delta': cur_val - prev_val}
            if prev_val > 0:
                delta_entry['delta_pct'] = round(((cur_val - prev_val) / prev_val) * 100.0, 2)
            deltas[s] = delta_entry
        response['prev_data'] = prev_data
        response['prev_when'] = prev_when.isoformat() if hasattr(prev_when, 'isoformat') else str(prev_when)
        response['deltas'] = deltas

    return response


# ===========
# Key indices
# ===========

def add_metrics_slug(slug, redis_con=None, account="global"):
    """Index the account and its metric slug with idempotent set membership."""
    if redis_con is None:
        redis_con = redis.get_connection()
    redis_con.sadd(utils.generate_accounts_key(), account)
    redis_con.sadd(utils.generate_slugs_key(account), slug)


def delete_metrics_slug(slug, account="global", redis_con=None):
    """Remove slug and delete all matching series keys by prefix."""
    if redis_con is None:
        redis_con = redis.get_connection()
    redis_con.srem(utils.generate_slugs_key(account), slug)

    # Delete all keys with the slug prefix (tag the prefix for slot locality).
    prefix = utils.generate_slug_prefix(slug, account)  # e.g., mets:<acct>:<slug>:...
    tagged_prefix = tkey(account, prefix)
    return __delete_keys_with_prefix(tagged_prefix, redis_con)


def __delete_keys_with_prefix(tagged_prefix, redis_conn):
    """
    Cluster-safe iteration: use scan_iter which fans out on cluster clients.
    Expect tagged_prefix to already include the {hash_tag}:...
    """
    total_deleted = 0
    pattern = f"{tagged_prefix}*"
    for key in redis_conn.scan_iter(match=pattern, count=_SCAN_COUNT):
        redis_conn.delete(key)
        total_deleted += 1
    return total_deleted


def get_account_slugs(account, redis_con=None):
    """Return all slugs in the account set."""
    if redis_con is None:
        redis_con = redis.get_connection()
    return {s.decode() if isinstance(s, bytes) else s
            for s in redis_con.smembers(utils.generate_slugs_key(account))}


# ===============
# Categories API
# ===============

def add_category_slug(category, slug, redis_con=None, account="global"):
    if redis_con is None:
        redis_con = redis.get_connection()
    redis_con.sadd(utils.generate_category_slug(account, category), slug)
    redis_con.sadd(utils.generate_category_key(account), category)


def get_category_slugs(category, redis_con=None, account="global"):
    if redis_con is None:
        redis_con = redis.get_connection()
    return {s.decode() if isinstance(s, bytes) else s
            for s in redis_con.smembers(utils.generate_category_slug(account, category))}


def delete_category(category, redis_con=None, account="global"):
    if redis_con is None:
        redis_con = redis.get_connection()
    category_slug = utils.generate_category_slug(account, category)
    p = redis_con.pipeline(transaction=False)
    p.delete(category_slug)
    p.srem(utils.generate_category_key(account), category)
    p.execute()


def get_categories(redis_con=None, account="global"):
    if redis_con is None:
        redis_con = redis.get_connection()
    return {s.decode() if isinstance(s, bytes) else s
            for s in redis_con.smembers(utils.generate_category_key(account))}


# ============
# KV helpers
# ============

def set_value(slug, value, redis_con=None, account="global"):
    if redis_con is None:
        redis_con = redis.get_connection()
    base = utils.generate_value_key(slug, account)
    redis_con.set(tkey(account, base), str(value))


def get_value(slug, redis_con=None, account="global", default=None):
    """Read a gauge. A registered slug (see ``gauges.register_gauge``) is
    computed and any stored value is ignored; ``default`` does not apply."""
    provider = gauges.get_provider(slug, account)
    if provider is not None:
        return provider()
    if redis_con is None:
        redis_con = redis.get_connection()
    base = utils.generate_value_key(slug, account)
    v = redis_con.get(tkey(account, base))
    if v is not None and isinstance(v, bytes):
        v = v.decode("utf-8")
    return default if v is None else v


# ===============
# Accounts index
# ===============

def add_account(account, redis_con=None):
    if redis_con is None:
        redis_con = redis.get_connection()
    return redis_con.sadd(utils.generate_accounts_key(), account) == 1


def list_accounts(redis_con=None):
    if redis_con is None:
        redis_con = redis.get_connection()
    return [a.decode('utf-8') if isinstance(a, bytes) else a
            for a in redis_con.smembers(utils.generate_accounts_key())]


def delete_account(account, redis_con=None):
    if redis_con is None:
        redis_con = redis.get_connection()
    # The raw keys, not set_view_perms(None): on a declared account that stores
    # a deny, which would outlive the account.
    reset_view_perms(account, redis_con)
    set_write_perms(account, None, redis_con)
    return redis_con.srem(utils.generate_accounts_key(), account)


# ============================
# Permission helpers (tagged)
# ============================

# Stored in place of a permission when a declared account is cleared, so "the
# operator closed it" differs from "nothing stored, use the default". Never
# returned to a caller.
DENY = "!deny"


def set_view_perms(account, perms, redis_con=None):
    """Store who may read ``account``. ``None`` closes it: that deletes the
    stored value, or stores a deny when the account has a declared default."""
    if redis_con is None:
        redis_con = redis.get_connection()
    base = utils.generate_perm_view_key(account)
    k = tkey(account, base)
    if perms is None and declared_defaults.get("metrics.view_perms", account):
        perms = DENY
    if perms is None:
        redis_con.delete(k)
    else:
        add_account(account, redis_con)
        if isinstance(perms, list):
            perms = ','.join(perms)
        redis_con.set(k, perms)


def set_write_perms(account, perms, redis_con=None):
    if redis_con is None:
        redis_con = redis.get_connection()
    base = utils.generate_perm_write_key(account)
    k = tkey(account, base)
    if perms is None:
        redis_con.delete(k)
    else:
        add_account(account, redis_con)
        if isinstance(perms, list):
            perms = ','.join(perms)
        redis_con.set(k, perms)


def reset_view_perms(account, redis_con=None):
    """Forget what is stored, so a declared default applies again."""
    if redis_con is None:
        redis_con = redis.get_connection()
    redis_con.delete(tkey(account, utils.generate_perm_view_key(account)))


def view_perms_state(account, redis_con=None):
    """The effective view permissions and where they come from.

    ``source`` is ``stored``, ``default`` (declared by an app), ``denied``
    (closed on purpose) or ``unset``. ``value`` is always a list,
    empty when nobody is granted.
    """
    if redis_con is None:
        redis_con = redis.get_connection()
    perms = redis_con.get(tkey(account, utils.generate_perm_view_key(account)))
    if isinstance(perms, bytes):
        perms = perms.decode('utf-8')
    # A stored empty string (set_view_perms(account, [])) grants nobody either.
    if perms in (DENY, ""):
        return {"source": "denied", "value": []}
    if perms:
        return {"source": "stored", "value": perms.split(',')}
    declared = declared_defaults.get("metrics.view_perms", account)
    if declared is not None:
        return {"source": "default", "value": list(declared.value)}
    return {"source": "unset", "value": []}


def get_view_perms(account, redis_con=None):
    """The effective view permissions: a string, a list, or None for nobody."""
    perms = view_perms_state(account, redis_con)["value"]
    if not perms:
        return None
    return perms if len(perms) > 1 else perms[0]


def get_write_perms(account, redis_con=None):
    if redis_con is None:
        redis_con = redis.get_connection()
    k = tkey(account, utils.generate_perm_write_key(account))
    perms = redis_con.get(k)
    if not perms:
        return None
    if isinstance(perms, bytes):
        perms = perms.decode('utf-8')
    return perms.split(',') if ',' in perms else perms


def get_accounts_with_permissions(redis_con=None):
    """
    Iterate across cluster safely (scan_iter fans out in RedisCluster).
    Returns list of {'account': ..., 'view_permissions': ..., 'write_permissions': ...}
    """
    if redis_con is None:
        redis_con = redis.get_connection()

    accounts = {}

    # View perms
    for key in redis_con.scan_iter(match="{mets:*}:mets:*:perm:v",
                                   count=_SCAN_COUNT):
        key_str = key.decode('utf-8') if isinstance(key, bytes) else key
        parts = key_str.split(':')
        # format after tagging: {mets:<acct>}:mets:<acct>:perm:v
        if len(parts) >= 4:
            acct = parts[1].split('}')[0].split('{')[-1].replace('mets:', '') if parts[0].startswith('{') else parts[1]
            accounts.setdefault(acct, {"account": acct, "view_permissions": None, "write_permissions": None})
            perms = redis_con.get(key)
            if isinstance(perms, bytes):
                perms = perms.decode('utf-8')
            if perms and perms != DENY:
                if ',' in perms:
                    perms = perms.split(',')
                accounts[acct]["view_permissions"] = perms

    # Write perms
    for key in redis_con.scan_iter(match="{mets:*}:mets:*:perm:w",
                                   count=_SCAN_COUNT):
        key_str = key.decode('utf-8') if isinstance(key, bytes) else key
        parts = key_str.split(':')
        if len(parts) >= 4:
            acct = parts[1].split('}')[0].split('{')[-1].replace('mets:', '') if parts[0].startswith('{') else parts[1]
            accounts.setdefault(acct, {"account": acct, "view_permissions": None, "write_permissions": None})
            perms = redis_con.get(key)
            if perms:
                if isinstance(perms, bytes):
                    perms = perms.decode('utf-8')
                if ',' in perms:
                    perms = perms.split(',')
                accounts[acct]["write_permissions"] = perms

    return list(accounts.values())

def fetch_by_category(category, dt_start=None, dt_end=None, granularity="hours",
                      redis_con=None, account="global", with_labels=False):
    """
    Fetch metrics for all slugs in a category over a range/granularity.
    Delegates to `fetch`, which is cluster-safe (hash tags + mget_any).
    """
    slugs = get_category_slugs(category, redis_con, account)
    return fetch(slugs, dt_start=dt_start, dt_end=dt_end,
                 granularity=granularity, redis_con=redis_con,
                 account=account, with_labels=with_labels)


# ================================
# Data-inferred discovery helpers
# ================================

def list_accounts_with_data(redis_con=None):
    """Return the set of accounts that have any recorded metric slugs.

    Complements :func:`list_accounts`, which only returns accounts that have
    been explicitly registered (via ``add_account`` or a permission setter).
    An account created implicitly by calling ``metrics.record(account=X)``
    will not appear in ``list_accounts`` but will appear here.

    The slug-set key is ``mets:<account>:slugs`` (unlike time-series and value
    keys, it is not hash-tagged — see ``add_metrics_slug``). Scan the bare
    form and parse out the account segment.
    """
    if redis_con is None:
        redis_con = redis.get_connection()
    accounts = set()
    for key in redis_con.scan_iter(match="mets:*:slugs", count=_SCAN_COUNT):
        key_str = key.decode("utf-8") if isinstance(key, bytes) else key
        # Format: mets:<account>:slugs (account may contain '-' and digits)
        if not key_str.startswith("mets:") or not key_str.endswith(":slugs"):
            continue
        account = key_str[len("mets:"):-len(":slugs")]
        if account:
            accounts.add(account)
    return accounts


def list_gauge_slugs(account, prefix=None, limit=500, redis_con=None):
    """Return gauge (set_value) slugs on an account, optionally prefix-filtered.

    Scans ``{mets:<account>}:mets:<account>:val:*`` via ``scan_iter`` so it is
    cluster-safe. Returns the original slug form (colons, not the normalized
    ``|``). Computed gauges are listed whether or not a key is stored.

    Returns a dict: ``{slugs: [...], count: N, total: M, truncated: bool}``.
    """
    if redis_con is None:
        redis_con = redis.get_connection()

    val_prefix_redis_key = tkey(account, utils.generate_value_key("", account))
    # val_prefix_redis_key looks like "{mets:<acct>}:mets:<acct>:val:"
    pattern = f"{val_prefix_redis_key}*"

    slugs = {slug for slug in gauges.registered_slugs(account)
             if not prefix or slug.startswith(prefix)}
    for key in redis_con.scan_iter(match=pattern, count=_SCAN_COUNT):
        key_str = key.decode("utf-8") if isinstance(key, bytes) else key
        # Extract the bit after ":val:" — that's our normalized slug
        marker = ":val:"
        marker_pos = key_str.find(marker)
        if marker_pos == -1:
            continue
        raw = key_str[marker_pos + len(marker):]
        # Restore colons from the normalized form (see utils.normalize_slug)
        slug = raw.replace("|", ":")
        if prefix and not slug.startswith(prefix):
            continue
        slugs.add(slug)

    slugs = sorted(slugs)
    total = len(slugs)
    truncated = total > limit
    return {
        "slugs": slugs[:limit],
        "count": min(total, limit),
        "total": total,
        "truncated": truncated,
    }
