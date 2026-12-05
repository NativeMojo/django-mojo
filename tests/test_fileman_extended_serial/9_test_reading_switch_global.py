"""#12677 — the reading switch through the global settings value.

The group and parent contracts are in `test_fileman/34_test_file_description.py`.
This one writes the global `FILEMAN_READING_ENABLED` row, which every group
without its own value inherits, so it stays out of the parallel ring.
"""

from testit import helpers as th
from testit.helpers import assert_eq


GROUP = "fdesc_global_group"
KEY = "FILEMAN_READING_ENABLED"


def _clear():
    from mojo.apps.account.models import Group, Setting

    Setting.remove(KEY)
    Group.objects.filter(name=GROUP).delete()


@th.django_unit_setup()
@th.requires_app("mojo.apps.fileman")
def setup_reading_switch_global(opts):
    from mojo.apps.account.models import Group

    _clear()
    group = Group(name=GROUP)
    group.save()
    opts.group_id = group.id


@th.django_unit_test("reading_enabled: the global value turns reading on for a group with none")
def test_switch_global_value(opts):
    from mojo.apps.account.models import Group, Setting
    from mojo.apps.fileman.services import describe

    group = Group.objects.get(pk=opts.group_id)
    assert_eq(describe.reading_enabled(group, installed=True), False, "default: off")
    Setting.set(KEY, True)
    try:
        assert_eq(describe.reading_enabled(group, installed=True), True,
                  "the global yes reaches a group with no value of its own")
        Setting.set(KEY, False, group=group)
        assert_eq(describe.reading_enabled(group, installed=True), False,
                  "the group's own no wins over the global yes")
        assert_eq(describe.reading_enabled(group, installed=False), False,
                  "with the install off, the global yes changes nothing")
    finally:
        Setting.remove(KEY, group=group)
        Setting.remove(KEY)
