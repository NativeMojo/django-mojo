# Django Developer Reference

LLM-optimized reference documentation for building Django applications with the django-mojo framework.

Companion track for REST integrators: [docs/web_developer/README.md](../web_developer/README.md).

## Framework Core

| Section | Description |
|---|---|
| [core/](core/README.md) | MojoModel, REST framework, decorators, middleware, serialization |
| [core/db_reader.md](core/db_reader.md) | Optional database-reader routing, request pinning, and explicit primary/reader scopes |
| [helpers/](helpers/README.md) | logit, dates, settings, settings reference keys, crypto, request, response, redis, and other utilities |
| [deploy/](deploy/README.md) | Node deployment tooling that runs before Django settings exist — S3 config sync, the read-only AWS account audit, foreground job engine control (`jobman`), and node convergence (`node_setup`) |
| [deploy/firewall.md](deploy/firewall.md) | Independent firewall enrollment, expected fleet configuration, runner readiness, and rollback convergence |
| [deploy/provision.md](deploy/provision.md) | AWS provisioning — managed greenfield environments plus a separate exact-reference brownfield fleet mode that prepares only tagged nodes, a shadow NLB and telemetry without touching the existing data plane, DNS, certificates or preserved IPs |

## Built-in Apps

| Section | Description |
|---|---|
| [account/](account/README.md) | User, Group, JWT authentication, permissions, push notifications |
| [account/admin.md](account/admin.md) | Packaged portal-mojo at Admin v2 — pinned artifact, offline vendor/recovery, source-session coordination, package proof and legacy Open Portal |
| [security/](security/README.md) | Security system — incidents, events, rules, handlers, LLM agent, firewall, bouncer integration, health monitoring |
| [security/llm_safety.md](security/llm_safety.md) | Mandatory provider-neutral policy, budgets, ledger, breaker, emergency stop, and duplicate-safe incident LLM dispatch |
| [security/mojosec_sensor.md](security/mojosec_sensor.md) | Settings-free EC2 host sensor — targeted journal/nginx/FIM signals, durable aggregation, and batched incident delivery |
| [security/mojosec_defaults.md](security/mojosec_defaults.md) | Receipt-backed MojoSec policy defaults, reserved rule fields, create-only setup, and revision-bound legacy visibility repair |
| [logging/](logging/README.md) | Database logging (logit app), security incidents, fleet-wide IP blocking |
| [fileman/](fileman/README.md) | File upload, storage backends, renditions |
| [email/](email/README.md) | AWS SES email, templates, mailboxes, inbound handling |
| [aws/credentials.md](aws/credentials.md) | AWS credential modes — static keys, ambient/instance-profile, and cross-account AssumeRole |
| [aws/cloudwatch.md](aws/cloudwatch.md) | CloudWatch monitoring — EC2, RDS, and ElastiCache metrics via boto3 |
| [aws/load_balancer.md](aws/load_balancer.md) | Read-only ELBv2 serving-tier health — balancer, attached target groups, registered-target health, elastic IPs, and bounded denial reporting |
| [aws/guardduty.md](aws/guardduty.md) | GuardDuty findings via EventBridge/SNS — severity policy, dedupe and occurrence contract, bounded metadata, opt-in RuleSet |
| [aws/aws_check.md](aws/aws_check.md) | Audit and safely bootstrap AWS credentials, cron, S3, SES, SNS/CloudWatch, dnsman ACME/certificate state, and incident defaults |
| [aws/s3.md](aws/s3.md) | Bounded S3 inventory, verified public/private posture, private creation, and confirmed version-aware emptying |
| [aws/version_drift.md](aws/version_drift.md) | Daily RDS/Aurora and ElastiCache major-version drift inventory, support deadlines, and the opt-in ticket/board escalation |
| [aws/infra_drift.md](aws/infra_drift.md) | Daily read-only fleet drift scan — what is actually serving traffic vs. the fleet recorded in `EDGE_EXPECTED_TOPOLOGY`, in both directions, as operator-facing prose |
| [aws/costs.md](aws/costs.md) | What the AWS account costs: last month, this month so far, the projected month end and a statement for every finished month, read once a day (paid, off by default) and served from saved numbers |
| [aws/maintenance.md](aws/maintenance.md) | Applying a pending RDS/ElastiCache engine upgrade and the django-mojo framework update — server-derived targets, single flight, and the permission AND |
| [aws/capacity.md](aws/capacity.md) | Adding and removing an app node, an RDS reader, or a cache replica from the portal — server-derived guards, the clone-and-prove join sequence, and what stays an operator task |
| [aws/infrastructure_mode.md](aws/infrastructure_mode.md) | `INFRASTRUCTURE_MODE` — the file-only switch that disables portal infrastructure mutations on installations whose AWS estate is applied by external IaC |
| [aws/admin_email.md](aws/admin_email.md) | Admin portal email management — the locked mailbox-default writer, the posture/summary/dashboard services, and the never-500 test send |
| [dnsman/](dnsman/README.md) | Domains, DNS records across providers, WHOIS/privacy, and centrally-issued TLS certificates |
| [edge/](edge/README.md) | nginx vhosts as structured rows, and the node-side installer that lands certs + vhosts as one validated generation |
| [jobs/](jobs/README.md) | Async job queue — publishing, scheduling, retries, webhooks, broadcasting, monitoring |
| [metrics/](metrics/README.md) | Redis-backed time-series metrics |
| [chat/](chat/README.md) | Real-time chat rooms, messages, reactions, moderation |
| [realtime/](realtime/README.md) | WebSocket pub/sub via Django Channels |
| [phonehub/](phonehub/README.md) | Phone and device management |
| [shortlink/](shortlink/README.md) | URL shortener with OG previews, file links, and click tracking |
| [filevault/](filevault/README.md) | Encrypted file vault |
| [docit/](docit/README.md) | Documentation system |
| [billing/](billing/README.md) | Accounts, plans and subscriptions with an hourly billing run, invoices, discounts, shipping, tax with rates of your own or by Stripe Tax, credit notes, recorded payments, account credit, second approval, online payment, refunds, autopay and payouts through a provider, pay links and printed bills, customer emails, a spreadsheet for accounting and events for your own code. Turn tax on in [billing/README.md](billing/README.md#turn-on-tax). QuickBooks Online can be connected for test documents |
| [assistant/](assistant/README.md) | LLM admin assistant — architecture, tools, extensibility, custom tool registration |
| [assistant/customer_profiles](assistant/customer_profiles.md) | Server-registered read-only customer Assistant, exact scope binding, native private history and safe failure reconciliation |
| [assistant/approvals](assistant/approvals.md) | Per-action assistant confirmations — `PendingAction`, protected tools, explicit MCP delegation, the transports and audit trail |
| [assistant/mcp](assistant/mcp.md) | The Assistant's MCP transport — the stateless resource server at `/api/assistant/mcp`, the enabled gate, the token-kind checks, the tool projection and the per-grant conversation |
| [account/health_snapshot](account/health_snapshot.md) | Protected five-minute health snapshots, failure cursors and source monitoring coverage |
| [assistant/cloud_tools](assistant/cloud_tools.md) | The assistant's cloud/fleet domain — the twenty-four tools, the Admin endpoint each mirrors, the gates they declare, bounding and redaction |
| [assistant/webapp_tools](assistant/webapp_tools.md) | The assistant's `webapp` domain — two-tier authority, the tool table, the bound revisions, `ASSISTANT_ORIGIN`, and the three exclusions |
| [assistant/dns_tools](assistant/dns_tools.md) | Shared wildcard-validation setup tools, target authority, PendingAction bindings, controller handoff and renewal diagnostics |
| [github/](github/README.md) | GitHub App integration — GitHubInstall model, JWT/token service, webhook verification, OAuth login |
| [testit/](testit/Overview.md) | Testing framework and patterns for django-mojo projects |
| [testit/Tiers](testit/Tiers.md) | Test tiers — buckets, presets (`--tier core`/`framework`/`all`), budgets, and how a **consumer** app configures its own tiers (`testit --init`, `apps/tests/testit.json`) |
| [testit/Isolation](testit/Isolation.md) | Per-checkout test isolation — how two worktrees run suites without colliding |

## Quick Start Pattern

Every feature follows the same pattern:

```python
# 1. Model (app/models/my_model.py)
from django.db import models
from mojo.models import MojoModel

class MyModel(models.Model, MojoModel):
    user = models.ForeignKey("account.User", null=True, on_delete=models.SET_NULL)
    group = models.ForeignKey("account.Group", null=True, on_delete=models.SET_NULL)
    name = models.CharField(max_length=255)
    created = models.DateTimeField(auto_now_add=True, editable=False, db_index=True)
    modified = models.DateTimeField(auto_now=True, db_index=True)

    class RestMeta:
        VIEW_PERMS = ["view_mymodel", "owner"]
        SAVE_PERMS = ["manage_mymodel", "owner"]
        GRAPHS = {
            "list": {"fields": ["id", "name", "created"]},
            "default": {"fields": ["id", "name", "created", "modified"]},
        }

# 2. REST endpoint (app/rest/my_model.py)
import mojo.decorators as md
from ..models.my_model import MyModel

@md.URL('mymodel')
@md.URL('mymodel/<int:pk>')
def on_my_model(request, pk=None):
    return MyModel.on_rest_request(request, pk)
```

## Key Conventions

- Always use `request.DATA` (never `request.POST.get()` or `request.GET.get()`) — it is an [`objict`](helpers/objict.md) with attribute access and dot-notation nested keys
- View functions return **plain dicts** — never construct `JsonResponse` manually (see [Return Values](core/decorators.md#return-values))
- List endpoints must NOT end with trailing slashes
- **URL auto-prefix is the Django app directory name** — `@md.URL('session')` in app `wallet` → `/api/wallet/session`. Never use a parent package name.
- **Dynamic URL segments go at the END only** — `book/<int:pk>` is correct; `book/<int:pk>/chapters` is never correct. Use query params or POST data for nested lookups.
- **Use `POST_SAVE_ACTIONS` for model operations** — prefer `on_action_<name>` over dedicated REST endpoints when acting on a specific instance
- Model inheritance: `models.Model, MojoModel` (or `MojoSecrets, MojoModel`)
- Always include `created` and `modified` fields
- Add `user` and `group` FKs when model needs access control
- Never create migration files (user's responsibility)
- Never use Python type hints
