import hashlib
import re
from django.db import models, transaction
from django.core.validators import MinValueValidator
from mojo.models import MojoModel
from urllib.parse import urlparse, parse_qs
from mojo.helpers import logit

logger = logit.get_logger(__name__, "incident.log")


def _rest_boundary_queryset(model):
    """Lock persisted state when the REST endpoint owns a transaction.

    Model hooks are also called directly by some framework integrations. They
    still get a persisted-state comparison outside a transaction, while the
    real REST writer always enters its outer atomic block and therefore gets a
    row lock here.
    """
    queryset = model.objects.all()
    if transaction.get_connection().in_atomic_block:
        queryset = queryset.select_for_update()
    return queryset


class BundleBy:
    """Named constants for bundle_by field values."""
    NONE = 0
    HOSTNAME = 1
    MODEL_NAME = 2
    MODEL_NAME_AND_ID = 3
    SOURCE_IP = 4
    HOSTNAME_AND_MODEL_NAME = 5
    HOSTNAME_AND_MODEL_NAME_AND_ID = 6
    SOURCE_IP_AND_MODEL_NAME = 7
    SOURCE_IP_AND_MODEL_NAME_AND_ID = 8
    SOURCE_IP_AND_HOSTNAME = 9
    GROUP_ID = 10
    GROUP_AND_MODEL_NAME = 11
    GROUP_AND_MODEL_NAME_AND_ID = 12
    GROUP_AND_SOURCE_IP = 13

    CHOICES = [
        (NONE, "Don't bundle - each event creates new incident"),
        (HOSTNAME, "Bundle by hostname"),
        (MODEL_NAME, "Bundle by model type"),
        (MODEL_NAME_AND_ID, "Bundle by specific model instance"),
        (SOURCE_IP, "Bundle by source IP"),
        (HOSTNAME_AND_MODEL_NAME, "Bundle by hostname + model type"),
        (HOSTNAME_AND_MODEL_NAME_AND_ID, "Bundle by hostname + specific model"),
        (SOURCE_IP_AND_MODEL_NAME, "Bundle by IP + model type"),
        (SOURCE_IP_AND_MODEL_NAME_AND_ID, "Bundle by IP + specific model"),
        (SOURCE_IP_AND_HOSTNAME, "Bundle by IP + hostname"),
        (GROUP_ID, "Bundle by group"),
        (GROUP_AND_MODEL_NAME, "Bundle by group + model type"),
        (GROUP_AND_MODEL_NAME_AND_ID, "Bundle by group + specific model"),
        (GROUP_AND_SOURCE_IP, "Bundle by group + source IP"),
    ]


class MatchBy:
    """Named constants for match_by field values."""
    ALL = 0  # All rules must match
    ANY = 1  # Any rule can match

    CHOICES = [
        (ALL, "All rules must match"),
        (ANY, "Any rule can match"),
    ]


class BundleMinutes:
    """Preset time window options for bundle_minutes field."""
    DISABLED = 0
    FIVE_MINUTES = 5
    TEN_MINUTES = 10
    FIFTEEN_MINUTES = 15
    THIRTY_MINUTES = 30
    ONE_HOUR = 60
    TWO_HOURS = 120
    SIX_HOURS = 360
    TWELVE_HOURS = 720
    ONE_DAY = 1440

    CHOICES = [
        (DISABLED, "Disabled - don't bundle by time"),
        (FIVE_MINUTES, "5 minutes"),
        (TEN_MINUTES, "10 minutes"),
        (FIFTEEN_MINUTES, "15 minutes"),
        (THIRTY_MINUTES, "30 minutes"),
        (ONE_HOUR, "1 hour"),
        (TWO_HOURS, "2 hours"),
        (SIX_HOURS, "6 hours"),
        (TWELVE_HOURS, "12 hours"),
        (ONE_DAY, "1 day"),
        (None, "No limit - bundle forever"),
    ]


class RuleSet(models.Model, MojoModel):
    """
    A RuleSet represents a collection of rules that are applied to events.
    This model supports categorizing and prioritizing sets of rules to be checked against events.

    Attributes:
        created (datetime): The timestamp when the RuleSet was created.
        modified (datetime): The timestamp when the RuleSet was last modified.
        priority (int): The priority of the RuleSet. Lower numbers indicate higher priority.
        category (str): The category to which this RuleSet belongs.
        name (str): The name of the RuleSet.
        bundle (int): Indicator of whether events should be bundled. 0 means bundling is off.
        bundle_by (int): Defines how events are bundled.
                         0=none, 1=hostname, 2=model, 3=model and hostname.
        match_by (int): Defines the matching behavior for events.
                        0 for all rules must match, 1 for any rule can match.
        handler (str): Internal URL-form storage compiled from the governed,
                       typed handler schema. Handlers are separated by commas;
                       arbitrary job/Python handlers are invalid policy.
        metadata (json): A JSON field to store additional metadata about the RuleSet.
    """

    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)
    priority = models.IntegerField(default=0, db_index=True)
    category = models.CharField(max_length=124, db_index=True)
    name = models.TextField(default=None, null=True)
    bundle_minutes = models.IntegerField(default=0, null=True, blank=True,
        help_text="Time window in minutes for bundling events (0=disabled/no bundling, >0=time window in minutes)")
    bundle_by = models.IntegerField(default=BundleBy.MODEL_NAME_AND_ID, choices=BundleBy.CHOICES,
        help_text="How to group events into incidents")
    bundle_by_rule_set = models.BooleanField(default=True, help_text="Bundle by rule set")
    match_by = models.IntegerField(default=MatchBy.ALL, choices=MatchBy.CHOICES,
        help_text="Rule matching mode")
    # Legacy storage is a comma-chained URL string. Governed writers accept
    # typed handlers and compile them into this column; runtime validation
    # rejects arbitrary jobs/Python paths and direct notification recipients.
    handler = models.TextField(default=None, null=True)
    trigger_count = models.IntegerField(null=True, blank=True,
        validators=[MinValueValidator(1)],
        help_text="Fire handler when incident reaches this many events. Null = fire immediately on first event.")
    trigger_window = models.IntegerField(null=True, blank=True,
        validators=[MinValueValidator(1)],
        help_text="Only count events within this many minutes for the trigger threshold. Null = count all events on the incident.")
    retrigger_every = models.IntegerField(null=True, blank=True,
        validators=[MinValueValidator(1)],
        help_text="Re-fire handler every N additional events after the initial trigger. Null = fire once only.")
    metadata = models.JSONField(default=dict, blank=True)
    is_active = models.BooleanField(default=True)

    class RestMeta:
        SEARCH_FIELDS = ["name"]
        VIEW_PERMS = ["view_security", "security"]
        CREATE_PERMS = ["manage_security", "security"]
        SAVE_PERMS = ["manage_security", "security"]
        DELETE_PERMS = ["manage_security", "security"]
        # Established REST administration remains available for markerless
        # legacy policy. Governed rows add stricter aggregate lifecycle checks
        # in the model hooks below.
        CAN_CREATE = True
        CAN_UPDATE = True
        CAN_DELETE = True
        # The Assistant has dedicated, governed projections and tools.  The
        # generic model tools must never expose handler strings or mutate a
        # policy around the approval/revision boundary.
        DENY_AI = True
        GRAPHS = {
            "default": {
                "fields": [
                    "id", "created", "modified", "priority", "category",
                    "name", "bundle_minutes", "bundle_by",
                    "bundle_by_rule_set", "match_by", "trigger_count",
                    "trigger_window", "retrigger_every", "handler",
                    "metadata", "is_active",
                ],
            },
        }

    def on_rest_pre_save(self, changed_fields, created):
        """Enforce policy mode from the locked persisted row.

        The endpoint owns an outer transaction. Re-reading with
        ``select_for_update`` here means JSON replace, non-dict metadata, and a
        stale in-memory instance cannot forge or erase a server-owned marker.
        ``changed_fields`` is intentionally ignored: JSON updates do not
        reliably populate it.
        """
        from mojo import errors as merrors
        from mojo.apps.incident.services import rule_validation

        try:
            new_mode = rule_validation.policy_mode(self.metadata)
        except rule_validation.RuleValidationError as error:
            raise merrors.ValueException(
                "the policy mode marker is invalid") from error
        if created:
            if new_mode != "compatibility":
                raise merrors.ValueException(
                    "new generic RuleSets require the server-owned "
                    "compatibility marker")
            return

        persisted = _rest_boundary_queryset(type(self)).filter(
            pk=self.pk).values_list("metadata", flat=True).first()
        if persisted is None:
            raise merrors.ValueException("RuleSet no longer exists")
        try:
            old_mode = rule_validation.policy_mode(persisted)
        except rule_validation.RuleValidationError as error:
            raise merrors.ValueException(
                "the stored policy mode marker is invalid") from error
        if old_mode == "governed":
            raise merrors.ValueException(
                "governed RuleSets require the versioned aggregate action")
        marker_keys = (
            rule_validation.GOVERNED_METADATA_KEY,
            rule_validation.COMPATIBILITY_METADATA_KEY)
        old_markers = ({key: persisted[key] for key in marker_keys
                        if isinstance(persisted, dict) and key in persisted})
        new_markers = ({key: self.metadata[key] for key in marker_keys
                        if isinstance(self.metadata, dict) and key in self.metadata})
        if old_mode != new_mode or old_markers != new_markers:
            raise merrors.ValueException(
                "the policy mode marker is server-owned")

    def on_rest_pre_delete(self):
        from mojo import errors as merrors
        from mojo.apps.incident.services import rule_validation
        persisted = _rest_boundary_queryset(type(self)).filter(
            pk=self.pk).values_list("metadata", flat=True).first()
        if persisted is None:
            raise merrors.ValueException("RuleSet no longer exists")
        try:
            mode = rule_validation.policy_mode(persisted)
        except rule_validation.RuleValidationError as error:
            raise merrors.ValueException(
                "the stored policy mode marker is invalid") from error
        if mode == "governed":
            raise merrors.ValueException(
                "governed RuleSets require the versioned aggregate action")

    def atomic_save(self):
        """Let the compatibility endpoint own the aggregate transaction.

        MojoModel's legacy implementation commits after every save, which is
        intentionally impossible inside the endpoint's locking atomic block.
        Direct callers keep that behavior; REST compatibility writes defer the
        commit to their outer marker/audit transaction.
        """
        self.save()
        if not transaction.get_connection().in_atomic_block:
            transaction.commit()


    def run_handler(self, event, incident=None, idempotency_prefix=None,
                    strict=False, *, publisher=None):
        """
        Dispatch all handlers configured on this RuleSet as async jobs.

        Each handler spec in the chain is published as a separate job via
        `jobs.publish()`. The job function (`execute_handler`) loads the
        event/incident and runs the handler in the background.

        Args:
            event (Event): The event that triggered this handler.
            incident (Incident|None): The incident created for this event (if any).

        Returns:
            bool: True if at least one job was published, False otherwise.
        """
        if not self.handler:
            return False

        try:
            from mojo.apps.incident.services import rule_validation
            mode = rule_validation.policy_mode(self.metadata)
            governed = mode == "governed"
            if governed:
                normalized = rule_validation.validate_existing(self)
                handler_chain = normalized["handler"]
            else:
                # Compatibility path: markerless policies keep their existing
                # URL handler chains and are durably labelled as legacy work.
                handler_chain = self.handler
            if publisher is None:
                from mojo.apps import jobs
                publisher = jobs.publish

            specs = re.split(
                r',(?=(?:job|email|sms|notify|ticket|maestro|block|llm|resolve)://)',
                handler_chain)
            published = False

            for index, spec in enumerate(filter(None, [s.strip() for s in specs])):
                handler_url = urlparse(spec)
                if handler_url.scheme not in ("job", "email", "sms", "notify", "block", "ticket", "maestro", "llm", "resolve"):
                    continue

                payload = {
                    "handler_spec": spec,
                    "execution_mode": "governed" if governed else "legacy",
                    "event_id": event.pk,
                    "incident_id": incident.pk if incident else None,
                }
                if governed:
                    payload.update(
                        handler_schema=rule_validation.HANDLER_JOB_SCHEMA,
                        handler_schema_version=(
                            rule_validation.HANDLER_JOB_SCHEMA_VERSION))
                    if (self.category == "mojosec.web.probe" and
                            self.metadata.get("mojosec_default_version") == 1 and
                            handler_url.scheme == "block"):
                        payload["require_fresh_mojosec_scanner"] = True
                try:
                    publisher(
                        "mojo.apps.incident.handlers.event_handlers.execute_handler",
                        payload,
                        channel="incident_handlers",
                        idempotency_key=(
                            f"{idempotency_prefix}:{index}:"
                            f"{hashlib.sha256(spec.encode('utf-8')).hexdigest()[:12]}"[:64]
                            if idempotency_prefix else None
                        ),
                    )
                    published = True
                except Exception:
                    logger.exception("Failed to publish handler job for %s", spec)
                    # Record failure in history so admins can see it
                    if incident:
                        incident.add_history(f"handler:{handler_url.scheme}",
                            note=f"Handler {spec} failed to publish")
                    if strict:
                        raise

            return published
        except Exception:
            logger.exception("Error dispatching handlers for ruleset %s", self.pk)
            if strict:
                raise
            return False

    def _create_ticket_from_handler(self, event, incident, handler_url, params):
        """
        Create a Ticket from a 'ticket://' handler. Example:
        ticket://?status=open&priority=8&title=Investigate&category=security

        Supported params:
        - title, description, status, priority, category, assignee (user id)
        """
        try:
            from django.contrib.auth import get_user_model
            from mojo.apps.incident.models import Ticket
        except Exception:
            return False

        title = params.get("title") or (event.title or (f"Incident {incident.id}" if incident else "Auto Ticket"))
        description = params.get("description") or (event.details or "")
        status = params.get("status", "open")
        category = params.get("category", "incident")

        # Priority: explicit param -> event.level -> 1
        try:
            priority = int(params.get("priority", event.level if getattr(event, "level", None) is not None else 1))
        except Exception:
            priority = 1

        # Assignee (optional, by user id)
        assignee = None
        assignee_param = params.get("assignee")
        if assignee_param:
            try:
                User = get_user_model()
                assignee = User.objects.filter(id=int(assignee_param)).first()
            except Exception:
                assignee = None

        try:
            ticket = Ticket.objects.create(
                title=title,
                description=description,
                status=status,
                priority=priority,
                category=category,
                assignee=assignee,
                incident=incident,
                metadata={**getattr(event, "metadata", {})},
            )
            return True if ticket else False
        except Exception:
            return False

    @classmethod
    def _create_ruleset(cls, category, name, rules, **kwargs):
        """Helper to create a RuleSet with its Rules if it doesn't exist."""
        ruleset, created = cls.objects.get_or_create(
            category=category,
            name=name,
            defaults=kwargs,
        )
        if created:
            for i, rule_data in enumerate(rules):
                rule_data.setdefault("index", i)
                Rule.objects.create(parent=ruleset, **rule_data)
        return ruleset, created

    @classmethod
    def ensure_default_rules(cls):
        """
        Create all default RuleSets across categories.
        Safe to call multiple times — each method uses get_or_create.
        """
        cls.ensure_ossec_rules()
        cls.ensure_bouncer_rules()
        cls.ensure_auth_rules()
        cls.ensure_health_rules()
        cls.ensure_traffic_rules()
        cls.ensure_catchall_rules()
        from mojo.apps.incident.services.mojosec_defaults import ensure_defaults
        ensure_defaults()

    @classmethod
    def ensure_cloudwatch_rules(cls):
        """Create the opt-in AWS alarm policy without changing generic defaults."""
        from mojo.apps.aws.services.cloudwatch_alarms import SCOPE
        return cls._create_ruleset(
            category=SCOPE,
            name="AWS CloudWatch - Operations",
            priority=10,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.MODEL_NAME_AND_ID,
            bundle_minutes=None,
            handler="notify://perm@manage_security",
            rules=[],
        )

    @classmethod
    def ensure_guardduty_rules(cls):
        """Create the opt-in AWS GuardDuty finding policy.

        Events reach this RuleSet through their `scope` (`aws:guardduty`),
        exactly like the CloudWatch policy — their `category` carries the
        per-finding type suffix and would need one RuleSet per type.

        `MODEL_NAME_AND_ID` is safe here ONLY because the receiver rotates
        `Event.model_id` per occurrence (see
        `mojo.apps.aws.services.guardduty_findings`): the id names the live
        occurrence and changes once its incident is resolved.

        Never added to ensure_default_rules(): like ensure_cloudwatch_rules it
        stays opt-in so non-AWS deployments never get it. Without it the whole
        dispatch path is inert, because a GuardDuty event with no RuleSet
        never sets `should_dispatch`.
        """
        from mojo.apps.aws.services.guardduty_findings import SCOPE
        return cls._create_ruleset(
            category=SCOPE,
            name="AWS GuardDuty - Threat Detection",
            priority=10,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.MODEL_NAME_AND_ID,
            bundle_minutes=None,
            handler="notify://perm@manage_security",
            rules=[
                # Medium and above (severity >= 4.0 maps to level 6). Low and
                # informational findings stay audit-only.
                {"name": "Level >= 6", "field_name": "level",
                 "comparator": ">=", "value": "6", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_aws_version_rules(cls):
        """Create the opt-in AWS managed-service version drift policy.

        The category is `aws:versions`, NOT the event's
        `system:health:aws_versions` — a RuleSet inside the `system:health:`
        namespace would satisfy the incident cronjob's health-defaults
        bootstrap guard and suppress the real health rules. Events reach this
        RuleSet through their `scope`, exactly like the CloudWatch policy.

        Never added to ensure_default_rules(): like ensure_cloudwatch_rules it
        stays opt-in so non-AWS deployments never get it.
        """
        from mojo.apps.aws.services.version_drift import RULESET_CATEGORY
        return cls._create_ruleset(
            category=RULESET_CATEGORY,
            name="Health - AWS Version Drift",
            priority=5,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.NONE,
            handler="notify://perm@manage_security,ticket://?priority=8&category=aws-version-drift&maestro=1",
            rules=[
                # Level 1 is "everything is current" — it must never open a ticket.
                {"name": "Level >= 5", "field_name": "level",
                 "comparator": ">=", "value": "5", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_os_python_rules(cls):
        """Create the opt-in OS Python repair policy (#14766).

        Events from `manage.py report_os_python` reach this RuleSet through
        their `scope` (`deploy:os_python`). Only failed, refused and unknown
        repair outcomes are published (level 5 or higher); healthy and repaired
        nodes are recorded without the rules engine. Never added to
        ensure_default_rules(): like ensure_aws_version_rules it stays opt-in
        per deployment.
        """
        from mojo.apps.incident.management.commands.report_os_python import (
            CATEGORY, RULESET_NAME,
        )
        return cls._create_ruleset(
            category=CATEGORY,
            name=RULESET_NAME,
            priority=5,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.NONE,
            handler="notify://perm@manage_security,ticket://?priority=8&category=os-python&maestro=1",
            rules=[
                {"name": "Level >= 5", "field_name": "level",
                 "comparator": ">=", "value": "5", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_infra_drift_rules(cls):
        """Create the opt-in fleet-drift policy.

        The category is `infra:drift`, NOT the event's
        `system:health:infra_drift` — a RuleSet inside the `system:health:`
        namespace would satisfy the incident cronjob's health-defaults
        bootstrap guard and suppress the real health rules. Events reach this
        RuleSet through their `scope`, exactly like the version-drift policy.

        NOTIFY ONLY, no `ticket://`. Drift is a reconciliation the operator
        does in System Setup in a minute, and on an externally-managed estate
        it is expected state that will recur until someone records the node —
        a ticket per run would be a board full of the same two lines.

        Never added to ensure_default_rules(): like ensure_aws_version_rules it
        stays opt-in so non-AWS deployments never get it.
        """
        from mojo.apps.aws.services.infra_drift import RULESET_CATEGORY
        return cls._create_ruleset(
            category=RULESET_CATEGORY,
            name="Health - Infrastructure Drift",
            priority=5,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.NONE,
            handler="notify://perm@manage_security",
            rules=[
                # Level 4 is "a read did not answer" — worth the health-strip
                # row, not worth waking anyone. Only real drift notifies.
                {"name": "Level >= 5", "field_name": "level",
                 "comparator": ">=", "value": "5", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_catchall_rules(cls):
        """
        Create a catch-all RuleSet that matches any event without a specific ruleset.
        Uses category="*" as a sentinel — Event.publish() falls back to this
        after scope and category lookups both return None.
        Safe to call multiple times — uses get_or_create.
        """
        cls._create_ruleset(
            category="*",
            name="Catch-All - Default Bundling",
            priority=9999,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=BundleMinutes.THIRTY_MINUTES,
            rules=[
                {"name": "Level >= 1", "field_name": "level",
                 "comparator": ">=", "value": "1", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_ossec_rules(cls):
        """
        Create default OSSEC RuleSets and Rules.
        Safe to call multiple times — uses get_or_create.

        Philosophy:
        - Events = audit trail (everything gets recorded)
        - Incidents = bundled events worth reviewing (avoid noise)
        - Tickets = only for unusual things requiring human action

        Most OSSEC noise (brute force, bot scanning) just gets blocked and forgotten.
        No incidents or tickets for routine attacks.

        Priority order (lower = checked first):
          1  - Known bot/scanner patterns → block, no incident
          2  - Local audit noise (login session opened/closed) → ignore, no incident
          3  - SSH single probe (5710) → block, no incident
          5  - SSH brute force (5712/5720/5551/5758) → block, no incident
          6  - Generic web errors (400/404/405) → block short, no incident
         10  - Web attack 31104 → block, no incident
         50  - Critical severity (level >= 12) → block + incident (unusual, worth reviewing)
        """

        # 1) Known bot/scanner URL patterns — block and ignore
        # Matches ANY rule (bots probing for php, asp, git, wordpress, etc.)
        cls._create_ruleset(
            category="ossec",
            name="OSSEC - Bot/Scanner URL Patterns",
            priority=1,
            match_by=MatchBy.ANY,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=0,
            handler="block://?ttl=600&fleet_wide=1",
            rules=[
                {"name": "Suspicious URL extensions",
                 "field_name": "http_url",
                 "comparator": "regex",
                 "value": r"\.php\d*\b|\.git[x]?\b|\.asp[x]?\b|\.env[x]?\b|\bcgi-bin\b|wp-content\b|wlwmanifest\b|locale\.json\b|\.jsp\b|\.cfm\b|\.pl\b|\.cgi[x]?\b|dns\-query\b",
                 "value_type": "str"},
                {"name": "Suspicious URL paths",
                 "field_name": "http_url",
                 "comparator": "regex",
                 "value": r"/git/\b|/wlwmanifest\.xml\b|/\.well-known/security\.txt|/autodiscover/|/remote/login|/owa/|/ecp/",
                 "value_type": "str"},
                {"name": "Suspicious in details",
                 "field_name": "details",
                 "comparator": "regex",
                 "value": r"\.php\d*\b|\.git[x]?\b|\.asp[x]?\b|\.env[x]?\b|\bcgi-bin\b|wp-content\b|wlwmanifest\b|locale\.json\b|\.jsp\b|\.cfm\b|\.pl\b|\.cgi[x]?\b|dns\-query\b|/vendor/phpunit\b|/vendor/[^/]+/[^/]+/eval-stdin",
                 "value_type": "str"},
            ],
        )

        # 2) Local audit noise — PAM login session events carry no source IP and are not
        # attacks. Just ignore them so they never surface as admin-visible incidents.
        cls._create_ruleset(
            category="ossec",
            name="OSSEC - Login Session Noise",
            priority=2,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.NONE,
            bundle_minutes=0,
            handler="ignore",
            rules=[
                {"name": "Login session opened/closed",
                 "field_name": "details",
                 "comparator": "regex",
                 "value": r"Login session (opened|closed)\.",
                 "value_type": "str"},
            ],
        )

        # 3) SSH single probe — OSSEC rule 5710 fires on the FIRST attempt with a
        # non-existent username. One probe per scanner IP, so they never trip the
        # multi-attempt brute-force rules. Block the IP and move on — no incident needed.
        cls._create_ruleset(
            category="ossec",
            name="OSSEC - SSH Single Probe (5710)",
            priority=3,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=0,
            handler="block://?ttl=3600&fleet_wide=1",
            rules=[
                {"name": "Non-existent user first probe (5710)",
                 "field_name": "rule_id",
                 "comparator": "==", "value": "5710", "value_type": "int"},
            ],
        )

        # 4) SSH Brute Force — block and ignore, this is just noise
        cls._create_ruleset(
            category="ossec",
            name="OSSEC - SSH Brute Force",
            priority=5,
            match_by=MatchBy.ANY,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=0,
            handler="block://?ttl=3600&fleet_wide=1",
            rules=[
                {"name": "Max auth attempts (5758)",
                 "field_name": "rule_id",
                 "comparator": "==", "value": "5758", "value_type": "int"},
                {"name": "Brute force (5712)",
                 "field_name": "rule_id",
                 "comparator": "==", "value": "5712", "value_type": "int"},
                {"name": "Multiple failures (5720)",
                 "field_name": "rule_id",
                 "comparator": "==", "value": "5720", "value_type": "int"},
                {"name": "Repeated auth failure (5551)",
                 "field_name": "rule_id",
                 "comparator": "==", "value": "5551", "value_type": "int"},
            ],
        )

        # 5) Generic web errors (400/404/405) — scanner probes hitting arbitrary paths.
        # Not targeted attacks, just internet background noise. Short block and discard.
        # This runs AFTER the bot/scanner URL pattern check (priority 1) so specific
        # URL patterns that deserve a longer block are already handled above.
        # Gate: 10 web 4xx from one IP in 10 minutes. A single 404 is a stale
        # bookmark, a dead link in an email, or a mis-typed URL — it is not
        # evidence of anything. A sweep produces dozens in seconds.
        # bundle_minutes must cover the counting window: with bundling disabled
        # every event lands on its own incident, the count never climbs past 1,
        # and the gate would disable the rule instead of loosening it.
        cls._create_ruleset(
            category="ossec",
            name="OSSEC - Generic Web Errors",
            priority=6,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=10,
            trigger_count=10,
            trigger_window=10,
            handler="block://?ttl=300&fleet_wide=1",
            rules=[
                {"name": "Web 400/404/405 in details",
                 "field_name": "details",
                 "comparator": "regex",
                 "value": r"^Web (Attack )?4(?:0[045])\b",
                 "value_type": "str"},
            ],
        )

        # 6) Web Attack Detection (rule 31104) — block and ignore
        cls._create_ruleset(
            category="ossec",
            name="OSSEC 31104 - Web Attack Detection",
            priority=10,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=0,
            handler="block://?ttl=600&fleet_wide=1",
            rules=[
                {"name": "Rule ID is 31104", "field_name": "rule_id",
                 "comparator": "==", "value": "31104", "value_type": "int"},
            ],
        )

        # 7) Critical Severity — level 12+ is unusual, create incident for review
        # This is the only default that creates an incident — something unexpected happened
        cls._create_ruleset(
            category="ossec",
            name="OSSEC - Critical Severity",
            priority=50,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=60,
            handler="block://?ttl=3600&fleet_wide=1",
            rules=[
                {"name": "Severity >= 12", "field_name": "level",
                 "comparator": ">=", "value": "12", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_auth_rules(cls):
        """
        Create default RuleSets for authentication security events.
        Safe to call multiple times — uses get_or_create.

        Auth events that indicate automated probing get IP-blocked.
        Single wrong passwords and MFA typos are noise (below incident threshold).
        """

        # Credential stuffing — unknown usernames at level 8.
        # Gate: 25 unknown-username attempts from one IP in an hour. A single
        # typo — or a person who forgot which email they signed up with — must
        # never block an office, a school, or a CGNAT egress, and one event is
        # exactly what that looks like. 25 in an hour is a list being worked.
        cls._create_ruleset(
            category="login:unknown",
            name="Auth - Credential Stuffing",
            priority=5,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=60,
            trigger_count=25,
            trigger_window=60,
            handler="block://?ttl=1800&fleet_wide=1",
            rules=[
                {"name": "Level >= 8", "field_name": "level",
                 "comparator": ">=", "value": "8", "value_type": "int"},
            ],
        )

        # Password brute force — sustained wrong-password attempts at level >= 5.
        # The login view emits invalid_password at level 5 once a username has been
        # resolved, so this rule fires only after multiple failed guesses against
        # known accounts from the same IP.
        cls._create_ruleset(
            category="invalid_password",
            name="Auth - Password Brute Force",
            priority=5,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=15,
            trigger_count=5,
            trigger_window=15,
            handler="block://?ttl=1800&fleet_wide=1",
            rules=[
                {"name": "Level >= 5", "field_name": "level",
                 "comparator": ">=", "value": "5", "value_type": "int"},
            ],
        )

        # Bouncer token abuse — forged, malformed or out-of-scope tokens.
        # Only tampering reaches level 7 (mojo/decorators/bouncer.py); expiry,
        # double-submit and IP handoff report at level 4 and never match here.
        # Gate: 10 tampered tokens from one IP in 30 minutes — a stale browser
        # tab retrying must never be enough.
        cls._create_ruleset(
            category="security:bouncer:token_invalid",
            name="Auth - Bouncer Token Abuse",
            priority=5,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=30,
            trigger_count=10,
            trigger_window=30,
            handler="block://?ttl=1800&fleet_wide=1",
            rules=[
                {"name": "Level >= 7", "field_name": "level",
                 "comparator": ">=", "value": "7", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_traffic_rules(cls):
        """
        Create the default RuleSet for traffic-concentration events (DM-042).
        Safe to call multiple times — uses get_or_create.

        These are authenticated identities dominating API traffic — never
        IP-block (CGNAT collateral; the abuser has valid credentials and can
        rotate IPs). Notify security staff so they can use the account-level
        kill switch (disable) or tighten the identity's limits.
        """
        cls._create_ruleset(
            category="traffic:concentration",
            name="Traffic - Authenticated Concentration",
            priority=5,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.MODEL_NAME_AND_ID,   # one incident per identity
            bundle_minutes=BundleMinutes.ONE_HOUR,
            handler="notify://perm@manage_security",
            rules=[
                {"name": "Level >= 6", "field_name": "level",
                 "comparator": ">=", "value": "6", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_health_rules(cls):
        """
        Create default RuleSets for infrastructure health events.
        Safe to call multiple times — uses get_or_create.

        IMPORTANT: Health events are NOT attacks — never block IPs.
        The right response is notify humans and create tickets for critical issues.
        """

        # Runner down — critical, needs immediate human attention.
        # A dead job runner means async work (handlers, learning, broadcasts) is stalled.
        cls._create_ruleset(
            category="system:health:runner",
            name="Health - Runner Down",
            priority=1,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.HOSTNAME,
            bundle_minutes=30,
            handler="notify://perm@manage_security,ticket://?priority=9",
            rules=[
                {"name": "Level >= 10", "field_name": "level",
                 "comparator": ">=", "value": "10", "value_type": "int"},
            ],
        )

        # Scheduler missing — critical, no cron jobs running.
        # Health checks themselves will stop if the scheduler is gone.
        cls._create_ruleset(
            category="system:health:scheduler",
            name="Health - Scheduler Missing",
            priority=1,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.NONE,
            bundle_minutes=60,
            handler="notify://perm@manage_security,ticket://?priority=9",
            rules=[
                {"name": "Level >= 10", "field_name": "level",
                 "comparator": ">=", "value": "10", "value_type": "int"},
            ],
        )

        # TCP connection overload — could be connection leak, DDoS, or load spike.
        # Notify but don't create a ticket — often self-resolving.
        cls._create_ruleset(
            category="system:health:tcp",
            name="Health - TCP Connection Overload",
            priority=5,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.HOSTNAME,
            bundle_minutes=30,
            handler="notify://perm@manage_security",
            rules=[
                {"name": "Level >= 8", "field_name": "level",
                 "comparator": ">=", "value": "8", "value_type": "int"},
            ],
        )

    @classmethod
    def ensure_bouncer_rules(cls):
        """
        Create default RuleSets for bouncer events.
        Safe to call multiple times — uses get_or_create.

        Bouncer events that indicate confirmed malicious activity should
        escalate to firewall-level IP blocks. Medium-confidence blocks
        (score 60-79) are left for LLM/human triage.
        """

        # Honeypot credential stuffing — always block.
        # If someone POSTs credentials to a decoy page, they're malicious.
        cls._create_ruleset(
            category="security:bouncer:honeypot_post",
            name="Bouncer - Honeypot Credential Stuffing",
            priority=1,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=30,
            handler="block://?ttl=3600&fleet_wide=1",
            rules=[
                {"name": "Level >= 9", "field_name": "level",
                 "comparator": ">=", "value": "9", "value_type": "int"},
            ],
        )

        # Coordinated bot campaign — block longer + notify admin.
        # Campaign detection means 5+ distinct blocks with the same signal pattern.
        cls._create_ruleset(
            category="security:bouncer:campaign",
            name="Bouncer - Bot Campaign Detection",
            priority=1,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=60,
            handler="block://?ttl=86400&fleet_wide=1,notify://perm@manage_security",
            rules=[
                {"name": "Level >= 10", "field_name": "level",
                 "comparator": ">=", "value": "10", "value_type": "int"},
            ],
        )

        # High-confidence bouncer block (score 80+) — block IP.
        # Score 60-79 is handled by LLM/human triage (no rule created).
        # Gate: 3 high-score blocks from one IP in 30 minutes. The score is a
        # heuristic on browser signals, so one hit can be a privacy extension,
        # an odd corporate browser build, or a headless integration test — the
        # firewall should wait for the pattern to repeat.
        cls._create_ruleset(
            category="security:bouncer:block",
            name="Bouncer - High Confidence Bot Block",
            priority=1,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=30,
            trigger_count=3,
            trigger_window=30,
            handler="block://?ttl=3600&fleet_wide=1",
            rules=[
                {"name": "Risk score >= 80", "field_name": "risk_score",
                 "comparator": ">=", "value": "80", "value_type": "int"},
            ],
        )

        # ── In-session enforcement rules (continuous stream scorer) ──
        # Freeze band — confirmed bot inside an authenticated session.
        # Block IP fleet-wide for 24h.
        # Gate: 3 freeze-band sessions from one IP in an hour. The penalty here
        # is a full day of firewall, so one scorer verdict — which a paused
        # laptop or an accessibility tool can produce — is far too cheap a
        # trigger for it.
        cls._create_ruleset(
            category="security:bouncer:session_freeze",
            name="Bouncer - In-Session Freeze",
            priority=1,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=60,
            trigger_count=3,
            trigger_window=60,
            handler="block://?ttl=86400&fleet_wide=1,notify://perm@manage_security",
            rules=[
                {"name": "Level >= 9", "field_name": "level",
                 "comparator": ">=", "value": "9", "value_type": "int"},
            ],
        )

        # Shadow-ban band — suspected bot, isolated rather than blocked outright.
        # Notify ops but don't auto-block — app handles via flag.
        cls._create_ruleset(
            category="security:bouncer:session_shadow_ban",
            name="Bouncer - In-Session Shadow Ban",
            priority=1,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=60,
            handler="notify://perm@manage_security",
            rules=[
                {"name": "Level >= 8", "field_name": "level",
                 "comparator": ">=", "value": "8", "value_type": "int"},
            ],
        )

        # Step-up band — require fresh bouncer challenge on next sensitive action.
        # No firewall action; logged for visibility.
        cls._create_ruleset(
            category="security:bouncer:session_step_up",
            name="Bouncer - In-Session Step-Up Required",
            priority=2,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=60,
            handler="",
            rules=[
                {"name": "Level >= 6", "field_name": "level",
                 "comparator": ">=", "value": "6", "value_type": "int"},
            ],
        )

        # Monitor band — low-confidence suspicion. Logged only.
        cls._create_ruleset(
            category="security:bouncer:session_suspect",
            name="Bouncer - In-Session Suspect",
            priority=3,
            match_by=MatchBy.ALL,
            bundle_by=BundleBy.SOURCE_IP,
            bundle_minutes=60,
            handler="",
            rules=[],
        )

    def check_rules(self, event):
        """
        Checks if an event satisfies the rules in this RuleSet based
        on the match_by configuration.

        Args:
            event (Event): The event to check against the RuleSet.

        Returns:
            bool: True if the event matches the RuleSet, False otherwise.
        """
        if self.match_by == MatchBy.ALL:
            return self.check_all_match(event)
        return self.check_any_match(event)

    def check_all_match(self, event):
        """
        Checks if an event satisfies all rules in this RuleSet.
        A RuleSet with no conditions matches every event in its category.

        Args:
            event (Event): The event to check.

        Returns:
            bool: True if the event matches all rules, False otherwise.
        """
        rules = list(self.rules.order_by("index"))
        if not rules:
            return True  # no conditions — catch-all for the category
        return all(rule.check_rule(event) for rule in rules)

    def check_any_match(self, event):
        """
        Checks if an event satisfies any rule in this RuleSet.
        A RuleSet with no conditions matches every event in its category.

        Args:
            event (Event): The event to check.

        Returns:
            bool: True if the event matches any rule, False otherwise.
        """
        rules = list(self.rules.order_by("index"))
        if not rules:
            return True  # no conditions — catch-all for the category
        return any(rule.check_rule(event) for rule in rules)

    @classmethod
    def check_by_category(cls, category, event):
        """
        Iterates over RuleSets in a category ordered by priority, checking
        if the event satisfies any of the RuleSets.

        Args:
            category (str): The category of the RuleSets to check.
            event (Event): The event to check.

        Returns:
            RuleSet: The first RuleSet that matches the event, or None if no matches are found.
        """
        for rule_set in cls.objects.filter(category=category, is_active=True).order_by("priority"):
            if rule_set.check_rules(event):
                return rule_set
        return None


class Rule(models.Model, MojoModel):
    """
    A Rule represents a single condition that can be checked against an event.
    Each rule belongs to a specific RuleSet and defines how to compare event data fields.

    Attributes:
        created (datetime): The timestamp when the Rule was created.
        modified (datetime): The timestamp when the Rule was last modified.
        parent (RuleSet): The RuleSet to which this Rule belongs.
        name (str): The name of the Rule.
        index (int): The order in which this Rule should be checked within its RuleSet.
        comparator (str): The operation used to compare the event field value with a target value.
        field_name (str): The name of the field in the event to check against.
        value (str): The target value to compare the event field value with.
        value_type (str): The type of the target value (e.g., int, float).
        is_required (int): Indicates if this Rule is mandatory for an event to match. 0=no, 1=yes.
    """

    created = models.DateTimeField(auto_now_add=True)
    modified = models.DateTimeField(auto_now=True)
    parent = models.ForeignKey(RuleSet, on_delete=models.CASCADE, related_name="rules")
    name = models.TextField(default=None, null=True)
    index = models.IntegerField(default=0, db_index=True)
    comparator = models.CharField(max_length=32, default="==")
    field_name = models.CharField(max_length=124, default=None, null=True)
    value = models.TextField(default="")
    value_type = models.CharField(max_length=10, default="int")
    is_required = models.IntegerField(default=0)  # 0=no 1=yes

    class RestMeta:
        SEARCH_FIELDS = ["details"]
        VIEW_PERMS = ["view_security", "security"]
        CREATE_PERMS = ["manage_security", "security"]
        SAVE_PERMS = ["manage_security", "security"]
        DELETE_PERMS = ["manage_security", "security"]
        CAN_CREATE = True
        CAN_UPDATE = True
        CAN_DELETE = True
        DENY_AI = True
        GRAPHS = {
            "default": {
                "fields": [
                    "id", "created", "modified", "name", "index",
                    "comparator", "field_name", "value", "value_type",
                    "is_required",
                ],
                "extra": ["parent_id"],
            },
        }

    @staticmethod
    def _assert_legacy_rest_parents(parent_ids):
        from mojo import errors as merrors
        from mojo.apps.incident.services import rule_validation
        parents = list(_rest_boundary_queryset(RuleSet).filter(
            pk__in=parent_ids).order_by("pk").values("pk", "metadata"))
        if len(parents) != len(parent_ids):
            raise merrors.ValueException("RuleSet parent no longer exists")
        for parent in parents:
            try:
                mode = rule_validation.policy_mode(parent["metadata"])
            except rule_validation.RuleValidationError as error:
                raise merrors.ValueException(
                    "the stored parent policy mode marker is invalid") from error
            if mode == "governed":
                raise merrors.ValueException(
                    "governed RuleSets require the versioned aggregate action")

    @staticmethod
    def _lock_parent_rows(parent_ids):
        """Lock every affected aggregate in one canonical parent-first order."""
        from mojo import errors as merrors

        expected = sorted(set(parent_ids))
        locked = list(RuleSet.objects.select_for_update().filter(
            pk__in=expected).order_by("pk").values_list("pk", flat=True))
        if locked != expected:
            raise merrors.ValueException("RuleSet parent no longer exists")

    @classmethod
    def _lock_and_revalidate(cls, pk, observed_parent_id):
        """Acquire the child after its parents and reject stale discovery."""
        from mojo import errors as merrors

        persisted_parent_id = cls.objects.select_for_update().filter(
            pk=pk).values_list("parent_id", flat=True).first()
        if persisted_parent_id is None:
            raise merrors.ValueException("Rule no longer exists")
        if persisted_parent_id != observed_parent_id:
            raise merrors.ValueException(
                "Rule parent changed; reload and retry", code=409, status=409)
        return persisted_parent_id

    def on_rest_pre_save(self, changed_fields, created):
        old_parent_id = None
        if not created:
            # Discovery is intentionally unlocked. The real boundary locks
            # sorted parents first, then the child, and revalidates this value.
            old_parent_id = type(self).objects.filter(
                pk=self.pk).values_list("parent_id", flat=True).first()
        parent_ids = {value for value in (old_parent_id, self.parent_id)
                      if value is not None}
        self._assert_legacy_rest_parents(parent_ids)
        if not created and transaction.get_connection().in_atomic_block:
            self._lock_and_revalidate(self.pk, old_parent_id)

    def on_rest_pre_delete(self):
        from mojo import errors as merrors
        parent_id = type(self).objects.filter(
            pk=self.pk).values_list("parent_id", flat=True).first()
        if parent_id is None:
            raise merrors.ValueException("Rule no longer exists")
        self._assert_legacy_rest_parents({parent_id})
        if transaction.get_connection().in_atomic_block:
            self._lock_and_revalidate(self.pk, parent_id)

    def atomic_save(self):
        """Defer commit to the endpoint's parent/marker locking boundary."""
        self.save()
        if not transaction.get_connection().in_atomic_block:
            transaction.commit()

    def save(self, *args, **kwargs):
        """Persist the condition and advance both aggregate revisions."""
        from django.utils import timezone

        with transaction.atomic():
            old_parent_id = None
            if self.pk and not self._state.adding:
                old_parent_id = type(self).objects.filter(
                    pk=self.pk).values_list("parent_id", flat=True).first()
            parent_ids = {value for value in (
                old_parent_id, self.parent_id) if value is not None}
            self._lock_parent_rows(parent_ids)
            if old_parent_id is not None:
                self._lock_and_revalidate(self.pk, old_parent_id)
            result = super().save(*args, **kwargs)
            if parent_ids:
                RuleSet.objects.filter(pk__in=parent_ids).update(
                    modified=timezone.now())
        return result

    def delete(self, *args, **kwargs):
        """Delete the condition and advance the surviving parent revision."""
        from django.utils import timezone

        with transaction.atomic():
            parent_id = type(self).objects.filter(pk=self.pk).values_list(
                "parent_id", flat=True).first()
            if parent_id is None:
                from mojo import errors as merrors
                raise merrors.ValueException("Rule no longer exists")
            self._lock_parent_rows({parent_id})
            self._lock_and_revalidate(self.pk, parent_id)
            result = super().delete(*args, **kwargs)
            RuleSet.objects.filter(pk=parent_id).update(
                modified=timezone.now())
        return result

    def check_rule(self, event):
        """
        Checks if a field in the event matches the criteria defined in this Rule.

        Args:
            event (Event): The event to check.

        Returns:
            bool: True if the event field matches the criteria, False otherwise.
        """
        from mojo.apps.incident.services import rule_validation

        return rule_validation.evaluate_rule(self, event)

    def _convert_values(self, field_value, comp_value):
        """
        Converts the field and comparison values to the appropriate types.

        Args:
            field_value: The value from the event to be converted.
            comp_value: The value defined in the Rule for comparison.

        Returns:
            tuple: A tuple containing the converted field and comparison values.
        """
        if self.comparator != "contains":
            try:
                if self.value_type == "int":
                    return int(field_value), int(comp_value)
                elif self.value_type == "float":
                    return float(field_value), float(comp_value)
                elif self.value_type == "bool":
                    return bool(field_value), bool(comp_value)
                elif self.value_type == "str":
                    return str(field_value), str(comp_value)
            except ValueError:
                return None, None
        return field_value, comp_value

    def _compare(self, field_value, comp_value):
        """
        Compares the field value to the comparison value using the specified comparator.

        Args:
            field_value: The value from the event to compare.
            comp_value: The target value defined in the Rule for comparison.

        Returns:
            bool: True if the comparison is successful, False otherwise.
        """
        comparators = {
            "==": field_value == comp_value,
            "eq": field_value == comp_value,
            ">": field_value > comp_value,
            ">=": field_value >= comp_value,
            "<": field_value < comp_value,
            "<=": field_value <= comp_value,
            "contains": str(comp_value) in str(field_value),
            "regex": re.search(str(comp_value), str(field_value), re.IGNORECASE) is not None,
        }
        return comparators.get(self.comparator, False)
