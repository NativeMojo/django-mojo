---
name: maestro-vibe
description: >-
  Vibe-code one or more small changes in one session — explore, implement,
  test, commit — with full build discipline but no task ceremony. The
  lightweight alternative to the task→scope→build workflow for work too small
  to track; leaves a born-done history task at close-out.
---

<!-- Generated from .claude/skills/maestro-vibe/SKILL.md (maestro-skill-version: 26). Do not edit directly. -->

# Maestro Vibe — One Session, No Task Ceremony

Same build discipline as `$maestro-build` — conventions, tests, commits,
honest reporting — with no task ceremony: no workspec, no `## Approach`
push, no
stage flips, and no generated planning snapshot. Maestro hears about it once, at
close-out (step 9).

For work that is small, single-session and low-risk: a one-file fix, a small
bug, a typo, a config tweak, a tiny endpoint addition — where a workspec would
cost more than the change.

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

## One Change or Several

**Takes one small change or a handful.** Someone with three tweaks should not
have to invoke this three times.

- Do them **one at a time**, each through steps 2-8 — read, tier, implement,
  run, commit — before starting the next. A commit per change keeps the history
  honest and keeps a red test attributable.
- **The size gate below applies to the set, not only to each change.** Five
  "small" changes across four apps is a build wearing a vibe's clothes: sum the
  diff, not the sentence count, and offer `$maestro-task` when it adds up.
- **Verify per change, at its own tier.** Where two changes cover the same
  module, one run of that module after both is enough. Anything needing `full`
  was never vibe-sized.
- **One history item per separable change** at close-out (step 9); changes that
  are genuinely one sweep get one item naming them all.
- **Report once**, one short block per change.

Keep isolated fixes simple. If a request is about defining a Project,
use the Scoping Chat and Use Case guidance in maestro-scope before filing or
building. A task update never selects Active for a Project. If they reveal a shared outcome, check open work
and recommend a fitting or new Project and human-owned Goal with an observable
check and evidence source. A suggestion alone authorizes no placement or start.

## Size Gate — escalate if it isn't actually small

Sanity-check the scope before the first edit. If the change is bigger than it
sounded — multiple apps touched, a schema/contract change, permission design,
anything you'd want a reviewed plan for — **stop and say so**: "This is bigger
than a vibe — want me to file it with `$maestro-task` instead?" Never grind a
large change through with no plan just because the session started as a vibe.
Same mid-build: if the diff sprawls past what was described, pause and offer to
escalate.

## Workflow

1. Parse the ask from the arguments (or ask what they want) — one change, or
   several, in which case name the list back and take them in order. One or two
   clarifying questions max — if scope needs a real Q&A session, escalate to
   `$maestro-task`.
2. Read `AGENTS.md` when present, plus `AGENTS.md`, applicable project rules,
   and every file you'll touch — no blind edits. Fast, not sloppy.
3. **Pick the verification tier** — the same three `$maestro-scope` assigns,
   decided inline since there is no plan to carry one:
   - **`none`** — a test run would prove nothing (docs, comments, prose), or
     the change is verified more convincingly some other way. Say what.
   - **`targeted`** — the default: name the modules that cover the change and
     run only those, after. **No baseline.**
   - **`full`** — unbounded blast radius (migration, shared helper or
     contract, dependency bump). Run the default suite once, after — never
     before; needing `full` is proof this was never vibe-sized, so offer
     `$maestro-task` instead.

   No tier takes an up-front baseline. If a test goes red, judge it the way
   `maestro-build`'s "Judging a Red Run" does: the Product's recorded
   integration-branch run (`test_status`), the workspace's `known-flaky-tests`
   fact, then that one test re-run alone (`git stash -u` on a tree holding only
   your work). A failure that predates you is reported, not silently fixed.
4. For a bug: write a regression test that reproduces it and confirm it FAILS
   before the fix. Every tier, including `none`.
5. Implement, matching existing patterns. Tests with the change, not after.
6. Run what the tier calls for — no more. Fix failures in your code, not the
   tests. Escalate a tier if the diff outgrew it; never quietly relax one.
7. Update docs/changelog per the repo's conventions if behavior changed.
8. Commit per the repo's git conventions (no push unless its rules say so).
   If the ask arrived as a task comment, the closing comment answers it with
   `comment_on_item(..., addresses=[<that note id>])` — the ack that clears
   the item's unaddressed flag (maestro-build's comment round-trip rule).
9. **File the history item** — one task, born done: in the project the
   change belongs to (`create_board_item(project=<id>)`), else on
   the session-stated board when the first message names one, else on
   `.claude/maestro.json`'s board, else in the Intake
   (`create_board_item(workspace=<id>)`). Filed Done, it never
   reaches the Maestro's Intake review, which reads only open Intake tasks:
   - Title `Vibe: <what shipped>`, stage = the board's done value, plus the
     Product (the config's `project` key) when it carries one. Omit Owner.
     The activity trail records who filed the completed work.
   - `contract={"tier": <step 3's tier>, "run": [<what you actually ran>],
     "evidence": [<`tests` / `visual` / `manual` / `command`>]}` — the tier as
     data, and here declared equals actual by construction, which is what makes
     vibe work queryable beside scoped work. At `none`, `run` still names any
     rider that ran (a bug's regression test) and `evidence` names what stood
     in for a suite.
   - Description = the whole record, kept brief, in a workspec's two tiers: a
     sentence or two of plain language on what shipped and why anyone would
     care, then `---` and `## Spec` with the commit shas (one line each), how
     it was verified, and anything deliberately left open. Five lines is a
     normal vibe spec — do not pad it.
   - Skip it when the vibe closed an existing tracked item (that close-out IS
     the history) or the session escalated to `$maestro-task`.
   - Maestro unreachable: say so in the report and move on — this never blocks
     a close-out.
   - **Record the result on it** with `record_work_result` (through
     `invoke_tool`; `expected_head` from `get_board_item(item).results`, a
     fresh UUID `request_key` per write): a `delivery` of the commit (repo and
     full 40-hex sha), your `verification` of it (what ran, its totals, and
     `test_run` when the runner reported one on that commit), then an
     `outcome` of `shipped`. On an existing tracked item, record these on
     that item instead.
10. **Record what the change taught — at most one lesson, and zero is the
   normal outcome.** Record only what a future session would have acted on:
   what the plan got wrong, what broke unexpectedly, what was tried and
   abandoned, what not to retry. A change that went as expected records
   nothing. Search first — `search_knowledge(<the lesson in one sentence>,
   project=<workspace>)`, and again with `include_deprecated=true`. An
   equivalent exists: write nothing and name it in the report, or, when the
   lesson sharpens it and you have read the whole entry, `update_knowledge(id,
   content=...)`. None exists: `add_knowledge(workspace, title, content,
   kind="skill_learned")`, its body naming the history item from step 9 and
   the commit(s). Read the reply's `similar`; a twin the search missed means
   `deprecate_knowledge(<new id>, replacement=<old id>)`. Fail-open: a search
   or write that errors or is refused never blocks the close-out — put the lesson in the
   report and say what failed. Not recorded: transcripts, file dumps, tool
   logs, anything already in the repo's own docs.
11. Report back briefly: what changed (commits, one line each), how it was
    verified — the tier, what ran, and at `none` the plain statement that no
    tests ran and what stood in for them — anything left open, and one
    `Lesson:` line (the entry step 10 wrote, the one it matched, or `none`).
    Keep the report as small as the change.

**Before you end.** Stop the processes this session started that outlive a command, such as a dev server, a browser or a watcher. Never stop a process you did not start. A test server `bin/run_tests` started is the runner's, so leave it. Never stop a shared Redis or Postgres, even one you started, because other checkouts use it. Remove each worktree this session created once its branch is merged into the integration branch, or for a verification worktree once its verdict is recorded.

## Task touchpoints

- **During the build Maestro is not part of this flow.** No tracking items,
  no stage flips, no progress comments — the conversation is the work record
  until close-out.
- The **only** item a vibe creates is step 9's. Work that deserves a live
  task deserves `$maestro-task` — hand off.
- If the change closes an **existing** task (you notice one, or the user
  names one), do that item's close-out instead: comment the commits, flip its
  stage — any session that finishes a tracked item flips it. No separate
  history item then.
- **Name what you touched.** The history item, or any item you closed, gets its
  title and URL — not a bare `#588` — and the project by name (`project
  "Backlog"`, not `board 8`). Ids are internal keys the reader has to look up.
- **Say who wrote it.** Pass `client=` (the client you are running in) and
  `model=` (your model id) on the `create_board_item`, `update_board_item` and
  `comment_on_item` calls a close-out makes. The server cannot observe either,
  so a write that does not say is recorded under the default label.

## Forbidden

- Silently growing a vibe into a multi-session build — escalate instead.
- Writing no tests for a behavior change because "it's just a vibe" — the tier
  decides which tests *run*, never whether the change is covered.
- Reporting a vibe as verified when the tier's run did not happen.
- Creating live tracking items, workspecs, or `planning/` files — the born-done
  history item at close-out is the single exception, filed once, at the end,
  only for completed vibes.
- Writing a transcript or a file dump as a knowledge entry.
