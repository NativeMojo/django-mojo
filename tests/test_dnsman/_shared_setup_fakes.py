"""Injected fakes shared by tests/test_dnsman/23_shared_setup.py and its serial
sibling tests/test_dnsman_extended_serial/23_shared_setup.py (maestro #13081).

A `_` module, so the runner never collects it and no test runs twice.
"""
import uuid

from objict import objict


class Hub:
    def __init__(self):
        self.consumer = str(uuid.uuid4())
        self.target = f"{uuid.uuid4().hex}.hub.example"
        self.participants = {}
        self.calls = []
        self.alias = "match"
        self.one_hop = True
        self.problem = None
        self.lose_join = False
        self.publish_problem = False

    def capabilities(self):
        from mojo.apps.dnsman.services import acme_hub_client
        self.calls.append(("capabilities",))
        if self.problem == "unconfigured":
            from mojo.apps.dnsman.services.delegation_setup import SetupError
            raise SetupError("hub_unconfigured")
        if self.problem:
            raise acme_hub_client.AcmeHubResponseError("untrusted secret remote text", http_status=self.problem, kind="http")
        return objict(version=2, shared_validation=True, consumer_project_uuid=self.consumer,
                      can_consume=True, can_manage_trust=False, trust_scope="apex_and_wildcard")

    def lookup(self, domain, allocation_ref=None):
        self.calls.append(("lookup", domain, allocation_ref))
        return objict(items=[p for p in self.participants.values() if p.domain == domain and (not allocation_ref or p.allocation_ref == allocation_ref)], next_cursor=None)

    def grant(self, row):
        from mojo.helpers import dates
        participant = objict(allocation_ref=self.target, participant_ref=str(uuid.uuid4()), client_ref=str(row.client_ref),
                            domain=row.domain_name, source=f"_acme-challenge.{row.domain_name}", target=self.target,
                            role="trusted", trust_state="active", scope=[row.domain_name, f"*.{row.domain_name}"],
                            can_publish=True, can_withdraw=True, revoked_at=None,
                            alias=dict(state=self.alias, observed_target=self.target, one_hop=self.one_hop, checked_at=dates.utcnow().isoformat()))
        self.participants[str(row.client_ref)] = participant
        return participant

    def status(self, ref):
        from mojo.apps.dnsman.services import acme_hub_client
        from mojo.helpers import dates
        self.calls.append(("status", ref))
        if ref not in self.participants:
            raise acme_hub_client.AcmeHubResponseError("acme_not_authorized", kind="acme_not_authorized", http_status=404)
        p = objict(self.participants[ref])
        p.alias = dict(state=self.alias, observed_target=self.target if self.alias != "lookup_failed" else None,
                       one_hop=self.one_hop if self.alias != "lookup_failed" else None, checked_at=dates.utcnow().isoformat())
        return p

    def join(self, domain, ref, allocation_ref):
        from mojo.apps.dnsman.models import AcmeDelegation
        from mojo.apps.dnsman.services import acme_hub_client
        stored = AcmeDelegation.objects.get(client_ref=ref)
        assert stored.connection_mode == "shared" and stored.hub_consumer_project_uuid == self.consumer, "immutable shared intent must be committed before ambiguous join"
        self.calls.append(("join", ref, allocation_ref))
        if self.lose_join:
            self.lose_join = False
            raise acme_hub_client.AcmeHubTransportError("do not expose configured credentials")
        return acme_hub_client.AcmeHubAllocation(client_ref=ref, domain=domain, source=f"_acme-challenge.{domain}", target=allocation_ref)

    def publish(self, ref, challenge_ref, record_values):
        from mojo.apps.dnsman.services import acme_hub_client
        self.calls.append(("publish", ref, challenge_ref, sorted(record_values)))
        if self.publish_problem:
            raise acme_hub_client.AcmeHubTransportError("ambiguous publish")
        p = self.participants[ref]
        return acme_hub_client.AcmeHubChallengeResult(client_ref=ref, challenge_ref=challenge_ref,
            domain=p.domain, source=p.source, target=p.target, active_value_count=len(record_values))

    def withdraw(self, ref, challenge_ref):
        from mojo.apps.dnsman.services import acme_hub_client
        self.calls.append(("withdraw", ref, challenge_ref))
        p = self.participants[ref]
        return acme_hub_client.AcmeHubChallengeResult(client_ref=ref, challenge_ref=challenge_ref,
            domain=p.domain, source=p.source, target=p.target, active_value_count=0)


def fixture(provider="godaddy", with_domain=True):
    from mojo.apps.account.models import Group
    from mojo.apps.dnsman.models import Domain
    from mojo.apps.dnsman.services import delegation_setup as setup
    name = f"shared-{uuid.uuid4().hex[:12]}.example"
    group = Group.objects.create(name=f"shared_setup_{uuid.uuid4().hex}", kind="organization")
    domain = Domain.objects.create(group=group, name=name, provider=provider, status="active", verified=True,
                                   hosted_zone_id="preserve-zone", metadata={"preserve": "identity"}) if with_domain else None
    target = setup.resolve_target(domain=domain) if domain else setup.resolve_target(group=group, name=name)
    return objict(group=group, domain=domain, target=target, hub=Hub())


def caught(code, action):
    from mojo.apps.dnsman.services import delegation_setup as setup
    try:
        action()
    except setup.SetupError as error:
        assert error.error_code == code, f"expected {code}, got {error.error_code}"
        assert "secret remote" not in str(error), "upstream exception text must never leave the setup service"
        return error
    raise AssertionError(f"expected safe setup refusal {code}")
