---
name: pr
description: Use when writing or editing a PR body. Sets its sections, its evidence, and whether the merge can be undone.
---

# PR body

This is the one source for the shape of a PR body in this repo. How to open the PR (assignee, state
label, base branch, link check) is in
[`docs/agents/issue-tracker.md` → Creating PRs](../../../docs/agents/issue-tracker.md#creating-prs).
The writing rules in `CLAUDE.md` → How to write apply to every line.

## Template

```markdown
Closes #<N>

## Problem

<What was wrong or missing, in the words used in the issue. Why it matters.>

## Solution

<What changed, and why it has this shape. Name any option you rejected.>

## Evidence

- Before: <the test that failed, or the run that showed the fault>
- After: <the same test passing, or the run that now passes>

## Merge danger

**Door:** <one-way or two-way>. <One line on why.>

**Blast radius:** <who or what a bad merge reaches>

## Docs

- <each doc, ADR, CONTEXT.md entry or module map this PR changed>

## Checks

<the commands you ran and their results>
```

Add a named section between Solution and Evidence for anything a reviewer must not miss. Examples
are a breaking change (#743) or a cost (#733). Keep the sections in this order.

## Sections

### Closes #N

Put it on the first line. The `pr-policy` check and the `no-unlinked-prs` hook look for it.

### Problem

Open with the problem, never with a list of what you built. Use the words of the issue. Give the
concrete case: a log line, a number, a date.

### Solution

Say what changed and why it has this shape. Keep rejected options to one line each.

### Evidence

Show the change working, before and after.

- A test that failed before the change and passes after it. Name the test.
- For engine behavior, a `/verify-tickwright` run. Give the run id and quote its verdict line. The
  evidence folder is not committed, so a path helps no one.
- For performance, the measurement before and after (#739).
- For a docs-only change, write "None. Docs only."

### Merge danger

Decide whether a revert fully undoes a bad merge.

- **Two-way door.** A revert undoes it. Examples: logging, docs, tests, and a refactor that changes
  no stored data, no event, no config and no strategy API.
- **One-way door.** A revert does not undo it. Examples in this repo:
  - It writes stored data that an older version cannot read, or reads wrong (#752).
  - It changes the shape of an event, so stored events no longer replay the same way.
  - It renames a `TICKWRIGHT_*` variable or changes its default. Users who already changed their
    config break again on the revert.
  - It breaks the strategy API, so user strategies fail (#743). Users who already changed their
    strategy break again on the revert.
  - It changes what the engine sends to a live venue. A revert does not take back a filled order.

The blast radius names who or what a bad merge reaches. Examples: paper only, live venue orders,
user strategies, stored data, operator alerts.

For a one-way door with a wide radius, suggest that the user runs `/blast-radius` before merge.

### Docs

List every file this PR changed because the change made it wrong (the docs-sync rule). Write "None"
if there are none.

### Checks

Give ruff, mypy, lint-imports and pytest, with the pytest counts. Say which test tiers you skipped.

## Visuals

A visual is optional, and a small fix needs none. Use one only when a flow or a structure changed.
Most PRs need at most one. Pick the smallest view that makes the point clear. Put it in Problem or
Solution, next to the text it supports. Show only the calls, events and states the point needs.

**Event order or a race.** Use a Mermaid sequence diagram. This one shows the race in #743:

```mermaid
sequenceDiagram
    participant S as Strategy
    participant B as Bus
    participant E as Engine
    S->>B: place, keyed BTC
    S->>B: cancel, keyed ETH
    B->>E: cancel
    Note over E: No such order, so nothing is cancelled
    B->>E: place
    Note over E: The order keeps resting
```

**Order saga states.** Use a Mermaid state diagram. Show only the states the change touches, and
label the arrow with the cause. This one shows the end state #632 set:

```mermaid
stateDiagram-v2
    SUBMITTED --> CANCELLED: IOC order matched nothing (was REJECTED)
```

**Steps inside a function.** Use a call tree in a `diff` block, with the changed lines marked:

```diff
 ExecutionManager._cancel
   look up the target order
+  sender is not the owner: log strategy.foreign_cancel and stop
   set cancel_signal_id
```

## Release PRs

A version bump uses another shape. Keep `Closes #<N>` on the first line. Then say why the release is
needed now. Then add `## Why MAJOR`, `## Why MINOR` or `## Why PATCH`, then `## Changes` and
`## Checks` (#752). Add Merge danger when the release carries a one-way door. The release procedure
is in [`docs/workflow/versioning.md`](../../../docs/workflow/versioning.md).

The idea for this skill comes from the `pr` skill in `mattpocock/skills`.
