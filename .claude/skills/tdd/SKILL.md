---
name: tdd
description: Test-driven development. Use when the user wants to build features or fix bugs test-first, mentions "red-green-refactor", or wants integration tests.
---

# Test-Driven Development

TDD is the red → green → refactor loop. This skill is the reference that makes that loop produce tests worth keeping: what a good test is, where tests go, the anti-patterns, and the rules of the loop. Every section applies on every cycle: consult them before and during the loop, not after.

**Before the first test, read [planning.md](planning.md) and follow it.** It covers resuming a saved plan, picking up an issue, the branch, and the plan the user approves.

When exploring the codebase, read `CONTEXT.md` (if it exists) so test names and interface vocabulary match the project's domain language, and respect ADRs in the area you're touching.

## What a good test is

Tests verify behavior through public interfaces, not implementation details. Code can change entirely; tests shouldn't. A good test reads like a specification: "a market order fills at the latest tick" tells you exactly what capability exists, and it survives refactors because it doesn't care about internal structure.

See [tests.md](tests.md) for examples and [mocking.md](mocking.md) for mocking guidelines.

## Seams: where tests go

A **seam** is the public boundary you test at: the interface where you observe behavior without reaching inside. Tests live at seams, never against internals.

**Test only at pre-agreed seams.** Before writing any test, write down the seams under test and confirm them with the user. No test is written at an unconfirmed seam. You can't test everything, so agreeing the seams up front is how testing effort lands on the critical paths and complex logic instead of every edge case.

Ask: "What's the public interface, and which seams should we test?" Give each proposed seam a one-line note on what it catches and what it misses.

When the shape of that interface is itself in question (how deep the module is, where the seam belongs, what the interface should expose), call the Skill tool with "codebase-design" for the vocabulary. It is the shared source of the module, interface, depth, seam, adapter, payoff and locality terms, and it is a reference to consult, not a session to run.

## Anti-patterns

- **Implementation-coupled**: mocks internal collaborators, tests private methods, or verifies through a side channel (querying the database instead of using the interface). The tell: the test breaks when you refactor but behavior hasn't changed.
- **Tautological**: the assertion recomputes the expected value the way the code does (`assert notional(price, qty) == price * qty`, a snapshot derived by hand the same way, a constant asserted equal to itself), so it passes by construction and can never disagree with the code. Expected values must come from an independent source of truth: a known-good literal, a worked example, the spec.
- **Mock drift**: a boundary mock returns, raises or writes something the real dependency never would, so the test passes against behaviour that doesn't exist. Take the mock's behaviour from an independent source of truth too: a recorded response, the dependency's docs or types, a contract test.
- **Horizontal slicing**: writing all tests first, then all implementation. Bulk tests verify _imagined_ behavior: you test the _shape_ of things rather than user-facing behavior, the tests go insensitive to real changes, and you commit to test structure before understanding the implementation. Work in **vertical slices** instead: one test → one implementation → repeat, each test a **tracer bullet** that responds to what the last cycle taught you.

## Rules of the loop

- **Red before green.** Write the failing test first, then only enough code to pass it. Don't anticipate future tests or add speculative features.
- **One slice at a time.** One seam, one test, one minimal implementation per cycle.
- **Refactor after green.** If the code you just wrote has a smell, clean it up before the next red. See below.
- **Ask before the next behavior.** After each cycle, ask the user whether to continue or stop here. Never chain behaviors on your own.
- **Read code only when the current behavior needs it.** Do not load the whole subsystem before the first test. Read ADRs by section, amendments first ([adr-reading.md](../../../docs/agents/adr-reading.md)).

## Refactor after green

Check the code you just wrote against the [smell list](../code-review/smells.md). If it has no smell, move on.

- Never refactor while red.
- Change structure only. New behavior needs its own red test.
- Run the test file after each step.
- If the new code repeats logic from an earlier cycle, clean that up now too.
- If the problem is in older code, fix it only when the fix is small. Otherwise tell the user.

`/code-review` checks the whole diff against the same list later. That is not a reason to skip this.

## Commits and checks

- Make one commit per green and a separate `refactor(scope): ...` commit per refactor. Use Conventional Commits (`CONTRIBUTING.md`), because one bad subject fails the `pr-policy` CI check.
- After each commit for a green, tick the behavior in the plan and add the commit sha.
- Each cycle, run the one test file: `uv run pytest tests/<area>/test_x.py -v`.
- After each green, run `uv run mypy` and `uv run ruff check .`.
- Before the branch is done, run the full suite once: `uv run pytest -v`.

## Open the PR

When every behavior in the plan is done, the full suite is green, and the branch is pushed, **ask the user if they want a PR.** Wait for the answer.

If no, stop here. Leave the branch pushed and the issue in `In Progress`. The user may want `/improve-codebase-architecture` first, which can open the PR later.

If yes:

1. **Ask the user which base branch the PR should merge into.** Never pick one silently. Wait for the answer, then pass it with `--base <branch>`.
2. Call the Skill tool with "pr" to write the body. Open the PR with `gh pr create`, `Closes #<n>` on the first line of the body, `--assignee @me` and `--label ralph:needs-review`. See [docs/agents/issue-tracker.md](../../../docs/agents/issue-tracker.md) for the conventions.
3. Check that the PR is linked to the issue, then move the issue to `In Review`.
