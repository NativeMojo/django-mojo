"""An FK id that does not exist gets the same answer as one the caller cannot
view (maestro #8351).

A REST save used to look the id up with `.get()`: a missing id was a 500, an
unviewable one a silent skip with 200. Trying ids one by one told the caller
which records exist in other groups. Now both are skipped (or, for the row's
owning group on an update, both refused), and only the `fk_attach_denied`
incident tells them apart.

All data is test-owned; nothing shared is patched.
"""
import uuid as _uuid
from testit import helpers as th

TESTIT_TIER = "framework"

PWORD = "Fme##missing99"
SECURITY = {"manage_security": True, "view_security": True}
MANAGE = {"manage_group": True}
DOCIT = {"manage_docit": True}
TICKETS = "/api/incident/ticket"
HOOKS = "/api/group/webhook_subscriptions"


def _missing(model):
    last = model.objects.order_by("-pk").values_list("pk", flat=True).first() or 0
    return last + 10000


class _World:
    """The actor holds `permissions` in A. In B they are a plain member, or a
    stranger with `member_of_b=False`."""

    def __init__(self, opts, permissions, member_of_b=True):
        from mojo.apps.account.models import Group, GroupMember, User
        from mojo.decorators.limits import clear_rate_limits
        self.client = opts.client
        self.author = None
        self.tag = _uuid.uuid4().hex[:8]
        email = f"fme_{self.tag}@missing.test"
        self.actor = User.objects.create_user(username=email, email=email, password=PWORD)
        self.actor.is_active = True
        self.actor.is_email_verified = True
        self.actor.requires_mfa = False
        self.actor.save()
        self.a = Group.objects.create(name=f"fme_a_{self.tag}", kind="organization")
        self.b = Group.objects.create(name=f"fme_b_{self.tag}", kind="organization")
        GroupMember.objects.create(user=self.actor, group=self.a, permissions=dict(permissions))
        if member_of_b:
            GroupMember.objects.create(user=self.actor, group=self.b, permissions={})
        clear_rate_limits(ip="127.0.0.1", key="login")
        self.client.logout()
        assert self.client.login(email, PWORD), f"login failed: {self.client.last_response.body}"

    def post(self, path, body):
        resp = self.client.post(path, body)
        return resp.status_code, resp.response

    def events(self, category="fk_attach_denied"):
        """This actor's incidents of one category, oldest first; read once."""
        from mojo.apps.incident.models.event import Event
        rows = Event.objects.filter(uid=self.actor.pk, category=category).order_by("pk")
        found = [row.metadata for row in rows]
        rows.delete()
        return found

    def cleanup(self):
        from mojo.apps.account.models import Group, GroupMember, User, WebhookSubscription
        from mojo.apps.docit.models import Book, Page
        from mojo.apps.incident.models import Incident, Ticket
        from mojo.apps.incident.models.event import Event
        self.client.logout()
        ids = [self.a.pk, self.b.pk]
        Ticket.objects.filter(group_id__in=ids).delete()
        Incident.objects.filter(group_id__in=ids).delete()
        WebhookSubscription.objects.filter(group_id__in=ids).delete()
        Page.objects.filter(book__group_id__in=ids).delete()
        Book.objects.filter(group_id__in=ids).delete()
        GroupMember.objects.filter(group_id__in=ids).delete()
        Event.objects.filter(uid=self.actor.pk).delete()
        Group.objects.filter(pk__in=ids).delete()
        User.objects.filter(pk__in=[u.pk for u in (self.actor, self.author) if u]).delete()


def _row_free(body):
    """The response without the values that differ between any two saves."""
    data = dict(body.get("data") or {})
    for key in ("id", "created", "modified"):
        data.pop(key, None)
    return dict(body, data=data)


def _incident(group):
    from mojo.apps.incident.models import Incident
    return Incident.objects.create(group=group, title="fme", category="fme_test")


# -- an ordinary link ---------------------------------------------------------

@th.django_unit_test("#8351 R1/G3: on update a missing FK id answers exactly like an unviewable one")
def test_update_missing_equals_unviewable(opts):
    from mojo.apps.incident.models import Incident, Ticket
    w = _World(opts, SECURITY)
    try:
        kept, hidden = _incident(w.a), _incident(w.b)
        missing = _missing(Incident)
        ticket = Ticket.objects.create(title="fme", group=w.a, incident=kept)
        answers = {}
        for branch, pk in (("related_pk_assign", hidden.pk), ("related_pk_missing", missing)):
            status, body = w.post(f"{TICKETS}/{ticket.pk}?group={w.a.pk}", {"incident": pk})
            assert status == 200, f"{branch}: expected 200, got {status} {body}"
            ticket.refresh_from_db()
            assert ticket.incident_id == kept.pk, f"{branch}: the link changed to {ticket.incident_id}"
            events = w.events()
            assert len(events) == 1, f"{branch}: expected one fk_attach_denied incident, got {events}"
            seen = {k: events[0].get(k) for k in ("branch", "related_id", "field_name", "related_model")}
            assert seen == {"branch": branch, "related_id": pk, "field_name": "incident",
                            "related_model": "Incident"}, f"{branch}: wrong incident metadata: {seen}"
            answers[branch] = _row_free(body)
        assert answers["related_pk_assign"] == answers["related_pk_missing"], \
            f"the two answers differ: {answers}"
    finally:
        w.cleanup()


@th.django_unit_test("#8351 R2: on create a missing FK id answers exactly like an unviewable one")
def test_create_missing_equals_unviewable(opts):
    from mojo.apps.incident.models import Incident, Ticket
    w = _World(opts, SECURITY)
    try:
        hidden = _incident(w.b)
        answers = []
        for pk in (hidden.pk, _missing(Incident)):
            status, body = w.post(f"{TICKETS}?group={w.a.pk}", {"title": "fme new", "incident": pk})
            assert status == 200, f"incident {pk}: expected 200, got {status} {body}"
            row = Ticket.objects.get(pk=body["data"]["id"])
            assert (row.group_id, row.incident_id) == (w.a.pk, None), \
                f"incident {pk}: landed in {row.group_id} with incident {row.incident_id}"
            assert [e.get("related_id") for e in w.events()] == [pk], \
                f"incident {pk}: expected one fk_attach_denied incident naming it"
            answers.append(_row_free(body))
        assert answers[0] == answers[1], f"the two answers differ: {answers}"
    finally:
        w.cleanup()


@th.django_unit_test("#8351 G1/G2: a viewable id still attaches, and a missing string id is skipped")
def test_viewable_and_string_ids(opts):
    from mojo.apps.incident.models import Incident, Ticket
    w = _World(opts, SECURITY)
    try:
        seen = _incident(w.a)
        ticket = Ticket.objects.create(title="fme", group=w.a)
        path = f"{TICKETS}/{ticket.pk}?group={w.a.pk}"
        status, body = w.post(path, {"incident": seen.pk})
        ticket.refresh_from_db()
        assert status == 200 and ticket.incident_id == seen.pk, \
            f"a viewable incident must attach: {status} {body}"
        assert w.events() == [], "an allowed attach files no incident"
        missing = _missing(Incident)
        status, body = w.post(path, {"incident": str(missing)})
        ticket.refresh_from_db()
        assert status == 200 and ticket.incident_id == seen.pk, \
            f"a missing string id must be skipped: {status} {body}"
        assert [e.get("related_id") for e in w.events()] == [missing], "the skip must be audited"
    finally:
        w.cleanup()


# -- the row's own group ------------------------------------------------------

@th.django_unit_test("#8351 R3: moving a row to a missing group is refused like an unviewable one")
def test_move_missing_equals_unviewable(opts):
    from mojo.apps.account.models import Group, WebhookSubscription
    for member_of_b in (True, False):
        w = _World(opts, MANAGE, member_of_b=member_of_b)
        try:
            sub = WebhookSubscription.objects.create(
                group=w.a, url="https://example.com/fme", events=["fme.test"])
            answers = []
            for pk in (w.b.pk, _missing(Group)):
                status, body = w.post(f"{HOOKS}/{sub.pk}", {"group_id": pk})
                assert status == 403, f"group {pk}: expected 403, got {status} {body}"
                sub.refresh_from_db()
                assert sub.group_id == w.a.pk, f"group {pk}: the row moved to {sub.group_id}"
                moves = w.events("group_move_denied")
                assert [e.get("to_group_id") for e in moves] == [pk], \
                    f"group {pk}: expected one group_move_denied incident naming it, got {moves}"
                answers.append(body)
            assert answers[0] == answers[1], f"the two refusals differ: {answers}"
        finally:
            w.cleanup()


@th.django_unit_test("#8351 R4: creating with a missing group lands in the request's group, like an unviewable one")
def test_create_group_missing_equals_unviewable(opts):
    from mojo.apps.account.models import Group, WebhookSubscription
    w = _World(opts, MANAGE, member_of_b=False)
    try:
        answers = []
        for pk in (w.b.pk, _missing(Group)):
            status, body = w.post(f"{HOOKS}?group={w.a.pk}", {
                "url": "https://example.com/fme", "events": ["fme.test"], "group_id": pk})
            assert status == 200, f"group {pk}: expected 200, got {status} {body}"
            row = WebhookSubscription.objects.get(pk=body["data"]["id"])
            assert row.group_id == w.a.pk, f"group {pk}: landed in {row.group_id}"
            assert [e.get("related_id") for e in w.events()] == [pk], \
                f"group {pk}: expected one fk_attach_denied incident naming it"
            answers.append(_row_free(body))
        assert answers[0] == answers[1], f"the two answers differ: {answers}"
    finally:
        w.cleanup()


@th.django_unit_test("#8351: a missing parent record is refused like a hidden one")
def test_parent_missing_equals_hidden(opts):
    """docit Page has GROUP_FIELD = "book__group". With the book skipped the
    page would land in no group, which #11429 refuses."""
    from mojo.apps.account.models import User
    from mojo.apps.docit.models import Book, Page
    w = _World(opts, DOCIT, member_of_b=False)
    try:
        # Someone else's book, so no owner rule shows it to the actor.
        author = w.author = User.objects.create_user(
            username=f"fme_author_{w.tag}", email=f"fme_author_{w.tag}@missing.test", password=PWORD)
        book = Book.objects.create(
            title=f"fme_book_{w.tag}", group=w.b, user=author,
            created_by=author, modified_by=author)
        title = f"fme page {w.tag}"
        answers = []
        for pk in (book.pk, _missing(Book)):
            status, body = w.post(
                f"/api/docit/page?group={w.a.pk}", {"title": title, "content": "x", "book": pk})
            assert status == 403, f"book {pk}: expected 403, got {status} {body}"
            assert not Page.objects.filter(title=title).exists(), f"book {pk}: a page was saved"
            assert [e.get("related_id") for e in w.events()] == [pk], \
                f"book {pk}: expected one fk_attach_denied incident naming it"
            answers.append(body)
        assert answers[0] == answers[1], f"the two refusals differ: {answers}"
    finally:
        w.cleanup()


# -- a field the model guards itself (NO_FK_VIEW_CHECK_FIELDS) ----------------

@th.django_unit_test("#8351: your own profile answers a missing org exactly like a hidden one")
def test_own_org_missing_equals_hidden(opts):
    """User.org has no view check; User.on_rest_pre_save refuses the change."""
    from mojo.apps.account.models import Group, User
    w = _World(opts, {}, member_of_b=False)
    try:
        for org in (None, w.a):
            # Not save(): this copy predates the login, which set the auth key.
            User.objects.filter(pk=w.actor.pk).update(org=org)
            had = org.pk if org else None
            answers = []
            for pk in (w.b.pk, _missing(Group)):
                status, body = w.post(f"/api/user/{w.actor.pk}", {"org": pk})
                assert status == 403, f"org {had} -> {pk}: expected 403, got {status} {body}"
                w.actor.refresh_from_db()
                assert w.actor.org_id == had, f"org {had} -> {pk}: org became {w.actor.org_id}"
                answers.append(body)
            assert answers[0] == answers[1], f"org {had}: the two refusals differ: {answers}"
    finally:
        w.cleanup()


@th.django_unit_test("#8351: a user admin still sets a real org, and a missing one is skipped")
def test_admin_org(opts):
    from mojo.apps.account.models import Group, User
    w = _World(opts, {}, member_of_b=False)
    try:
        w.actor.refresh_from_db()
        w.actor.add_permission("manage_users")
        target = w.author = User.objects.create_user(
            username=f"fme_target_{w.tag}", email=f"fme_target_{w.tag}@missing.test", password=PWORD)
        missing = _missing(Group)
        for sent, expected in ((missing, None), (w.b.pk, w.b.pk), (missing, w.b.pk)):
            status, body = w.post(f"/api/user/{target.pk}", {"org": sent})
            assert status == 200, f"org {sent}: expected 200, got {status} {body}"
            target.refresh_from_db()
            assert target.org_id == expected, f"org {sent}: expected {expected}, got {target.org_id}"
        assert [(e.get("branch"), e.get("related_id")) for e in w.events()] == \
            [("related_pk_missing", missing)] * 2, "each skip must be audited"
    finally:
        w.cleanup()


# -- a related model with its own on_rest_related_save ------------------------

@th.django_unit_test("#8351: a custom relation hook is not reached for a missing id, as for an unviewable one")
def test_custom_hook_missing_equals_unviewable(opts):
    """No framework model takes this branch (fileman.File resolves earlier), so
    a test-owned stand-in plays the related model."""
    from types import SimpleNamespace
    from mojo.apps.incident.models import Ticket

    hooked, reported = [], []

    class Related:
        rows = {7: SimpleNamespace(pk=7), 8: SimpleNamespace(pk=8)}

        class objects:
            @staticmethod
            def filter(pk):
                return SimpleNamespace(first=lambda: Related.rows.get(pk))

        @staticmethod
        def rest_check_permission(request, perms, instance):
            return instance.pk == 8

        @staticmethod
        def on_rest_related_save(parent, name, value, current):
            hooked.append(value)

    ticket = Ticket(title="fme hook")
    ticket._report_fk_attach_denied = (
        lambda field, target, request, branch, requested_id=None:
        reported.append((branch, target.pk if target else requested_id)))
    field = SimpleNamespace(name="incident", related_model=Related)
    for value in (7, 9, 8):
        assert ticket.on_rest_save_related_field(field, value, None) is None, \
            f"id {value} must not raise or answer anything"
    assert reported == [("related_save_pk_assign", 7), ("related_save_pk_missing", 9)], \
        f"both skips must be audited with the id sent, got {reported}"
    assert hooked == [8], f"only the viewable id may reach the hook, got {hooked}"
