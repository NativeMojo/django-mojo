"""A route cannot be moved to another tenant through its vhost (maestro
#12924, Rick 317353).

VhostRoute has no group of its own: RestMeta.GROUP_FIELD is the related path
"vhost__domain__group", and `vhost` is a writable field. Re-pointing it at a
vhost in group B moves the route to B. That needs save rights on B, the same
rule as a direct `group` FK. The caller here manages DNS in A and can only view
in B, which passes the FK VIEW check on B's vhost but not the move.

The billing models Rick suggested all pin `account` in NO_SAVE_FIELDS, so no
billing row can change tenant over REST. This model is one that can.

Lives in test_edge because a Vhost needs the declared edge pools, which this
package's files set up and run sequentially for.
"""

from testit import helpers as th

from tests.test_edge._helpers import (
    declare_pools,
    cleanup, login, make_certificate, make_domain,
    make_group, make_group_member, make_route, make_upstream, make_vhost,
)


@th.django_unit_setup()
def setup_route_group_move(opts):
    from mojo.apps.account.models import GroupMember

    cleanup()
    declare_pools()

    opts.group = make_group("edgemove")
    opts.other_group = make_group("edgemoveother")
    opts.actor, opts.actor_email, opts.actor_pw, _ = make_group_member(
        ["manage_dns"], group=opts.group)
    GroupMember.objects.create(
        user=opts.actor, group=opts.other_group, permissions={"view_dns": True})

    opts.domain = make_domain(group=opts.group)
    opts.vhost = make_vhost(opts.domain, make_certificate(opts.domain),
                            label="app", kind="site_api")
    opts.other_domain = make_domain(group=opts.other_group)
    opts.other_vhost = make_vhost(opts.other_domain, make_certificate(opts.other_domain),
                                  label="app", kind="site_api")
    # A shared upstream, so the route validator accepts either vhost and only
    # the move rule can refuse it.
    opts.upstream = make_upstream(host="127.0.0.1", port=8304)
    opts.route = make_route(opts.vhost, "/api", opts.upstream)


@th.django_unit_test("#12924: moving a route to another tenant's vhost needs save rights there")
def test_route_move_refused(opts):
    from mojo.apps.edge.models import VhostRoute
    from mojo.apps.incident.models.event import Event

    before = Event.objects.filter(uid=opts.actor.pk, category="group_move_denied").count()
    login(opts, opts.actor_email, opts.actor_pw)
    try:
        resp = opts.client.post(
            f"/api/edge/route/{opts.route.pk}", {"vhost": opts.other_vhost.pk})
        stored = VhostRoute.objects.get(pk=opts.route.pk)
        assert stored.vhost_id == opts.vhost.pk, (
            f"SECURITY: the route moved to vhost {stored.vhost_id} in another tenant "
            f"(status {resp.status_code})")
        assert resp.status_code == 403, (
            f"expected 403, got {resp.status_code} {opts.client.last_response.body}")
        after = Event.objects.filter(uid=opts.actor.pk, category="group_move_denied").count()
        assert after == before + 1, f"expected one group_move_denied incident, got {after - before}"
    finally:
        opts.client.logout()
        Event.objects.filter(uid=opts.actor.pk, category="group_move_denied").delete()
