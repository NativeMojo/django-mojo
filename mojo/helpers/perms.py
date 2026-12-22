"""Permission-key expansion for domain-category permissions.

The bare domain term ("users", "groups", ...) is view_X and manage_X combined
into one simple term — a holder of "users" satisfies any check for
"view_users" or "manage_users". The implication is one-directional:
manage_users alone does NOT satisfy a check for "users".

Expansion applies only to the domain categories below; fine-grained perms
(manage_group, manage_members, manage_settings, ...) are never expanded.
"""

DOMAIN_CATEGORIES = {"users", "groups", "security", "comms", "jobs", "metrics", "files", "billing"}

# Staff billing permissions (docs/django_developer/billing/access.md). Held
# globally on the User row only, and granted or removed only by a superuser.
STAFF_BILLING_PERMS = frozenset((
    "billing", "view_billing", "manage_billing", "record_payments",
    "refund_payments", "approve_money", "configure_billing"))

# Permissions a customer's own member can hold on their group. Granted only
# under services.billing_access.can_grant_customer_permission.
CUSTOMER_BILLING_PERMS = frozenset((
    "view_account_billing", "pay_account_billing", "change_account_plan"))

# Never honored on a GroupMember row. `billing` and `view_billing` are left out:
# projects already give them to group members for their own pages, and staff
# billing endpoints accept a global grant only. On a member or key `billing`
# never reaches `manage_billing`.
MEMBER_BLOCKED_PERMS = STAFF_BILLING_PERMS - {"billing", "view_billing"}

# A group API key is never a billing person, so it holds no customer
# permission either.
APIKEY_BLOCKED_PERMS = MEMBER_BLOCKED_PERMS | CUSTOMER_BILLING_PERMS


def implied_perms(perm_key):
    """Return the perm keys whose holder satisfies a check for perm_key."""
    if isinstance(perm_key, str):
        for prefix in ("view_", "manage_"):
            if perm_key.startswith(prefix):
                base = perm_key[len(prefix):]
                if base in DOMAIN_CATEGORIES:
                    return (perm_key, base)
    return (perm_key,)
