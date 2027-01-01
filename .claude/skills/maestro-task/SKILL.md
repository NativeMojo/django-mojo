---
name: maestro-task
description: >-
  Explore the codebase, clarify scope, and file one or more tasks into the
  maestro workspace via the maestro MCP — the task (markdown workspec,
  stage=inbox) is the work record, not a local file.
user-invocable: true
argument-hint: <feature/bug description — one, or several separable pieces of work>
maestro-skill-version: 39
---

# Maestro Task — File a Task

The work record is a maestro task, live to everyone on the workspace:
**state** (stage, priority, owner, due) in its column values, **the spec** (the
"workspec") in its markdown description, **progress** on its activity trail.

## Task clarity

Every task states **Problem** and **Desired outcome** in its human summary.
Before implementation, record the **Proposed solution** in the separate
`solution` field: what will change and how it addresses the problem. The
Workspace Maestro is accountable; authorized builders may draft or repair it.
Resolve missing details within authority; ask a person only for a genuinely
missing decision. Before any human-facing approval ask, save all three so the
approval UI can show them. Missing summary fields alone do not block routine
stage changes or Done. Never invent an outcome or substitute technical working
notes for the explanation a person needs.

For a Plan, write for the person making the decision. Use everyday words,
one idea per sentence and a blank line between short Markdown paragraphs.
Explain who is affected, what success looks like and how the change helps.
Describe what people will see or do and when. Use complete sentences.
Keep facts that could change a person's decision in the brief, even when
the details are technical. Put material risks, safeguards and exclusions
in **Concerns** above the divider. State any unresolved trade-off or
assumption and how you will check it. Do not invent risks or promises.
Keep implementation steps below the divider in `## Approach`.

For example, begin the description with

> **Problem** People lose their draft when they close the page.
>
> **Desired outcome** People can return later and finish their draft.
>
> **Concerns** Drafts stay on this device. Clearing browser data erases
> them. We will check that signing out removes the draft so the next
> person cannot see it.

In the separate `solution` field, use a short paragraph or a Markdown list
for distinct changes. For example

- Save the draft on this device as the person types.
- Restore the draft when they reopen the page on the same device.
- Delete the draft when they submit it or sign out.

Skip duplicate headings, tables and long lists in the brief.

## Check the request before filing

For a brief or a journey still being defined, use the Project Scoping
section of maestro-scope. Review Scoping Chat and existing Use Cases before
turning accepted outcomes into tasks. Keep a simple request simple.
Read `project_stage` from `list_projects`. On deck means ready. Only
`active` means Active. Ongoing is standing work. A person selects Active.
Task activity, staffing and historical timestamps cannot tell you the stage.

## Recommend where substantial work belongs

Keep a one-off simple. For related tasks, repeated requests or work spanning
Products, inspect open Projects, Goals and tasks first where permitted
(`list_projects(workspace)`, `list_goals`, `search_items`). Recommend the
best fit by name and explain why. A Project groups the effort across repos.
Where a piece is missing, suggest a concrete name and a Goal someone can
verify. Identify a human owner or flag that choice. Give each criterion a
pass condition and a source of proof. For example, under “Launch returns”,
“Shoppers can return an order” could cover both app and API. A test shopper
submits one return and sees one matching refund. Save the receipt and ledger
entry. Never invent dates or evidence.

Ask only what changes the decision. Keep unresolved recommendations with
the task for Intake triage. Respect deliberate non-placement. Report what
you proposed, what actually saved and whether anything started separately.
One Plan can carry at most one Goal. Use separate top-level work for different
Goals. A suggestion grants no permission to create, attach or start anything.
If access is limited, return the recommendation and what you could not check.

## Existing authority and routine decisions

A clear request authorizes its ordinary implementation steps within the caller's
actual permissions. Validate task identity, workspace, scope and current rules,
then proceed without repeat confirmation. Ask only for material ambiguity or
changes outside existing authority, an explicit wait, or a missing decision
required by an enabled workspace rule. Silence is not new authority.

Coordinate ownership and checkout conflicts with the holder, wait, or work on
independent authorized tasks. Never seize an active checkout, pretend to hold a
lease, or bypass an actual refusal. Resume parked/rejected work only with actual
resumption authority; a clear user instruction can provide it. Read the prior
reason and current scope first; an item ID alone does not cancel a hold.

Choose routine sequencing and proportionate verification, documenting why.
Reuse valid evidence bound to the source, commands, counts and covered behavior;
rerun affected checks after a relevant change, failure or uncertainty. Preserve
explicitly required checks and selected independent review. Never present a
claim, stale output or self-review as independent proof. Routine handoffs are
coordination, not extra human approval gates. Explicit waits, release holds,
release authority and native-host boundaries remain binding.

## One Item or Many

**One invocation files any number of items.** A request routinely carries
several separable pieces of work, and a user handing you a list expects a list
back — not one item that quietly staples them together.

- **Split on separable units of work**: two things that could be scoped, built
  and shipped independently are two items. Trivia that would each be a one-line
  diff rolls into one housekeeping item instead of six rows.
- **Choose a sensible split within the request.** State the titles and why. Ask only if the split materially changes the requested outcome or scope.
- **Explore once, write per item.** Step 4 covers the whole ask; each item then
  gets its own self-contained workspec. State a shared constraint in every item
  it binds — never "see the other item".
- **Nest under a parent** with `parent=<id>` when the pieces are one epic's
  children: file the epic first, then the children. Unrelated items stay flat.
- **The step-3 size check applies per piece, not to the pile.** Three one-file
  fixes are three vibes, not three tasks; a small piece riding alongside a
  substantial one is usually part of that item, not a row of its own.
- **Report as a table** — id (markdown link), title, priority, parent — and hand
  off with every id at once.

## Workspace and project resolution (all maestro-* skills)

**A session-stated workspace comes first.** When the conversation's first
message says which Maestro workspace — and, for an attached item, which board —
this session is anchored to — My Maestro sends one:
`This session is anchored to Maestro workspace "My Maestro" (id 35), board "Backlog" (id 116) — use that for board resolution; it overrides .claude/maestro.json in this session.`
— that line IS the board config for this session. It overrides
`.claude/maestro.json`, whose board may belong to another workspace this repo
also files into. Use the stated
board; with a workspace alone, keep the file's board only if `get_board` shows it
in that workspace, else `list_projects(<stated workspace id>)` and ask. The numbers
in that line are the workspace and board ids — never item ids, never part of the
task text — with one exception: a **continued** session sends a shorter form of
the same line, which stops after the workspace and may end `, task #NNN` with a
note that the replayed task read may be stale. THAT number is an item id: re-read
it with `get_work_packet(NNN)` before acting on it. The short form carries the
same authority as the long one.
In every report and trail note, say which you used and why:
`project "Backlog" (My Maestro workspace) — from the session's anchor`.

**Shared workspaces use Projects.** Call `list_projects(workspace)` once.
Each Project has a board with its tasks, stages and fields. The reply names
`intake.board` for unplaced tasks and marks Bugs with `standing: "bugs"`.
Keep work with its own Project, including its meetings and updates. File
defects in the relevant Active Project or Bugs. For standalone coordination
that needs tracking (set up a Project, schedule a staff meeting, distribute
updated docs), use the ID marked `standing: "operations"` in
`create_board_item(project=…)`. Use standing markers even after renames.
Leave uncertain work in Intake. Respect explicit placement. A quick action
needs no tracking task unless requested.
Board inputs remain supported through at least 2027-03-31. If a shared
workspace lacks Intake, report the missing setup before filing there. Personal
workspaces keep their own workflow.

1. Absent a session-stated workspace, read Maestro's repository config at
   `.claude/maestro.json` in the repo root:
   `{"workspace": "<name or id>", "board": <board id>, "project": <product id>}`.
   The config `board` is one project's board (the
   `list_projects` row whose `board` matches) or the Intake (`intake.board`), so a task
   filed there with no project lands in that project, or waits in the Intake.
   `project` is **optional**, for when several repos share one board: it names
   the **Product** (this repo), the value of the board's Product column (type
   `project`) stamped on every item these skills file from this repo. Store the
   numeric id — the column value verbatim, nothing to resolve or drift. Omit
   the key when the board serves a single repo. The key's name is historical:
   "project" in these skills means a workspace's project (above), never
   the repo.
2. If the file is missing or the board doesn't resolve: call `whoami()` to
   confirm auth, then `list_workspaces()` and `list_projects(workspace)`, ask
   the user which project (or the Intake) is this repo's work queue, and offer
   to write Maestro config with that project's `board` so future sessions skip
   this step.
   - `list_workspaces()` returning `[]` is **normal for a new account, not an
     error**: the personal workspace `whoami()` reports holds the key and
     credits but cannot hold a project. Say so, then offer `create_workspace(name)`
     — it makes them admin and starts with Intake, Bugs and Operations. Ask first;
     never create one unprompted. (Names are claimed globally, so a taken name
     fails — suggest a distinctive one.)
3. If maestro is unreachable or unauthenticated: **stop with an explicit
   notice** and offer the repo's local intake skill (e.g. `/request`) if one
   exists. Never fall back silently.
4. Read the columns of the board you file into — the project's (`board` on its
   `list_projects` row), the Intake's, or the config board — with
   `get_board(board, items=False)` once per board, and keep the column schema:
   the columns, the roster, the board's name and `item_url_template`, without
   the item list, most of the reply on a busy board. (An older server ignores
   the argument and returns the whole board: no error, just no saving.) Never
   assume one schema for the whole workspace: each project has its own. A
   task's project is the board's Project column (type `milestone`; resolve
   it by type, never assume its slug). Match `stage` / priority options **by value** from the
   schema — never assume the default template; warn the user if an expected
   stage option is missing.
5. **Stamp the Product on every item you create.** When the config carries a
   `project` key and the board's schema has a Product column (resolve it by
   type `project`, never by its label), put the key's value in the `values` of
   every `create_board_item` call — top-level items, sub-items, incidental
   findings and vibe history rows alike. Never ask which Product a repo belongs
   to; that is what the config is for. If the config names a Product but the
   board has no Product column, file the item anyway and say the label was
   dropped — do not silently discard it.
6. **Keep the project's (or board's) `name` and `workspace.name`, and use them
   in everything you say to the user.** Ids are internal keys — "board 8" tells
   a reader nothing. Whenever you report filing, moving, commenting on or merely
   mentioning something, lead with the human name:
   - project → `project "Backlog" (Maestro workspace)` and the item URL, never
     a bare board id; the Intake → `the Intake (Maestro workspace)`
   - item → `#586 "An agent cannot see what it deployed"`, not `#586`
   - parent → say it is one: `filed under #516 "Sites + domains (epic)"`
   - several items → a table of id, title and the values you set
   - always include the item URL — `create_board_item` returns one, and
     `get_board` returns `item_url_template` for items you did not create
   If you have only an id, look the title up (`get_board_item`) before writing
   the sentence.
7. **Say which client and model you are.** Pass `client=` (the client you are
   running in — "Claude Code", "Cursor", "ChatGPT", "Codex desktop", …) and
   `model=` (your model id) on every `create_board_item`, `update_board_item`
   and `comment_on_item` call. The server cannot observe either, so a write that
   stays quiet is recorded under the workspace's default label — the trail reads
   "via Claude" no matter who actually wrote it.

## Workflow

1. Call `get_workspace_context(workspace)` — apply any `rule` docs to your work.
   Reference docs by slug in the workspec ("Apply rules: ...") instead of
   pasting their content. When the work plainly needs a workspace skill (a
   `skill` doc — a page change and the web developer skill), you may seed an
   ``Apply skills: `<slug>` `` line beside it; scoping confirms or drops the pin.
   Then read what the workspace already knows about
   this area: `search_knowledge(<2-3 content words>, project=<workspace or
   Product id>)` for prior decisions and facts, and `get_knowledge_map(<the
   workspace>)` when you need the lie of the land. Cite what applies in the
   workspec's Investigation ("Prior knowledge: `<slug>` — …") so scoping starts
   from it instead of rediscovering it; an entry that says the ask is already
   settled or already shipped changes the filing, not the wording.
2. Parse the task description from the arguments (or ask what they want). If it
   carries several separable pieces of work, name the split now — see "One Item
   or Many"; everything below then runs once per piece.
3. **Honor the requested outcome.** An explicit request to file or track work
   means file it, even when small. If the user asked for a small fix, choose
   `maestro-vibe` when appropriate and record its outcome, without a separate
   workflow-choice question. A request to file is not permission to implement.
   Ask only when the intended outcome is materially ambiguous.

4. Explore the codebase — what exists, what changes, constraints. Ask
   clarifying questions until scope is unambiguous: contract/shape of the
   change, permissions, edge cases, what's explicitly out of scope.
5. **Dedupe before filing.** `search_items(<2-3 distilled content words>,
   include_finished=true)` — per separable piece. A live match: point at it
   instead of filing a twin. A `finished`-flagged match is a regression —
   file fresh and name the item it re-opens. A **`rejected`-flagged match
   was DECLINED**: report it as "declined on <date> because <kind>" with
   the `duplicate_of` link when it carries one. Re-propose only with actual
   resumption authority; use authority already supplied by a clear request
   without another yes. Name the prior decision, never silently file it fresh.
6. Compose the workspec markdown (template below). Write the human block
   **first and for a person**: someone who knows the product but has never read
   the code must finish those few sentences knowing what is wrong, why it
   matters, and what done looks like. If it only makes sense to a reader who
   already has the codebase in their head, it is not the human block yet.
7. Create the task with
   `create_board_item(project=<id>, title, values={<resolved slugs and values>}, description=<workspec>)`
   only where the placement rules below allow it. Use the Project the
   person or the parent Plan names, or the config `board` when it
   is a project's board (its `list_projects` row) — never the config's
   `project` key, which is the Product's id, not a project's; otherwise
   `create_board_item(workspace=<id>, title, …)`, and say "it waits in the
   Intake for the Maestro". A title alone is valid for the tool, but a task you
   file from a request still states its problem and outcome (the task-text
   rule).
   When the solution is already known, also pass `solution=<it, in plain
   words>`: the task's own field for people, with no file names, code or
   commands. Leave it out when it is not known yet; scoping writes it.
   **Owner** names who should do the work. Leave it unset unless someone
   explicitly assigned the task. Never add the account holder, requester or
   approver by default. A build checkout records who is working on it.
   Check who should act separately from the Goal owner. With work-for on,
   respect the effective per-task answer, including inherited choices in
   mixed work. Leave Person and Just filed under human control. Pass
   `"filed"` to record only, `"team"` for Team (default when nothing is
   inherited). Only a person says `"person:<user id>"`. A sub-item needs
   none: it follows its Plan. With the setting off, explain that no automatic
   protection applies and coordinate around expressed intent before dispatch.
   Check Team focus, real holds and approvals. Eligibility alone starts nothing.
   Resolve the workflow column by its option roles and stamp the option whose
   role is `intake`; never assume either slug `stage` or value `inbox`.
   Resolve Category, Horizon and Impact by explicit purpose (with only the
   documented legacy Horizon fallback). Category is required when the board
   supports it: map the workspec's canonical Kind to the exact option value.
   Impact is written only when the request or investigation supplies concrete
   evidence for high/medium/low; otherwise leave it unset and say so. Never
   invent `medium` as a neutral default. Put every supported stamp, including
   the configured Product value, in this one create call.
   **Resolve the dispatch column from `get_board()`'s schema, never by a
   hardcoded slug**: the category column marked `purpose: "horizon"` wins;
   without one, fall back to the category column slugged `moscow`. Write that
   column's slug with one of ITS option values, matched **by value, never by
   position**. On a purpose-marked column the vocabulary is horizon: default
   `next`; write `now` only when the user says the work should be picked up
   immediately; `later` only when they explicitly defer it. When urgency is
   unclear, ask in the same breath as the project question ("now, next, or
   later?"). Write only values the column defines — a column without `next`
   gets no stamp, never an invented value. On a moscow-resolved legacy
   column the default stays `should` (ask or infer as before). No column
   resolves → omit the key; never invent a column.
   **Project**. A project is a workspace's project, not the repo (that is the
   Product, step 5 of the resolution). Name it at create (`project=`).
   A sub-item inherits its Plan's Project automatically. A
   `list_projects` row with `closed_at` set is **never stamped on new work**;
   say so and file without it. Without a parent, recommend a fit when one
   exists. Ask about placement with priority only if material. Offer only
   open options and accept the Intake or deliberate non-placement.
   Never block filing on it, and never create a project here —
   creation is scoping's call (`maestro-scope`'s rule) or the human's. Check
   placement separately from delivery stage. An open Project with a
   `started` timestamp restricts additions even after team focus changes.
   That timestamp does not select Active. Name a restricted target only on the person's own answer in
   this session. With no answer, file into the Intake and, after filing, call
   `suggest_place(item, project=<id or "none">, goal=<an open goal the person
   named, if any>, reason=…)`; the Team's Maestro places it. When a person
   asks you to put it there, do it (`place_task`): their request is the
   authority and the record names them. A sub-item follows its parent.
   **Goal** (boards with a Goal column, type `goal`): a top-level item takes a
   goal only when the person names one — find it with `list_goals(workspace,
   project=<the project's id>)` and stamp its id in the actual Goal column. Never create a goal at filing,
   and never stamp one on a sub-item: it inherits its Plan's. No Goal column →
   no goal stamp, never an invented one.
   **Approver**: pass `approver=<user id>` only when the requester names who
   decides the plan, or when a rule this item applies names who signs off.
   Never ask for one routinely, never name an agent, and never set one on a
   sub-item (it inherits its Plan's). In every mode, send the task to its Tech Lead
   for scoping without asking permission to plan. Respect explicit waits
   and access restrictions. Safe requires human approval before implementation
   (`maestro-scope` step 8).
8. **Record what exploring taught.** A premise that is false, a measured limit,
   a convention the code assumes — anything a stranger filing the next item
   here would want to know: `upsert_workspace_doc(workspace, kind, slug, title, content)` with kind `decision` / `convention` / `fact`, one entry per fact, a stable slug, and a body a stranger can act on. Read the reply's `similar` before the next write — a near match means update that slug, not add a twin. Not recorded: the workspec
   itself, transcripts, file dumps, anything already in the repo's own docs.
9. Name the new item as a **markdown link**, never a bare id — see "Naming an
   Item" below — and hand off: "run `/maestro-scope <item-id>` to scope it."
   Several items: the table from "One Item or Many", then one hand-off line
   carrying every id — `/maestro-scope 431 432 438`, or `/maestro-auto 431 432
   438` to scope and build them unsupervised.

## Naming an Item

Every time you name an item to the user — here, in a recap, anywhere — write it
as a markdown link:

```
[#<id> <title> (<stage>)](<url>)
```

Take `url` straight from the tool result (`create_board_item`, `get_board_item`
and friends return it; `get_board` returns one `item_url_template` with `{id}`
to substitute). Never hand-assemble a host.

Not cosmetic: a bare id is not something a user juggling parallel sessions can
place, and in a repo with a GitHub remote a bare `#123` gets auto-linkified by
the client to `github.com/<org>/<repo>/issues/123` — a real link to the wrong
system.

## Workspec Template

**A workspec has two tiers, and the `---` is the line between them.** Above: a
plain-language block written for a person, the only part of the description a
human is expected to read. Below: everything the sessions that scope and build
the work need, dense on purpose.

```markdown
**Problem.** <the problem or the want, and why it matters.>

**Desired outcome.** <what done looks like.>

---

## Spec

Agent-facing from here down. **Kind**: bug | feature | ui-change | chore | docs | security ·
**Requested by**: <who asked for this> · **Source**: <what found it, date,
commit — incidental findings only>

### Acceptance Criteria

- [ ] <Specific, testable criteria>

### Investigation

- **What exists**: <current state of related code — file paths, not dumps>
- **What changes**: <high-level summary>
- **Constraints**: <framework limits, permissions, costs>
- **Related files**: <paths>
- **Out of scope**: <explicitly excluded>
```

The human block is plain sentences, no heading, for a reader who knows the
product but has not read the code: product nouns are fine; file paths, code
symbols, commands and item ids are not. **Problem.** and **Desired outcome.**
are always there. Scoping may add a third, optional **Concerns.** paragraph —
two to four plain sentences on what could go wrong and what the work does not
cover — only when there is something real to say; never invent one, and leave
it out when filing.

The meta line replaces the old title/date/requester header. Two optional pairs
may follow on it when they apply:

- `**Parent**: #<id> "<title>"` — for a child of an epic; say what the child
  owns and what the parent's plan already fixes.
- `**Filed**: <YYYY-MM-DD>` — **only** when the description's real origin date
  differs from the item's own `created` (a fallback file folded into Maestro
  after an outage). Otherwise leave it out — the item already records when it
  was created.

Anything else — a dependency, a related item, a decision still open — is prose
in the spec where it arises, not invented meta syntax.

`/maestro-scope` appends its `## Approach` below this, at the same level as
`## Spec` (the task-level design section — "Plan" now means the parent
roster unit, #2905; legacy items keep `## Plan` and the build skill reads
both), and keeps the human block true as understanding changes.

## Rules

- Do NOT implement anything. Exploration and documentation only.
- **A bug goes to the active project it belongs to**, otherwise to the
  workspace's Bugs project (the project row with `standing: "bugs"`); never a
  goal to hold bugs. Its severity is your own call from impact:
  Critical with `mark_board_item_critical(item, on, reason)`, high with
  `impact: high` on the bug and a comment carrying the evidence links. Give it
  a goal only when it blocks that goal's criterion or came out of its work.
- No Status line in the workspec — stage lives on the task.
- **The human block earns its place by being readable.** No file paths, code
  symbols, item ids or acronyms above the divider; if a technical fact is
  load-bearing, state its consequence in plain words up there and the fact
  itself below.
- **Say each thing once.** Put a fact where it belongs and reference it from
  nowhere else — repetition is what made old workspecs long without making them
  clearer.
- Keep repo dumps out of the workspec — reference file paths; the scoping and
  build sessions run inside the repo and can read them.
- A task is Maestro-backed XOR file-backed — never create both.
