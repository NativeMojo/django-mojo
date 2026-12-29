"""Exact counts for the computed totals (maestro #4880). Serial, because any
module creating users or groups at the same time would move the numbers."""
from testit import helpers as th


def _check_total(slug, model, rows):
    from mojo.apps import metrics

    before = metrics.get_value(slug)
    assert before == model.objects.filter(is_active=True).count(), (
        f"{slug} must equal the database count, got {before!r}")

    changed = model.objects.filter(pk__in=[row.pk for row in rows]).update(is_active=False)
    assert changed == 3, f"the bulk switch-off should reach 3 rows, reached {changed}"

    after = metrics.get_value(slug)
    assert after == before - 3, (
        f"{slug} must drop by the 3 rows switched off in bulk: {before} -> {after}")
    assert after == model.objects.filter(is_active=True).count(), (
        f"{slug} must equal the database count after a bulk update, got {after!r}")


@th.django_unit_test("total_users follows a bulk switch-off")
def test_total_users_follows_bulk_update(opts):
    from mojo.apps.account.models import User

    User.objects.filter(username__startswith="t4880_bulk_").delete()
    rows = [
        User.objects.create_user(
            username=f"t4880_bulk_{i}", email=f"t4880_bulk_{i}@metrics.test",
            password="T4880##metrics99")
        for i in range(3)]
    try:
        _check_total("total_users", User, rows)
    finally:
        User.objects.filter(username__startswith="t4880_bulk_").delete()


@th.django_unit_test("total_groups follows a bulk switch-off")
def test_total_groups_follows_bulk_update(opts):
    from mojo.apps.account.models import Group

    Group.objects.filter(name__startswith="t4880_bulk_").delete()
    rows = [
        Group.objects.create(name=f"t4880_bulk_{i}", kind="test", is_active=True)
        for i in range(3)]
    try:
        _check_total("total_groups", Group, rows)
    finally:
        Group.objects.filter(name__startswith="t4880_bulk_").delete()


@th.django_unit_test("an empty table reads as 0, not as missing")
def test_zero_is_a_count(opts):
    from django.db import transaction
    from mojo.apps import metrics
    from mojo.apps.account.models import Group, User

    # Rolled back, so nothing outside this transaction sees the change.
    with transaction.atomic():
        User.objects.update(is_active=False)
        Group.objects.update(is_active=False)
        users = metrics.get_value("total_users", default="unset")
        groups = metrics.get_value("total_groups", default="unset")
        transaction.set_rollback(True)
    assert (users, groups) == (0, 0), (
        f"with nothing active both totals must be 0, got {users!r} and {groups!r}")
