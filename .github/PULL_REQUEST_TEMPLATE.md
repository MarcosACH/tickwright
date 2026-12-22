<!--
One PR per issue. See CONTRIBUTING.md.
The PR merge is what closes the issue; never close issues by hand.
The body shape and what each section needs: .claude/skills/pr/SKILL.md
-->

Closes #

## Problem

<!-- What was wrong or missing, and why it matters. -->

## Solution

<!-- What changed, and why it has this shape. -->

## Evidence

<!-- Before and after: the test that failed and now passes, or a /verify-tickwright run. -->

## Merge danger

**Door:** <!-- one-way or two-way, and why -->

**Blast radius:** <!-- who or what a bad merge reaches -->

## Docs

<!-- Each doc this PR changed, or "None". -->

## Checks

<!-- The commands you ran and their results. -->

## Type of change

- [ ] Feature slice (vertical: crosses feed → strategy → exchange → engine)
- [ ] Bug fix
- [ ] Docs / ADR / CONTEXT
- [ ] Chore / tooling / CI

## Checklist

- [ ] **Vertical slice** — this crosses every relevant layer in one PR (no horizontal layer in isolation).
- [ ] **TDD** — a failing test was written first, then made to pass (red → green → refactor).
- [ ] Tests exercise the **public interface**; mocks only at process boundaries (HTTP/WS, Kafka, clock, randomness).
- [ ] `uv run ruff format --check .` · `uv run ruff check .` · `uv run mypy` all pass locally.
- [ ] Coverage stays **≥ 90% on the core**.
- [ ] Load-bearing decisions captured as an **ADR**; new/changed vocabulary reflected in **CONTEXT.md**.
- [ ] One logical change; commit messages follow the Conventional Commits convention.
