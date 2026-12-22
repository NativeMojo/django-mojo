# Provisioning an AWS environment (`mojo.deploy.provision`)

One command takes an empty AWS account to a running django-mojo environment.
An operator answers eight questions once, commits the answers, and runs `apply`
until it stops finding work.

```bash
python3 -m mojo.deploy.provision init                # eight questions → one file
python3 -m mojo.deploy.provision apply --dry-run     # what it would build, priced
python3 -m mojo.deploy.provision apply               # build it
python3 -m mojo.deploy.provision configure           # config, nodes, HTTPS
python3 -m mojo.deploy.provision admin               # first superuser + login link
python3 -m mojo.deploy.provision status              # what is there now
```

`apply` builds the infrastructure; `configure` turns running instances into a
site that answers over HTTPS; `admin` gets you a login. `apply` is the one you
run more than once.

Everything is `python3 -m`, with no `[project.scripts]` console entry point and
no Django settings anywhere on the path — this runs from a laptop against an
account that has no django-mojo installed in it yet.

## Exact-resource brownfield fleets

The normal commands above own a greenfield topology. They are intentionally
unchanged. An existing application with a live database, cache, buckets,
network, DNS, certificates and public addresses uses a second input language
and two separate commands:

```bash
python3 -m mojo.deploy.provision fleet-status --fleet shadow
python3 -m mojo.deploy.provision fleet-status --fleet shadow --json
python3 -m mojo.deploy.provision fleet-apply --fleet shadow --dry-run
python3 -m mojo.deploy.provision fleet-apply --fleet shadow
```

The declaration is `aws/fleets/<fleet>.json`. It is strict, secret-free and
exact-reference only: unknown keys, unversioned boot objects, cross-account
ARNs, ambiguous node roles and malformed AWS identifiers fail before an AWS
client is built. It is not an environment file with extra switches and
`brownfield` is not a managed size preset.

Abridged only by replacing account-specific values with examples, the schema
is:

```json
{
  "schema_version": 1,
  "manage_dns": false,
  "account_id": "123456789012",
  "region": "us-west-2",
  "project": "maestro",
  "environment": "prod",
  "fleet": "shadow",
  "network": {
    "vpc_id": "vpc-0123456789abcdef0",
    "node_security_group_id": "sg-0123456789abcdef0",
    "public_subnets": [
      {"id": "subnet-0123456789abcdef0", "availability_zone": "us-west-2a", "network_border_group": "us-west-2"},
      {"id": "subnet-1123456789abcdef0", "availability_zone": "us-west-2b", "network_border_group": "us-west-2"}
    ]
  },
  "database": {
    "cluster_arn": "arn:aws:rds:us-west-2:123456789012:cluster:orchestra",
    "identifier": "orchestra",
    "writer_endpoint": "orchestra.cluster.example.rds.amazonaws.com",
    "reader_endpoint": "orchestra.cluster-ro.example.rds.amazonaws.com",
    "port": 5432,
    "database_name": "orchestra",
    "master_user": "postgres",
    "application_user": "maestro_app_next",
    "subnet_group_name": "orchestra-db",
    "security_group_ids": ["sg-1123456789abcdef0"],
    "credential": {
      "provider": "s3",
      "metadata_key": "application-user",
      "object": {"bucket": "maestro-prod-config", "key": "secrets/db.json", "version_id": "db-version", "sha256": "<64 lowercase hex>"}
    }
  },
  "cache": {
    "replication_group_arn": "arn:aws:elasticache:us-west-2:123456789012:replicationgroup:orchestra-cache",
    "identifier": "orchestra-cache",
    "endpoint": "orchestra-cache.example.cache.amazonaws.com",
    "port": 6379,
    "transit_encryption": true,
    "auth_enabled": false,
    "subnet_group_name": "orchestra-cache",
    "security_group_ids": ["sg-2123456789abcdef0"]
  },
  "storage": {
    "config": {"bucket": "maestro-prod-config", "prefix": "config/live"},
    "releases": {"bucket": "maestro-prod-releases", "prefix": "releases"},
    "sites": {"bucket": "maestro-prod-sites", "prefix": "sites"},
    "revisions": {"bucket": "maestro-prod-sites", "prefix": "revisions"},
    "fleet_config": {"bucket": "maestro-prod-config", "prefix": "fleets/shadow"}
  },
  "bootstrap": {
    "stage1": {"bucket": "maestro-prod-config", "key": "bootstrap/stage1.sh", "version_id": "stage1-version", "sha256": "<64 lowercase hex>"},
    "live_config": {"bucket": "maestro-prod-config", "key": "config/live/django.conf", "version_id": "config-version", "sha256": "<64 lowercase hex>"},
    "role_document": {"bucket": "maestro-prod-config", "key": "bootstrap/node-role.json", "version_id": "role-version", "sha256": "<64 lowercase hex>"}
  },
  "nodes": {
    "instance_type": "t3.medium",
    "volume_gb": 40,
    "ami_id": "ami-0123456789abcdef0",
    "key_pair_name": "maestro-prod",
    "session_manager": true,
    "items": [
      {"name": "maestro-api-1", "role": "api", "serving_target": true, "request_service": true, "subnet_id": "subnet-0123456789abcdef0", "availability_zone": "us-west-2a", "instance_profile_arn": "arn:aws:iam::123456789012:instance-profile/maestro-api-fleet"},
      {"name": "maestro-worker-1", "role": "worker", "serving_target": false, "request_service": false, "subnet_id": "subnet-1123456789abcdef0", "availability_zone": "us-west-2b", "instance_profile_arn": "arn:aws:iam::123456789012:instance-profile/maestro-worker-fleet"}
    ],
    "profiles": {
      "api": {"profile_arn": "arn:aws:iam::123456789012:instance-profile/maestro-api-fleet", "role_arn": "arn:aws:iam::123456789012:role/maestro-api-fleet"},
      "worker": {"managed": {"profile_name": "maestro-shadow-worker", "role_name": "maestro-shadow-worker"}}
    }
  },
  "load_balancer": {
    "name": "maestro-shadow-nlb",
    "api_target_group": "maestro-shadow-api",
    "certbot_target_group": "maestro-shadow-http",
    "api_health_path": "/api/maestro/node/ready",
    "certbot_health_path": "/api/version",
    "security_group_id": "sg-3123456789abcdef0",
    "api_preserve_client_ip": true,
    "certbot_preserve_client_ip": true,
    "subnet_ids": ["subnet-0123456789abcdef0", "subnet-1123456789abcdef0"]
  },
  "kms_key_arn": "arn:aws:kms:us-west-2:123456789012:key/01234567-89ab-cdef-0123-456789abcdef",
  "alarm_topic_arn": "arn:aws:sns:us-west-2:123456789012:maestro-alarms",
  "compatibility_instance_ids": ["i-0123456789abcdef0"]
}
```

`credential` is also required for cache when `auth_enabled` is true. A role
profile is either two exact existing ARNs or one migration-owned `managed`
name pair, never both. `compatibility_instance_ids` are explicit existing
servers that may temporarily join the shadow target groups; they are not
adopted as managed nodes.

`load_balancer.api_health_path` and `certbot_health_path` are optional strict
absolute HTTP paths, 1 through 1024 characters, with no whitespace, control
characters, scheme, host, query string or fragment. Omitting either preserves
the managed default, `/api/version`. A brownfield application can instead bind
target admission to its real readiness contract — for example Maestro uses
`/api/maestro/node/ready` so the node role, database and cache are checked with
ASGI/MCP readiness. Every target registered in one target group, including a
`compatibility_instance_ids` legacy server, must answer that group's selected
path. Deploy the readiness route and any required compatibility role to legacy
targets before changing the manifest path; the next `fleet-apply` otherwise
makes those targets unhealthy while it safely converges the owned group in
place.

`load_balancer.security_group_id` is an optional exact, pre-existing NLB
security group. When declared, the provisioner validates the group's VPC,
public 80/443 ingress, and 80/443 egress to the exact node security group; the
node group must admit those ports from the NLB group and must not admit them
from any other security group, CIDR, IPv6 range, or prefix list. The group is
attached in the original `CreateLoadBalancer`
request and is digest-bound. AWS cannot add the first security group to an NLB
created without one, so a missing or wrong group on an existing NLB is blocking
drift, never silently repaired. This is the preferred public-edge boundary: it
prevents direct node access while retaining original client addresses.

`api_preserve_client_ip` and `certbot_preserve_client_ip` are independent,
optional brownfield-only booleans. When declared, preview and apply observe and
converge the exact owned target group's
`preserve_client_ip.enabled=true|false` attribute. Omission leaves AWS and the
managed topology behavior unchanged. When no NLB security group is declared,
setting a value to `false` is a fallback that requires exact VPC-CIDR target
ingress and rejects world ingress. It means the application sees the NLB node
address at the TCP layer instead of the original client address. Trusted
proxy/header configuration and application-visible address attribution belong
to the application deployment; this provisioner does not infer or widen them.

For the database credential, `metadata_key` names the S3 user-metadata field
whose non-secret value must equal `database.application_user`; discovery
refuses a missing or different value without reading the object body. For an
authenticated cache credential the declared metadata key must likewise exist
with a non-empty proof value. This proves the declared credential identity,
not connectivity: the node-side `SELECT 1` and `PING` evidence remains a hard
pre-cutover gate.

### The brownfield safety boundary

`fleet-status` reads and validates the exact account, region, VPC, subnets and
routes, security groups, Aurora/Valkey shape and endpoints, S3 prefix
declarations and versioned object metadata, KMS key, SNS topic, IAM references,
AMI, key pair,
existing declared nodes and migration telemetry. It hashes the redacted result
as the dependency digest and separately hashes the canonical complete action
set `(step, verb, target, detail)`. `fleet-apply` performs that preview, asks
for a typed confirmation, re-observes everything, and refuses before mutation
if either digest changed. A newly needed but otherwise allowed mutation is
therefore not smuggled in after confirmation.

Every AWS collection used for collision detection, ownership, or dependency
inventory is read through all provider pages. A denied or failed later page,
or a provider continuation response without a usable new token, discards the
partial collection and blocks apply. Normal absence of the optional shadow NLB
or target groups remains an empty, creatable result. Storage-prefix declarations
are recorded without listing their contents; only the exact versioned bootstrap
and credential objects are read for metadata proof.

ElastiCache exposes the replication-group endpoint and encryption posture on
the replication group, but exposes its subnet group and VPC security groups on
the member cache clusters. Brownfield discovery follows every declared member
cluster and requires each one to match the manifest before the dependency
digest can pass.

The mutation boundary is a positive allowlist:

| Step | May create or converge | Never does |
|---|---|---|
| identity | only declared migration-owned roles/profiles and their exact runtime policy | modify an exact reused profile or adopt a colliding name |
| nodes | only the exact declared fleet node names, with fleet and application-role tags | stop, replace or modify a live/compatibility instance |
| balancer | the named shadow NLB, its two target groups/listeners, new NLB addresses, and target registration | deregister a target, attach a preserved address, or modify the live edge |
| telemetry | exact fleet log groups, retention and two target-health alarms | adopt or overwrite an untagged same-name group/alarm |

Every mutable resource must either be created in this run or re-observed with
the exact `managed-by`, project, environment, fleet and resource-role tags.
Same-name collisions fail closed. The SDK client independently rejects every
mutation method outside the allowlist, and the reviewed preview independently
checks an exact step/verb/resource-name matrix.

An existing owned node is eligible for target registration only when its
declared instance type, exact AMI, VPC, subnet, AZ, instance profile, sole
security group, running state, root-volume size and root-volume encryption all
match. Hardware or storage drift is blocking; a matching Name tag never makes
the node usable by itself.

Two preview rows deliberately cover subordinate calls as one logical resource
convergence: creating an instance profile includes attaching its newly created
owned role, and creating a log group includes setting its 90-day retention.
Those subordinate SDK methods have their own positive client allowlist entries
and run only after the parent create succeeded. They are not hidden mutations
on a second resource. Tests instrument apply and prove the complete logical
preview, including NLB attributes, listeners, address mappings and target
registration, covers every action apply can reach.

The following are forced false: DNS publication and Route53 changes; ACM or
certificate work; EIP transfer/association of preserved addresses; secrets
rotation; S3 data-plane publication/copy; database, cache, VPC or security
group creation/modification; and all teardown. The normal managed DAG and
commands are not called by fleet mode.

### Node boot and role behavior

Stage 0 downloads `stage1`, the existing live `django.conf`, and the opaque
node-role document by exact S3 version and verifies each declared SHA-256
before execution or installation. The live config is installed locally at
`/opt/api/var/django.conf`; it is never copied or republished in S3. Future
config-sync writes use the separate migration-owned `storage.fleet_config`
prefix. The role document is root-owned `0600`, and `MOJO_NODE_ROLE` plus
`mojo:application-role` carry the opaque application role through boot and
inventory. Only `serving_target` nodes, plus explicit compatibility instance
ids, enter the API target group; workers do not.

That `MOJO_NODE_ROLE` line in `var/bootstrap.conf` is also the third-priority
input to the deploy plane's own role resolution: a project that ships
`aws/node_roles.conf` converges each node through its role and promotes the
bootstrap value into the root-sealed `/etc/mojo/deploy-role.conf` on the next
deploy — see "`node_roles.conf` — one repo, more than one kind of node" in
[README.md](README.md). The opaque `/etc/mojo/node-role.json` document is a
different, application-owned file and is never read by that machinery.

`nodes.items[].request_service` is a separate optional boolean. Omission or
`true` preserves the canonical django-mojo ASGI install, restart and request
probe. `false` makes canonical post-deploy stop and disable
`mojo-asgi.service`, verify that request authority is gone, and skip only its
restart/probe. For an explicit selection, stage 0 writes it into root-owned `0600`
`/etc/mojo/request-service.conf`; post-deploy and config sync open and validate
that sealed file without sourcing it and fail closed on malformed or unsealed
declarations. A persistent systemd drop-in requires the root-only
`/etc/mojo/request-service.enabled` marker, which false roles remove. That
durable refusal survives an older framework rollback or manual start.
`CONFIG_SYNC_RESTART=false` remains a defense in depth, not authority.

An explicit selection is recorded at launch in the
`mojo:request-service=true|false` tag; omission preserves the pre-feature
provider shape and a missing tag remains compatible with the legacy `true`
role only. For explicit declarations discovery also reads the exact EC2 launch
user data and compares its SHA-256-bound bytes with the currently declared
stage-0 projection. A requested false role against missing/true evidence, or
any other mismatch, blocks convergence and requires deliberate node
replacement. The mutable tag alone is never proof, and discovery never reports
the manifest's desired value as observed state. Before cutover, the required
node-side canary additionally proves the sealed `/etc` authority and the exact
active/enabled or inactive/disabled systemd state.
The ordinary brownfield observation principal therefore needs
`ec2:DescribeInstanceAttribute` in addition to `ec2:DescribeInstances`; the
closed runtime allowlist admits only the former's `userData` request made with
an exact declared instance id.

Do not infer `request_service` from `serving_target`. The former controls the
local **framework ASGI lifecycle**; the latter controls **NLB registration**.
An application-owned Sites or MCP service may therefore be a serving target
with framework ASGI disabled. The project's own post-deploy layer remains
responsible for starting and proving MCP, scheduler, executor, Sites,
singleton or other opaque role services. django-mojo does not interpret the
role document or claim those services are healthy.

The managed runtime policy grants unversioned `GetObject` only below declared
storage prefixes and `GetObjectVersion` only on the exact bootstrap and
database/cache credential object keys. It has no credential values and no
permission to republish the existing data plane.

### DNS, TLS and preserved public IP continuity

Fleet preparation is deliberately a shadow operation. It does not change a
single Route53 record, bring-your-own-DNS record, ACM certificate, dnsman
object or existing public IP association. Existing sites continue resolving
to the existing servers throughout preparation. The shadow NLB gets new,
AWS-supplied temporary addresses.

**This package has no cutover command.** It never transfers, releases or
reattaches an elastic IP, and it never remaps a live balancer's subnets. Every
client it builds refuses `DisassociateAddress`, `ReleaseAddress` and
`SetSubnets` by name, on top of the ordinary destructive-prefix guard;
brownfield's positive allowlist also refuses `AssociateAddress`. (Managed
greenfield stable-node EIPs keep their existing association behavior — that is
a different, non-live path.) Moving a public address onto the prepared fleet is
external operator work, performed deliberately elsewhere, by a human.

`manage_dns` is required in every brownfield manifest and must be the literal
`false`. Missing is not treated as false.

#### Declaring addresses that are held elsewhere

One optional manifest field exists, and it changes what preparation *creates*,
never what it *moves*:

```json
{
  "manage_dns": false,
  "nlb_eip_allocations": {
    "us-west-2a": "eipalloc-0123456789abcdef0"
  }
}
```

Declaring it says: *these elastic IPs are already attached to something outside
this fleet.* Preparation responds by building the shadow NLB on AWS temporary
addresses in the normal two subnets, instead of allocating replacement EIPs
that would sit unused beside addresses production already owns. It does not
allocate, tag, attach or adopt the declared allocations, and no AWS call in
this package reads the mapping — only its presence. The exact map is validated
operator evidence of which addresses are spoken for.

Omitting the field is valid and means "nothing is spoken for": preparation
follows the ordinary fixed-address path. A present value is validated exactly,
because a manifest naming the wrong AZ or a typo'd allocation is evidence of
nothing. It must be a non-empty object mapping one or both selected NLB
subnets' availability zones to unique `eipalloc-*` ids, at most one per AZ. An
empty object, a duplicate allocation, an id that is not an `eipalloc-*` string,
a JSON list or object where an id belongs, or an AZ outside the selected NLB
subnets is refused by field name before any AWS access.

One preserved allocation can maintain one public-IP continuity path; it does
**not** create two customer-known ingress addresses. Fixed-IP clients remain
effectively single-ingress/single-AZ until a later edge expansion. Do not
represent one preserved address as a redundant edge. DNS providers that can
point at the NLB name may move independently; providers pinned to an IP need
the external cutover below.

#### Cutover and its reverse are external, and their evidence is yours

Because django-mojo performs no cutover, it also records none. Whoever moves
the address or the DNS record owns the whole procedure: the rehearsal, the
change window, the canaries, the recorded before-and-after state, and a tested
reverse procedure that can put the address or the record back. None of that
evidence is produced, stored or verified by this package, so it must be
captured independently — a `fleet-status` run proves the fleet is ready, and
proves nothing about a cutover.

Note that removing an NLB subnet terminates that AZ's active connections, and
AWS says it can take up to three minutes; clients using a transferred IP can
fail briefly between disassociation and reassociation. Plan the window
accordingly.

### Failure and recovery

- A manifest, dependency, ownership, preview-action or digest failure mutates
  nothing. Correct the declaration or restore the exact dependency and rerun
  `fleet-status`.
- A partial preparation run is resumable. Re-observation recognizes only
  exactly tagged resources, and the converge is idempotent.
- A node that boots without its pinned config/artifact digest matching never
  reaches stage 1. Inspect `/var/log/mojo-stage0.log` and replace the bad pin;
  do not bless different bytes under the old declaration.
- An unhealthy target is `MANUAL` and blocks cutover evidence; the command
  never deregisters or replaces it.
- There is no rollback-by-delete. Before public cutover, recovery is simply to
  leave production DNS/EIPs on the existing servers — preparation touched
  neither. After an external cutover, recovery is that procedure's own reverse
  step, which is the operator's to write and to have tested.

Before any external cutover, retain the JSON `fleet-status`, manifest and
dependency digests, instance/AZ/profile inventory, cloud-init/stage logs,
redacted database `SELECT 1` and cache `PING` results from every role, target
health over the full canary window, DNS answers and TTLs, certificate/SAN
evidence, current EIP allocation/association and network-border-group details,
and a tested reverse procedure. Fleet preparation alone is not cutover
authorization.

## It takes about three `apply` runs, and that is the design

Aurora and ElastiCache take five to fifteen minutes to become usable, and this
package holds **no boto3 waiters** — a waiter would either hang the terminal or
need every poll stubbed in tests. So a fresh account converges in passes:

| Run | What happens |
|---|---|
| 1 | network, security groups, config bucket, secrets, key pair, node role (the setup statement, the agent's scoped log and metric grants, and the `DjangoMojoFilemanCdn` CloudFront grant fileman's CDN delivery runs under), the Aurora cluster and the cache. Stops there: the database has no endpoint yet. |
| 2 | writes the stage-1 payload the booting node reads, and launches the EC2 instances. |
| 3 | attaches the balancer and registers the targets. |

`PENDING` and `SKIPPED` are **progress, not failure**. The exit code stays `0`,
and the summary names which steps are still coming up and tells you to run
`apply` again in a few minutes. There is no state file: resume is
re-observation, every run is safe to interrupt, and running against a converged
account creates nothing at all.

An instance is one of those slow things too, on a smaller scale. Attaching a
node's elastic IP seconds after `run_instances` gets `InvalidInstanceID` — "the
pending instance ... is not in a valid state for this operation" — and that is
reported as `PENDING` (`address.instance_not_ready`), not as a failure: the
address is allocated and reserved, and the next `apply` attaches it. Any other
association error is still `BLIND` and still fails the step.

## The eight questions

`init` needs no AWS credential — it is eight questions and a file.

| # | Question | Notes |
|---|---|---|
| 1 | **AWS profile or role ARN** | Blank uses the ambient chain. A profile name is the path for MFA and long runs. A value starting `arn:` is recorded as `role_arn`. |
| 2 | **Region** | Everything lands here. Moving regions later is a rebuild, not a setting. |
| 3 | **Project slug + environment slug** | Every AWS name is derived from these two. Short, lowercase, permanent — renaming builds a *second* environment beside the first. |
| 4 | **Apex domain** | What the certificate is issued for and what the A records go under, e.g. `example.com`. No scheme, no trailing dot. |
| 5 | **Operator email** | Two jobs: the ACME contact for certificate expiry, **and** the first superuser of the portal — the account you log in with. |
| 6 | **Size preset** | `micro` / `small` / `medium` / `large`, rendered live from `spec.PRESETS`. |
| 7 | **GitHub repository** | `owner/name`. The node clones it; nothing here needs a token. |
| 8 | **Emergency admin CIDRs** | Who may reach port 22. Defaults to *your* current egress address as a `/32`. |

Then five optional questions, every one **off by default**: backup retention
(7 days, or 35), an extra Aurora reader, an extra cache replica, creating the
Route53 hosted zone, and recording a staging environment.

Reader and replica are **additive on top of the preset** — `reader: true` means
"at least one", never "exactly one". Declining the opt-in never removes a reader
the preset asked for.

### The sizes, and which of them finish HTTPS for you

| Preset | Nodes | Database | Cache | Balancer |
|---|---|---|---|---|
| `micro` | 1 x t3.small | db.t4g.medium | cache.t4g.micro | none — HTTPS terminates on the single node |
| `small` | 2 x t3.medium | db.t4g.medium + 1 reader | cache.t4g.micro + 1 replica | NLB |
| `medium` | 4 x m6i.large | db.r6g.large + 1 reader | cache.t4g.medium + 1 replica | NLB |
| `large` | 6 x m6i.large | db.r6g.xlarge + 2 readers | cache.r7g.large + 2 replicas | NLB |

A preset with a balancer gets the `:80` certbot target group and both listeners
built for it, so the ACME HTTP-01 challenge lands on one predictable node and the
certificate finishes without anyone touching a box. `micro` answers `:80` and
`:443` on the node's own elastic IP instead.

`--nlb` forces a balancer onto a preset that would not build one. It is allowed
on `micro` and it is priced.

Growing later is a re-run of `apply` at the bigger preset — `micro` is not a dead
end.

### `admin_cidrs`, and the one thing it refuses quietly

Blank opens SSH to **nobody**, which is a working configuration (Session Manager
still reaches the box) and a far better accident than a world-open one. Every
entry must carry a prefix length: a bare `203.0.113.4` is rejected rather than
assumed to be a `/32`, because a rule that decides who reaches port 22 is not a
place to guess.

`0.0.0.0/0` is **allowed but never quiet**. It requires a second, separate typed
confirmation after being told exactly what it does. It is still permitted,
because refusing outright just moves the rule into the console where nobody
reviews it — but it is the single finding `mojo.deploy.check_setup` grades FAIL
on the accounts this tool builds.

## The environment file

`aws/environments/<env>.json`, committed to git, reviewed like code. It is the
declaration of what the environment **is**, and it is what makes "why does prod
look like this?" a question with an answer that does not depend on whose laptop
you ask.

```json
{
  "admin_cidrs": ["203.0.113.9/32"],
  "apex_domain": "example.com",
  "backups_days": 7,
  "env": "prod",
  "github_repo": "acme/demo",
  "operator_email": "ops@example.com",
  "preset": "small",
  "project": "demo",
  "reader": false,
  "region": "us-west-2",
  "replica": false,
  "route53_zone": false,
  "schema_version": 1,
  "staging": false
}
```

| Key | Meaning |
|---|---|
| `project`, `env` | The two slugs every AWS name is derived from |
| `region` | Where it all lands |
| `apex_domain` | Certificate subject and DNS parent |
| `operator_email` | ACME contact **and** first superuser |
| `preset` | `micro` / `small` / `medium` / `large` |
| `github_repo` | `owner/name` |
| `aws_profile` **or** `role_arn` | Which credential this environment is usually built with. Keep one; a CLI flag overrides it. |
| `admin_cidrs` | List of CIDR blocks allowed to reach `:22` |
| `backups_days` | `7` or `35` |
| `reader`, `replica` | Additive opt-ins on top of the preset |
| `nlb` | Force a balancer the preset would not build |
| `route53_zone` | Create the hosted zone if absent |
| `staging` | Recorded intent only — never provisions a second environment |
| `infrastructure_mode` | `managed` (default) or `external` — see below |
| `schema_version` | `1`. An unrecognized version refuses rather than guessing at the fields |

### No secrets, ever, enforced by an allowlist

`save()` writes the keys in that table **and refuses any other key outright** —
an allowlist, not a denylist of secret-shaped names. A denylist misses
`bootstrap_token` and false-positives on an honest future field like
`ssh_key_pair_name`; an allowlist makes adding a field a deliberate schema
change with a review moment attached.

Generated secrets — the database password, the Django secret key, the node's
private SSH key — live in **`bootstrap-secrets.json` in the config bucket**,
written by the provisioner and read back by the booting node. They are never
asked for at the prompt and never written into the environment file.

One of them does reach the operator's disk, deliberately: `configure` and
`admin` copy `ssh_private_key` to `~/.ssh/<project>-<env>.pem` at mode `0600`
so they can SSH to the nodes without the operator extracting it from that JSON
by hand — see [`--identity` below](#flags). The path is printed; the key itself
is never printed, logged, or put into a finding.

`init` over an existing file **prefills every answer and preserves keys this
version does not recognize**, so a file written by a newer django-mojo survives
a round-trip. Preservation is bounded to bytes that were already in that same
file — nothing typed at a prompt can enter the file under an unknown name.

Keys are sorted, indented two spaces, and end with one newline, so the diff is
stable and readable.

## `apply`, and the order of its gate

Every step can only make the run *less* likely to proceed. The AWS mutation is
the last thing that happens.

1. **`--override-external` together with `--yes` is refused** before anything is
   read. No file content makes that combination sensible.
2. **Load and validate the environment file.** Absent, unreadable, not JSON, an
   unknown `schema_version`, or a value AWS would reject (a bad slug, a
   32-character-plus target group name, a malformed CIDR) → exit `2`, path
   named, no traceback, and **no AWS call made**. The prompt check is not the
   only check: a hand-edited file is validated through exactly the same
   functions.
3. **External-mode gate** (below) → exit `3`.
4. **Build the clients and echo the account id, region, project-env and
   preset.** The account is named *before* the preview, because "wrong account"
   is the mistake that costs an afternoon and it is invisible in a plan that
   only lists resource names.
5. **`plan.observe()`** — read-only.
6. **The preview**: `N create · N modify · N leave` from the finding statuses,
   then the approximate monthly cost table. The `leave` count is the one that
   matters on a re-run — it is the evidence that a second `apply` creates
   nothing.
7. **`--dry-run` stops here, exit 0.** `plan.apply` is not reached on that path
   at all — structurally, not by every ensure function honouring an
   `apply=False` argument — and a test asserts it was never called.
8. **A literal typed `yes`.** Not `y`, not Enter. `--yes` skips it; a
   non-interactive stdin without `--yes` exits `2`, because there is nobody to
   confirm.
9. **`plan.apply()`**, then the findings and the summary.

Ctrl-C anywhere is one line and exit `130`. Re-run `apply` to resume; there is
nothing to clean up.

### The cost table

Approximate US on-demand list prices, before data transfer. It exists so a
number is on screen before the button is pressed — it is not a billing
integration and is not meant to be one. The **load balancer line appears exactly
when an NLB will exist after this run**, because an estimate listing a resource
the run will not build is worse than no estimate: it is the number someone
budgets against. The node-addresses line follows the same rule: it appears
without a balancer, or behind one when `stable_node_ips` pins per-node
outbound addresses.

## Flags

| Flag | Applies to | Meaning |
|---|---|---|
| `--env` | all | Which environment file (default `prod`) |
| `--project-root` | all | The directory holding `aws/environments/` (default `.`) |
| `--profile` | all | `~/.aws` profile. **The path for MFA and long runs.** |
| `--role-arn` | all | Assume this role once, no MFA, no refresh |
| `--dry-run` | `apply`, `configure`, `admin` | Observe and preview, then stop. On `configure` this is before the first byte is published and before the first SSH connection |
| `--yes` | `apply` | Skip the typed confirmation |
| `--override-external` | `apply` | One run against an `external` environment |
| `--nlb` | all | Build a balancer the preset would not |
| `--stable-node-ips` | all | Give every node its own elastic IP even behind a balancer — fixed outbound addresses for providers that allowlist caller IPs (env-file key: `stable_node_ips`). DNS still points at the NLB. The Admin capacity panel's "Stable outbound IPs" control is the runtime form of the same policy; a panel disable will be re-attached by the next `apply`, so change both or expect that |
| `--skip-certificate` | `configure` | Converge the nodes, leave the placeholder certificate in place |
| `--ssh-user` | `configure`, `admin` | The account to reach the nodes as (default `ec2-user`) |
| `--identity` | `configure`, `admin` | Private key to authenticate with. **Rarely needed** — see below |
| `--email` | `admin` | The account to create (default: the file's `operator_email`) |
| `--list-resources` | `status` | Print the tag-scoped inventory |
| `--json` | `status` | Emit findings, steps and inventory as JSON |

Shared flags live on the **subcommands**: `apply --env staging`, not
`--env staging apply`.

### `--identity` finds itself

When `apply` generates the key pair, AWS hands back the private key exactly
once and the provisioner stores it in `bootstrap-secrets.json`. `configure` and
`admin` already read that object while observing the account, so with no
`--identity` they write it to `~/.ssh/<project>-<env>.pem` at `0600` and use
it. Nothing has to be extracted by hand, and re-running rewrites nothing when
the file already matches.

Pass `--identity` when you want a specific key — it always wins, and nothing is
written anywhere. If the environment's key pair was **imported** (you supplied
`public_key`, so AWS never generated a private half), there is nothing to
materialize: the command says so and falls back to your SSH agent, exactly as
before.

### Credentials: `--profile` is the one to use

`--profile NAME` becomes `boto3.Session(profile_name=NAME)`. A profile in
`~/.aws/config` carrying `role_arn` + `mfa_serial` gets botocore's own MFA
prompt, its credential cache, and — the part that matters — **automatic
refresh**. A first `apply` can sit for ten minutes waiting on Aurora, and a
one-hour credential that renews itself is the difference between a resumable run
and a half-built VPC.

`--role-arn ARN` is one plain `sts:AssumeRole`: no MFA, no refresh. It is a
convenience for the common "assume the bootstrap role in the target account"
case, and the credential it mints **expires and is not renewed**. Use
`--profile` for anything long-running.

Neither flag uses the ambient chain. A flag always beats the value in the
environment file — the file records what the environment is usually built with,
the flag is this operator, right now.

Exactly one `sts:GetCallerIdentity` is made by the CLI itself, and the account id
it returns is what the preview header prints.

## External mode

An environment whose AWS estate is declared and applied by an external IaC
pipeline sets `"infrastructure_mode": "external"` in its file. `apply` then
refuses with **exit 3**, naming the mode, the field and the file path — creating
resources there is not merely unwanted, it is a change the next pipeline apply
will revert or replace.

`--override-external` runs once anyway. Three properties are deliberate:

- It **must be typed at a terminal**. Combining it with `--yes` is refused
  outright, because the file is a committed team declaration and one operator
  silently overriding it inside a pipeline is the actual risk.
- It prints a loud acknowledgement naming the file and the value.
- It **never modifies the file**. The override is a property of one invocation,
  never of the environment.

Parsing is fail-closed and matches `mojo/helpers/infrastructure.py` exactly:
absent, empty and `"managed"` are managed; `"external"` is external; **anything
else — a typo, a number, a bool — is external**. A switch whose whole job is to
refuse must not be turned off by a spelling mistake.

`mojo/deploy/` may not import `mojo.helpers.infrastructure` (it is under
`mojo.helpers`, which needs configured Django settings and does not have them
here), so the rule is duplicated in `inputs.py`. A test in
`tests/test_deploy/provision_cli.py` imports both in one process and asserts
they agree on the whole value table — a duplicated fail-closed rule is only safe
while something proves the copies have not drifted.

`inputs.infrastructure_mode(answers)` is the public accessor. The node
configuration step writes what it returns into `django.conf`'s
`INFRASTRUCTURE_MODE` **verbatim** — never a hardcoded `"managed"`. An
`--override-external` run still renders `external` if the file declares it.

## `status`

Observes and judges nothing it was not asked to. Findings are grouped by step in
the same format `mojo.deploy.check_setup` uses, so an operator moving between the
audit and the provisioner reads one layout.

`status --list-resources` prints the flat, **tag-scoped** inventory — kind,
name/id, and the ARN where AWS gives one. It is the input to a teardown
checklist, which matters because **nothing in this package deletes anything**:
the `Clients` proxy refuses `delete_*`, `terminate_*`, `deregister_*`,
`revoke_*` and `remove_*` at runtime. Tearing an environment down is a
deliberate human act performed elsewhere, and this listing is what tells you
what is there to tear down.

`status` exits non-zero on any `BLIND` finding. A report that shows a clean
section it was never allowed to read is worse than one that refuses to answer.

## Exit codes

| Code | Meaning |
|---|---|
| `0` | Nothing failed. **Includes the normal "half of it is still building".** |
| `1` | Something `FAILED`, was `BLOCKED` by a failure, or the credential was `BLIND` to it |
| `2` | The invocation or the environment file is wrong. Nothing was attempted. |
| `3` | External mode, and the run is refused |
| `130` | Ctrl-C |

## `configure` — from running instances to a portal you can log into

`apply` gets you instances. It does not get you a portal: the gap between
"EC2 says running" and "the site answers over HTTPS" is where cloud-init,
config, migrations, the settings profile and the certificate all live.
`configure` closes that gap.

```bash
python3 -m mojo.deploy.provision configure --env prod --dry-run
python3 -m mojo.deploy.provision configure --env prod
```

It does four things, in this order:

1. **Publishes `django.conf`** to `s3://<config bucket>/config/<project>/<env>/`
   with its sha256 in object metadata — which is exactly what `config_sync`
   reads back to verify what it downloaded.
2. **Converges every node over SSH**: `cloud-init status --wait` →
   `config_sync` → `migrate_locked` (node 0 only) → `systemctl enable --now
   mojo-asgi` → poll `http://127.0.0.1/api/version` → **read `var/profile`
   back**.
3. **Finishes HTTPS**, on a single-node environment only (see below).
4. **Adds the node's deploy key** to the GitHub repo, best effort — on failure
   it prints the public key and the settings URL rather than failing the run.

**When cloud-init fails with the OS Python error** (AL2023's cloud-init run
under a newer system `python3`: `PackageNotFoundError … cloud-init`), the
converge step recovers once, inside the same 30-minute deadline:

1. It polls every 15 s until this boot is ready. Each file is checked and
   read on its own, `/run/mojo-stage1/pinned` first: both must be owned by
   root, `pinned` must be exactly two lines (a version, then 32 lowercase hex
   digits), `run` exactly one such nonce line, counted after the SSH runner
   trims whitespace around each file's output (so a blank line inside a file
   is never ready), the two nonces equal, and
   root's system Python, run exactly as the repair runs (`sudo
   /usr/bin/python3 -E -P -s`), must import `mojo.deploy.os_python` from
   exactly that installed django-mojo. The version running `configure` plays
   no part (`apply` and `configure` can be different releases). stage 1's
   step 0 comes before every other statement, even its log setup and version
   check: it writes a fresh nonce to `run` (temp file and rename), then
   removes the old marker, and it puts that nonce in the marker it publishes
   later. So only a pin published by its latest run counts: an early exit, a
   marker that a failed removal left behind, or a run whose nonce write
   failed is never ready. Two gaps are accepted. One is a double fault, where
   the same run fails both to write its nonce and to remove the old marker;
   the previous run's matching pair then still counts. The other is a poll
   whose two reads both finish before a second same-boot run's nonce rename
   lands; it sees exactly what a poll just before that run started would.
2. It runs `sudo /usr/bin/python3 -E -P -s -m mojo.deploy.os_python repair
   --no-reload --json` once.
3. It waits once more with `/usr/local/bin/cloud-init status --wait`.

Every probe, the repair and the second wait are bounded by the time left: no
command starts after the deadline, so a node that becomes ready too late
stays BLIND without a repair. Only a line ending in cloud-init's own text,
`No package metadata was found for cloud-init`, counts as the OS Python
error; a missing package of any other name (`cloud-init2`,
`cloud-init-fixture`) gets no repair.

If the node is never ready, the repair is refused or fails, or the second wait
fails, the node stays BLIND (`cloud_init.failed`, with the outcome and the
last lines of output) and no `config_sync` runs. Any other cloud-init error,
a timeout (exit 124) or an SSH failure (exit 255) gets no repair at all.

`--dry-run` stops before the first byte is published and before the first SSH
connection is opened. `--skip-certificate` converges the nodes and leaves the
node on its self-signed placeholder, for the run where DNS has not moved yet.

### Why `var/profile` is read back, and why a mismatch FAILS

`settings/helper.py` chooses the `local` profile unless `VAR_ROOT/profile`
exists. A node missing that file boots `settings.local`, connects to nothing
that was just provisioned — and **looks completely healthy**: nginx serves,
uvicorn runs, `/api/version` returns 200. It is the failure that costs an
afternoon, so `configure` reads the file back over SSH and fails loudly with
the remedy rather than reporting a converge that did not happen.

Stage 1 writes it twice (maestro #9315):

- **before `ec2_deploy.sh`**, because that script starts the config-sync timer
  and installs the jobs cron, and either can bring the app or the job engine up
  while it is still running;
- **again after it**, then chowns it `ec2-user:www` and sets mode 640. The
  `var/` ownership sweep in `ec2_deploy.sh` keeps the contents but changes the
  owner and mode, and the second write restores both. It also lands before
  `config_sync`'s role-aware `CONFIG_SYNC_RESTART` restart, which would
  otherwise bring a request node up on the wrong profile.

## Stage 0 and stage 1

A node provisions itself in two stages, and the split exists for one reason:
**user data cannot be edited on a running instance**, and `ec2_bootstrap.sh`
is about 20KB against EC2's 16KB user-data ceiling.

**Stage 0** is the instance's user data — around 1.4KB, with a 4KB budget
enforced in code. It sets the hostname, makes swap, writes
`/opt/api/var/bootstrap.conf` at 0600 (region, config bucket, config prefix,
`CONFIG_SYNC_OWNER=ec2-user:www`, `CONFIG_SYNC_RESTART=true`), then downloads
`stage1.sh` from the config bucket and execs it. Logged to
`/var/log/mojo-stage0.log`.

An explicit fleet request role additionally installs the sealed authority and
durable systemd drop-in under root-owned `/etc`; omitted fleet declarations and
managed stage-0 bytes remain exactly pre-feature compatible.

**No credential appears in user data.** It is readable from IMDS by anything
on the box and echoed back by `describe-instance-attribute` to anyone with EC2
read access. The node reads S3 with its instance role.

That role also carries one separate AMI-observation statement:
`ssm:GetParameter` on the architecture-specific public AL2023 parameter ARN.
The Admin node runs provisioning convergence with its instance role, so it
needs that read to resolve the current base image; no other SSM action or
parameter is granted.

**Stage 1** is `mojo/deploy/provision/scripts/stage1.sh`, packaged in the wheel,
published to the config bucket with the version pin substituted, and logged to
`/var/log/mojo-stage1.log`. Its order is the whole point:

| # | Step | Why it is there and not elsewhere |
|---|---|---|
| 0 | write a fresh random nonce to `/run/mojo-stage1/run`, then remove `/run/mojo-stage1/pinned` | both **warn-only** (to stderr, repeated into the log once it is open), and **first**, before every other statement, the log redirect and the version check included: a marker counts only if it carries this run's nonce, so no early exit or failed removal can leave an older pin that `configure` would trust |
| 1 | untar the app tarball into `/opt/api` | `ec2_bootstrap.sh` and `ec2_deploy.sh` are files **inside** it |
| 2 | `aws/ec2_bootstrap.sh` | the OS: users, packages, nginx, certbot, and an **unpinned** `pip install django-mojo` |
| 3 | `pip install --upgrade "django-mojo==<version>"`, converged with bounded retries (`--no-cache-dir` after the first attempt) | **after** step 2, precisely so it overwrites that unpinned install; a freshly published version can lag pip's Simple-index caches, and a fresh node has nothing to fall back on, so exhaustion stays fatal here |
| 3b | publish the pin and this run's nonce to `/run/mojo-stage1/pinned`, then `/usr/bin/python3 -E -P -s -m mojo.deploy.os_python repair --no-reload --json` | both **warn-only**. The marker (root-owned, on tmpfs, so this boot only) tells `configure` this boot has apply's pinned framework; any earlier marker is removed in step 0, and a new one is written only after a successful pin, and never if step 0's removal or nonce write failed. The repair shadows AL2023's cloud-init, dnf and aws onto Python 3.9 ([OS Python repair](README.md#os-python-repair-mojodeployos_python)), never reloading systemd mid-boot. After step 3, because bootstrap can switch `python3` and installs an unpinned framework first |
| 4 | `python3 -m mojo.deploy render --dest /opt/api/var/deploy …` | materializes the JUST-PINNED package's cron/systemd templates before the project tries to converge them; a fresh node has no earlier post-deploy render to inherit |
| 5 | `echo prod > var/profile`, then `aws/ec2_deploy.sh` | the project: nginx vhosts, systemd units, `var/` ownership. The profile goes first because this script starts the config-sync timer and the jobs cron |
| 6 | `echo prod > var/profile` again, chown `ec2-user:www`, chmod 640 | after step 5's ownership sweep, which changes the owner and mode; before step 8's restart |
| 7 | CloudWatch agent | installed if absent (dnf is run as `/usr/bin/python3.9 /usr/bin/dnf` when 3.9 exists), configured, enabled — before the restart, so the app's first minutes are logged |
| 8 | `python3 -m mojo.deploy.config_sync` | last: it installs `django.conf` and restarts `mojo-asgi` |

The whole script is `set -euo pipefail` and idempotent — a resumed bootstrap
is a plain re-execution of it. `tests/test_deploy_scripts/harness/test_stage1_sh.sh`
asserts every one of those orderings against the real packaged script — opt-in
(`--extra slow` / `--all`; maestro #2789), not part of the default run.

### The application tarball, and the version pin

`apply` publishes three objects under `s3://<config bucket>/bootstrap/` before
it launches anything:

| Object | What |
|---|---|
| `stage1.sh` | the packaged script with `@DJANGO_MOJO_VERSION@` substituted |
| `app.tar.gz` | `git archive HEAD` of the project |
| `cloudwatch-agent.json` | the agent template with this environment's log-group names substituted |

A tarball rather than a clone, because a fresh node has no deploy key yet. A
**dirty worktree warns and does not block**: `git archive HEAD` ships the
commit either way, so uncommitted work simply is not in what the node runs —
worth saying, not worth refusing over.

Before any instance is launched, `apply` checks that the exact pinned version
exists on PyPI. A pin that does not exist otherwise fails at `pip install` on
a node that is already running and already billing, and the operator finds out
by reading `/var/log/mojo-stage1.log` over SSH. (A *yanked* release still
installs from an exact pin under PEP 592, so "published once" is the whole
question.) If PyPI cannot be reached at all, the run continues with a warning
— a network flake should not stand between an operator and their environment.
Stage 1 also refreshes the `django-mojo` Simple API entry when pip supports it,
so pip 26.2 cannot reuse PyPI's cached catalog response after this preflight.

### Where the logs go

Stage 1 points the CloudWatch agent at three groups, all created by `apply`
with 90-day retention, and all named from `spec.names()` so the agent config,
the groups and the node role's scoped `logs:*` grant cannot drift apart:

| Group | Files |
|---|---|
| `/mojo/<project>-<env>/nginx` | `/var/log/nginx/access.log`, `/var/log/nginx/error.log` |
| `/mojo/<project>-<env>/app` | `/opt/api/var/logs/*.log` — the app's `logit` output (`VAR_ROOT/logs`) |
| `/mojo/<project>-<env>/cloud-init` | `/var/log/cloud-init-output.log` |

The cloud-init group is the one that matters when a bootstrap goes wrong: it
is where a failed stage 1 is visible **without SSH**.

A failed `dnf install` warns and continues. Logging is not worth failing a
bootstrap over, and the next `configure` picks it up.

## The certificate sequence

Let's Encrypt allows **five failed authorizations per hostname per hour**. A
provisioning tool that reaches for certbot on every run burns that in one
afternoon and then cannot issue anything for the rest of the hour no matter
what the operator fixes. So the sequence is ordered to put every free check
first, and only its last two steps talk to ACME at all:

| # | Step | Costs against the rate limit? |
|---|---|---|
| 1 | Rewrite `server_name` in the `:443` vhost to the apex, `nginx -t`, reload | no |
| 2 | **Skip check**: certificate exists, not expiring within 7 days, **and** its SAN covers the apex | no |
| 3 | Apex resolves, and resolves to this node | no |
| 4 | Probe file round-trips through `http://<apex>/.well-known/acme-challenge/…` | no |
| 5 | `certbot certonly --nginx --dry-run` against **staging** | no — staging failures are free |
| 6 | The real `certbot --nginx … --redirect` | **yes** |
| 7 | `nginx -t`, reload, and verify `https://<apex>/api/version` answers 200 | no |
| 8 | On any ACME failure: copy naming the limit and what is safe to retry | — |

**If step 2 passes, certbot is skipped entirely** and the sequence stops at
step 7. That skip — not the staging dry run — is what makes a re-run safe.

### Two things that look like over-engineering and are not

The repository still owns the vhost on every run. Released framework
convergence preserves only a rigorously validated existing Certbot certificate
pair; it does not retain certbot-added includes, redirects, comments, routes,
or other installed-node edits.

**Step 1 is unconditional.** Guarding it behind "only rewrite if it still says
`yourdomain.com`" looks like caution — it is not. Repository convergence owns
every non-certificate directive, so an installed-node edit to `server_name`
is not durable. The only retained installed values are a proven certificate
pair whose normalized names already match the repository. Step 1 therefore
remains the idempotent authority for the configured apex.

**The skip branch still rewrites the certificate paths.** It is the final
certificate convergence step and remains necessary for nodes created by an
older framework, manually repaired nodes, and interrupted runs. With current
frameworks an ordinary repository deploy keeps a proven matching lineage, so
the project can safely ship a snakeoil first-boot placeholder without later
replacing the issued certificate.

But it is best-effort, not a guarantee. A vhost the validator cannot match —
most obviously a **renamed** `server_name`, but also an unreadable comment or
a second TLS server — warns, downgrades to the repository's placeholder, and
files an `nginx_vhost_tls` deploy warning. It never aborts the release: an
outage is a worse outcome than a node briefly serving snakeoil, and this is
also the `cp -f` behavior described above, which the whole section exists to
work around. That downgrade is exactly why `rewrite_cert_paths` still runs on
the skip path — it is what puts the issued lineage back. The one thing a
downgrade will not do is install certificate paths that do not exist on the
node; that refuses the deploy before `/etc` is touched, because nginx would
reject the graph anyway.

And the skip check is expiry **and** a SAN match, not expiry alone: an
operator who changed `apex_domain` between runs holds a completely unexpired
certificate for the old name.

### Multi-node: certificates are not issued here

Any environment with more than one node, or with an NLB, prints the
dnsman/edge hand-off instead of attempting anything. `certbot --nginx`
rewrites `app.conf` with an `include /etc/letsencrypt/options-ssl-nginx.conf`
line, and that file exists only on the node certbot ran on — so the moment the
mutated config reaches a second node, `nginx -t` fails there and that node
serves nothing.

A fleet's certificates belong to dnsman (DNS-01, keys in KMS) and
`mojo.apps.edge`, which renders a vhost per domain into a generation under
`/opt/api/var/edge` and installs it fleet-wide through the one-line
`conf.d/mojo.conf` include.

> **Growing micro → small.** When a single node that already holds a
> certbot-issued certificate becomes a fleet, **do not copy the
> certbot-mutated `app.conf` to the new nodes** — it will fail `nginx -t`
> there. Move the certificate to the edge plane: issue it in dnsman, enable
> `EDGE_CONVERGE_ENABLED`, and let the edge plane install it on every node.
> The old node keeps working throughout; its `app.conf` is replaced by the
> next `ec2_deploy.sh` anyway.

## `admin` — the first superuser

```bash
python3 -m mojo.deploy.provision admin --env prod
```

Runs `create_user --email <operator email> --superuser --login-link` on node 0
and prints the link it produced. The account is created with a random 18-
character password that is **generated, set, and discarded unread** — nobody
ever sees it, which is why the printed link is a password *reset* link: the
operator chooses their own password rather than being handed one that lived in
a terminal scrollback. The link is single use and expires in one hour.

The link works on its **first** click even for a visitor with no session — see
[../account/auth_pages.md](../account/auth_pages.md) for the challenge-page
token hand-off that makes that true.

A re-run against an address that already exists prints re-issue guidance
rather than a traceback: the account is there, and what you actually want is
another link for it.

After logging in, `aws_s3` / `aws_email` / `aws_monitoring` show as unresolved
in System Setup. That is expected: those are portal-side integrations, not
part of what `apply` builds.

## Where the code lives

| Module | What it is |
|---|---|
| `mojo/deploy/provision/inputs.py` | The eight questions, the env file, `infrastructure_mode()` |
| `mojo/deploy/provision/clients.py` | The boto3 session factory — the one file that decides which credential a run uses |
| `mojo/deploy/provision/__main__.py` | `init` / `apply` / `configure` / `admin` / `status`. Prompts, previews, prices, confirms, renders — and creates no AWS resource itself |
| `mojo/deploy/provision/spec.py` | The topology as data: presets, derived names, tags, validation, costs |
| `mojo/deploy/provision/plan.py` | The DAG, and `observe()` / `apply()` |
| `mojo/deploy/provision/nodes.py` | The instances, their addresses, and the stage-0 user data |
| `mojo/deploy/provision/storage.py` | The config bucket, the secrets, and the boot payload (`stage1.sh`, the tarball, the agent config) |
| `mojo/deploy/provision/render.py` | Builds and publishes `django.conf`. **Not** `python3 -m mojo.deploy render`, which materializes cron/systemd templates on a node — same verb, opposite direction |
| `mojo/deploy/provision/remote.py` | The SSH driver: cloud-init → config_sync → migrate → service → probe → profile read-back |
| `mojo/deploy/provision/certificate.py` | The eight-step certificate sequence, and the fleet hand-off text |

Every AWS mutation belongs to `plan.apply()`. That separation is what lets the
portal offer the same provisioning without reimplementing the gate.
