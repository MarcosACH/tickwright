---
name: tdd
description: Use when the user asks to build a feature or fix a bug test-first. Triggers on TDD, red-green-refactor, and write the test first.
---

# Test-Driven Development

## Philosophy

**Core principle**: Tests should verify behavior through public interfaces, not implementation details. Code can change entirely; tests shouldn't.

**Good tests** are integration-style: they exercise real code paths through public APIs. They describe _what_ the system does, not _how_ it does it. A good test reads like a specification - "user can checkout with valid cart" tells you exactly what capability exists. These tests survive refactors because they don't care about internal structure.

**Bad tests** are coupled to implementation. They mock internal collaborators, test private methods, or verify through external means (like querying a database directly instead of using the interface). The warning sign: your test breaks when you refactor, but behavior hasn't changed. If you rename an internal function and tests fail, those tests were testing implementation, not behavior.

See [tests.md](tests.md) for examples and [mocking.md](mocking.md) for mocking guidelines.

## Seams — where tests go

A **seam** is where you test: the interface where you observe behavior without reaching inside. In this repo the seams are the ADR-0032 Protocols — `Strategy`, `MarketFeed`, `Exchange`, `EventBus`, `Store`, `Clock`, fill models — wired with their real lightweight implementations (`InMemoryBus`, `SQLiteStore(":memory:")`, `PaperExchange`, `ManualClock`, `ReplayFeed`). Tests live at seams, never against internals.

**Test only at pre-agreed seams.** Before writing any test, write the seams under test down and confirm them with the user — no test is written at an unconfirmed seam. If the driving PRD already sketched its test seams (`/to-spec` does this), start from those and confirm they still hold. Agreeing the seams up front is how testing effort lands on the critical paths and complex logic instead of every edge case — prefer existing seams, and put any new one at the highest point you can.

Ask: "What's the public interface, and which seams should we test?" Give each proposed seam one line on what it catches and one on what it misses. The user can then judge the trade instead of approving a bare list.

Sometimes the shape of that interface is itself in question: how deep the module is, where the seam belongs, what the interface should expose. Then call the Skill tool with "codebase-design" for the vocabulary. It is the shared source of the module, interface, depth, seam, adapter, payoff and locality terms. It is a reference to consult, not a session to run.

## Anti-Pattern: Horizontal Slices

**DO NOT write all tests first, then all implementation.** This is "horizontal slicing" - treating RED as "write all tests" and GREEN as "write all code."

This produces **crap tests**:

- Tests written in bulk test _imagined_ behavior, not _actual_ behavior
- You end up testing the _shape_ of things (data structures, function signatures) rather than user-facing behavior
- Tests become insensitive to real changes - they pass when behavior breaks, fail when behavior is fine
- You outrun your headlights, committing to test structure before understanding the implementation

**Correct approach**: Vertical slices via tracer bullets. One test → one implementation → repeat. Each test responds to what you learned from the previous cycle. Because you just wrote the code, you know exactly what behavior matters and how to verify it.

```
WRONG (horizontal):
  RED:   test1, test2, test3, test4, test5
  GREEN: impl1, impl2, impl3, impl4, impl5

RIGHT (vertical):
  RED→GREEN: test1→impl1
  RED→GREEN: test2→impl2
  RED→GREEN: test3→impl3
  ...
```

## Anti-Pattern: Tautological Tests

A **tautological test** recomputes its expected value the way the code does, so it passes by construction and can never disagree with the code. `assert fill_price(tick) == tick.price` when the implementation *is* `return tick.price`; a property test whose oracle is a copy of the function under test; a hand-derived snapshot computed with the same formula. These are green the moment they're written and stay green when the behavior breaks — worse than no test, because they read as coverage.

Expected values must come from an **independent source of truth**: a known-good literal (`Decimal("50000")`), a worked example from the SPEC or an ADR, or a genuinely different computation. For a `hypothesis` property, assert an *invariant* the code doesn't compute the same way (duplicate-delivery convergence, a saga never leaving a legal state) — not the function's own output re-derived. See [tests.md](tests.md).

## Anti-Pattern: Mock Drift

**Mock drift** is a boundary fake that returns, raises or records something the real dependency never would. The test then passes against behavior that does not exist. A fake Hyperliquid response with a field the API never sends is the typical case. So is a fake exchange that accepts an order the venue would reject.

Take the fake's behavior from an independent source of truth, the same rule as for expected values. Use a recorded real response, the pinned SDK's docs or types, or a contract test against the real service. See [mocking.md](mocking.md).

## Context budget

A `/tdd` run starts somewhere above 12k tokens before its first tool call — resident repo
instructions, this skill, the harness's own system prompt and tool schemas — and degrades somewhere
around **120k**. The floor is not zero and no in-thread discipline beats it, so the goal is *staying
clear of the line while there is still editing to do*, not hitting an arbitrarily low number.

### Read in vertical slices, not horizontally

Loading the whole subsystem before the first red test is
[horizontal slicing](#anti-pattern-horizontal-slices) applied to **context**, and it fails for the
same reason horizontal test-writing does: you commit to an understanding before the code has taught
you which parts mattered. Five tests then five implementations is the same shape as read-everything
then implement-against-it.

So split the reading in two:

- **Cheap planning, before the first test — target ≈5–7k.** The issue body (`gh issue view <N>`),
  the module map's **TOC**, the map sections for the modules in scope, and the behavior list.
  Nothing else.
- **Per-behavior reading, acquired when its test is written.** The source and the ADR sections a
  behavior needs are read inside that behavior's red→green cycle, not in advance.

**The long docs are read by section, and that is now true rather than asked for.** The
`no-unsliced-doc-reads` hook refuses a whole `Read` or a `cat` of a module map, an ADR, `CONTEXT.md`
or a research note, and answers with the file's own index — so the invocation and the section list
arrive together, at the moment you need them. Two things the index cannot tell you:

- **Sections are chosen, not swept.** In `docs/module-maps/trade-economics-accounting-surface.md`
  they run 0.6k (`Leverage`) to **3.2k** (`PortfolioProjection`, 12,865 chars), so four of the wrong
  ones blow the cheap-planning budget on their own.
- **Pass the bare module name** as the heading substring. The TOC prints the path inside backticks
  (``PortfolioProjection (`engine/portfolio.py`)``), so a substring copied with the parenthesised
  path but without them matches nothing.

**Read a marked section's amendments before its prose.** The `(+N)` beside a heading in that index
counts the `**( … **)**` blocks it carries; those hold the current decision and the prose above them
is often the version it replaced. Reading in document order is how issue #190 could have shipped
ADR-0040 §5's superseded `PaperExchangeConfig` placement and neither of §4's field defaults. The
flag, the delimiter rule and that counter-example are canonical in
[docs/agents/adr-reading.md](../../../docs/agents/adr-reading.md); reach for the full section only
when the *original reasoning* is what the behavior needs.

What stays up front is the **agreement**, not the code reading: the seams under test and the
behavior list are still confirmed with the user before anything is written (Planning checklist
below).

Worked example — issue #190, the leverage config surface: four interacting ADRs across `domain`,
`app`, both `Exchange` adapters and the engine projection chain. Commit `d9464fc` ("refuse a meta
entry whose leverage cap cannot be read") is commit 8 of 9 and touches only
`venues/hyperliquid/universe.py` and its test. That file was needed for one late behavior and
nothing before it — read during planning, it would have sat resident through every `domain`
behavior that landed first, for no benefit.

### Use `Edit` for any file you have already read

The rule, its cache-staleness rationale, its coverage of `sed -i`, and the fact that it deliberately
overrides the harness-injected bypass-permissions guidance are all canonical in
[CLAUDE.md → Context Discipline](../../../CLAUDE.md). Read it there; don't restate it here.

What is specific to a TDD loop is the **multiplier**. You touch the same handful of files once per
red→green cycle, so "already read in this session" describes every file you touch after its first
cycle, and each Bash write buys a re-read on the next one. On the #190 run that compounded to ~10k
across six files — `build.py`, `instrument.py`, `config.py`, `errors.py`, `universe.py` and
`domain/__init__.py`. Reserve the heredoc for what a cycle genuinely **creates**: a new test module,
a new source module.

## Workflow

### 1. Planning

**Resume check — before any exploration.** On a `ralph/issue-<N>` branch the `resume-from-plan`
hook has already put the plan's path and its open behaviors in this window at session start, so
locating the file is not work you have to do. Where it has not — invoked with an issue reference
(`/tdd #190`) that is not the current branch, or in a session that started before the branch was
cut — derive `N` from the reference or from `git branch --show-current`, then look for
`.agents/plans/issue-<N>.md`. Either way, **reconcile it rather than trusting it** — a plan goes
stale when behaviors land, when the base branch moves, and when the ticket gets recut. The recorded
shas are the cheap guard: one `git log --oneline <base>..HEAD` (~200 tokens) reconciles the file
against reality. Then state the resume point ("behaviors 1–4 done through `<sha>`, next is 5") and
**ask before continuing** — same discipline as confirming the base branch below. A confirmed plan
replaces the exploration, not the confirmation steps.

If `N` is underivable — no issue reference and no `ralph/issue-<N>` branch, which is the shape of an
untracked one-off fix — there is no plan to find and none to write. Skip the artifact everywhere it
appears below and plan in-thread; the rest of the budget still applies.

**If invoked with an issue reference (URL or `#N`)**, before exploring code:

- Fetch the issue: `gh issue view <n> --comments`
- Apply the "picking up an issue" transition from [docs/agents/issue-tracker.md](../../../docs/agents/issue-tracker.md): remove the `needs-triage` label if present, move project Status to `In Progress`. Do this *now*, not at PR time — it signals the issue is being worked.
- **Confirm the base branch with the user before creating `ralph/issue-<N>`.** Never silently branch off whatever happens to be checked out. Ask explicitly which branch this work should be based on — examples: `main`, an in-flight epic branch like `feature/<epic-slug>`, or a parent slice's branch. Show the candidates you can see (`git branch --show-current`, the issue's parent PRD, sibling slices' branches via recent merges) and ask. Only after the user confirms, create the branch:
  - **Default — `git checkout -b ralph/issue-<N> <base>`.** Right for the common case: a clean tree with one issue in flight. It mutates the single working tree, which is fine when nothing is in the way.
  - **Worktree — when the tree is dirty at pickup, or a second issue is genuinely in flight** (e.g. a slice and its follow-up, each wanting its own checkout and its own `.venv`). A worktree gives the slice its own checkout so nothing gets stashed and the two don't take turns on one directory:
    ```bash
    git worktree add ../tickwright-issue-<N> -b ralph/issue-<N> <base>
    cd ../tickwright-issue-<N>
    uv venv && uv sync        # a worktree inherits no untracked files, so it has no .venv; skip this and the
                              # first `uv run pytest` dies on a missing interpreter — exactly when the red test
                              # is supposed to be failing for its own reason, the worst moment to be wrong about why
    cp ../tickwright/.env .   # untracked too, so it doesn't come across either (skip if the source has none)
    mkdir -p .agents/plans && cp ../tickwright/.agents/plans/issue-<N>.md .agents/plans/
                              # the plan is gitignored, so it doesn't come across either (skip on a fresh slice)
    ```
    Place it **outside** the repo (`../tickwright-issue-<N>`); nested, it gets swept into `ruff check .` and pytest collection. This is guidance, not a mandate — `git checkout -b` stays the default, and a worktree costs a full `uv sync` that is not worth it to fix a typo.

When exploring the codebase, stay inside the cheap-planning budget above — issue body,
module-map TOC, the map sections for the modules in scope, behavior list — and leave everything
else to the behavior that needs it. Use the project's domain glossary so that test names and
interface vocabulary match the project's language, and respect the ADRs in the area you're
touching, reading them by section.

Before writing any code:

- [ ] Confirm with user what interface changes are needed
- [ ] **Confirm the seams under test up front** (see [Seams](#seams--where-tests-go)) — no test at an unconfirmed seam
- [ ] Confirm with user which behaviors to test (prioritize)
- [ ] Call the Skill tool with "codebase-design". Identify opportunities for deep modules, and design interfaces for testability
- [ ] List the behaviors to test (not implementation steps)
- [ ] Get user approval on the plan
- [ ] Write the approved plan to `.agents/plans/issue-<N>.md` (below; skip when `N` is underivable)

Ask: "What should the public interface look like? Which behaviors are most important to test?"

**You can't test everything.** Confirm with the user exactly which behaviors matter most. Focus testing effort on critical paths and complex logic, not every possible edge case.

**Write the approved plan down.** Once the user approves, it goes to `.agents/plans/issue-<N>.md`,
not only into a conversation turn that compaction reconstructs lossily and `/clear` loses outright.
Keep it cheap — a header and a table, never restated ADR prose:

```markdown
# issue-<N>: <title>

base: <branch> | worktree: <path or ->
seams under test: <the confirmed seams>

| # | done | behavior | files | sha |
| - | ---- | -------- | ----- | --- |
| 1 | [x] | refuses a leverage below 1 | domain/leverage.py, tests/domain/test_leverage.py | a1b2c3d |
| 2 | [ ] | refuses a leverage above the instrument cap | domain/leverage.py, tests/domain/test_leverage.py | |
```

- **One plan per issue**, and the **behavior list is the session checkpoint**: after each behavior
  reaches green and is committed, tick its row. Then do any
  [refactor](#refactor-after-green) and ask the user whether to continue. The exception
  is a slice that is atomic because the vertical-slice policy forces every layer into one PR —
  there, several sessions on one branch is the answer, which a resumable plan already handles.
- The path is **gitignored**, alongside `evals/results/` and `docs/private/`: a per-issue plan is
  run state, not a reviewable artifact. Committed, it would fall under the mandatory docs-sync
  policy, where a plan that drifts from the shipped code becomes a bug by that policy's own rule.

### 2. Tracer Bullet

Write ONE test that confirms ONE thing about the system:

```
RED:   Write test for first behavior → test fails
GREEN: Write minimal code to pass → test passes
```

This is your tracer bullet - proves the path works end-to-end. It is also the first cycle, so
[refactor after green](#refactor-after-green) applies to it too.

### 3. Incremental Loop

For each remaining behavior:

```
RED:      Write next test → fails
GREEN:    Minimal code to pass → passes, commit
REFACTOR: Only if the new code has a smell → still passes, commit
```

Rules:

- One test at a time
- Only enough code to pass current test
- Don't anticipate future tests
- Keep tests focused on observable behavior
- **Tick the behavior's row in `.agents/plans/issue-<N>.md` and record its commit sha in the same
  step as the commit** — one row edited per cycle, so the plan stays cheap. It is maintained
  through Implementation, not written once at the end of Planning: a resumed session that knows
  the behavior list but not where it stopped re-derives exactly what the artifact exists to
  prevent. Read that file for what's next rather than scrolling conversation history.
- **After the cycle's last commit, ask the user** whether to continue with the next behavior now or resume
  later — don't chain behaviors automatically.
- Commit subjects follow Conventional Commits — `feat|fix|docs|refactor|test|chore|ci(scope)?: ...` (see `CONTRIBUTING.md`). The `pr-policy` CI check rejects the eventual PR on a single non-conforming subject, so get it right per commit, not at PR time.

### Refactor after green

Refactor inside the loop: after each green, before the next red. Do not save it for the end.

It is optional in each cycle. Check the code you just wrote against the
[smell list](../code-review/smells.md). If it has no smell, skip the refactor and move on.

- **Never refactor while red.** Get to green first.
- Commit the green code before you start, so a bad refactor is easy to undo.
- Change structure only. New behavior needs its own red test.
- Run the test file after each step.
- Commit the refactor on its own, as `refactor(scope): ...`.
- If the new code repeats logic from an earlier cycle, clean that up now too.
- If the new code shows a problem in older code, fix it only when the fix is small. Otherwise tell
  the user.

`/code-review` checks the whole diff against the same list later. It is a second net, not a reason
to skip this step.

### Feedback cadence

Match the feedback loop to its cost — cheap checks often, the expensive one once:

- **Typecheck regularly** — `uv run mypy` after each green (and `uv run ruff check .` for lint). Fast, and catches the class of error a single test won't.
- **Run the single test file regularly** — `uv run pytest tests/<area>/test_x.py -v` (or `::TestClass::test`) is your inner loop; run it every red→green, not the whole suite.
- **Run the full suite once at the end** — `uv run pytest -v` before you consider the branch done, to catch cross-module regressions the focused runs miss. Don't pay for the full suite on every cycle.

## Scope: TDD ends at green commits

This skill stops after tests are green, code is committed, and the branch is pushed.

- **DO** move the issue's project status to `In Progress` at pickup (already covered in step 1 of the Workflow above).
- **DO NOT** open a pull request from this skill.
- **DO NOT** move the issue's project status to `In Review`.

PR creation and the `In Review` transition both belong to `/improve-codebase-architecture` — it owns the post-TDD deepening review and the PR opening step. Leave the branch pushed; the next skill takes it from there.

## Checklist Per Cycle

```
[ ] Test describes behavior, not implementation
[ ] Test uses public interface only
[ ] Test would survive internal refactor
[ ] Code is minimal for this test
[ ] No speculative features added
[ ] New code checked for smells, and refactored under green if it had one
```
