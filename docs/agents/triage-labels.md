# Triage Labels

Canonical role → label mapping for Tickwright. The full label catalog with colors and descriptions lives in [`docs/workflow/labels.md`](../workflow/labels.md); this file is the role lookup used by skills.

| Canonical role            | Label string in this tracker | Meaning                                       |
| ------------------------- | ---------------------------- | --------------------------------------------- |
| `needs-triage`            | `needs-triage`               | Maintainer needs to evaluate this issue       |
| `needs-info`              | `needs-info`                 | Waiting on reporter for more information      |
| `ready-for-agent`         | one priority label, **no** human-gate labels | Fully specified, ready for an agent to pick up |
| `ready-for-human`         | `ready-for-human`            | Requires human implementation                 |
| `needs-human-validation`  | `needs-human-validation`     | Maintainer must validate before work starts   |
| `blocked`                 | `blocked`                    | Hard-blocked by an external dependency        |

When a skill mentions a role (e.g. "apply the AFK-ready triage label"), use the corresponding label string from this table. Tickwright does **not** use a single `ready-for-agent` label — the absence of human-gate labels combined with a priority label is the signal that an issue is ready.

## PR State Labels

Each open PR must have exactly one state label. The transitions and commands are documented in [`issue-tracker.md`](./issue-tracker.md#pr-lifecycle).

| Label                      | Owner              | Meaning                                      |
| -------------------------- | ------------------ | -------------------------------------------- |
| `review:needed`            | reviewer agent     | PR is waiting for `code-review`              |
| `review:changes-requested` | fixer agent        | Latest review blocks merge                   |
| `review:addressed`         | reviewer agent     | Findings were fixed; re-review needed        |
| `review:passed`            | human maintainer   | Merge gate passed; waiting for human merge   |

Set these with `gh pr edit` — exactly one at a time, clearing the others (see [issue-tracker.md](./issue-tracker.md#pr-lifecycle)).

## Priority Labels

Every AFK implementation issue created by `to-tickets` gets exactly one priority label:

| Label      | Meaning                                                  |
| ---------- | -------------------------------------------------------- |
| `critical` | Blocks operation, data integrity, or recovery            |
| `infra`    | Infrastructure, scaffolding, schemas, shared foundations |
| `tracer`   | Normal vertical implementation slice                     |
| `polish`   | Low-risk cleanup/refinement                              |

## Domain Labels

These "heavy" labels mark risky areas. Use the strongest model for an issue that carries one. **Canonical source: `docs/workflow/labels.md`** — keep this list in sync with it.

Heavy:

- `recovery` — crash/restart recovery, idempotency, sagas, checkpoints
- `engine` — core event-bus, order-lifecycle state machine, runner
- `exchange` — exchange adapter, order placement/cancel, reconciliation
- `chain` — live Hyperliquid integration, signing, key material
- `concurrency` — async ordering, races, delivery guarantees
- `unsafe` — modifies an invariant flagged "unsafe" in `GLOSSARY.md`

## Pick order and intra-PRD ordering

To choose the next slice to implement:

1. Walk open PRD issues (label `prd`) in the repo, sorted by issue number ascending.
2. For each PRD, walk its open sub-issues in the order returned by GitHub (attachment order).
3. Pick the first sub-issue whose Status is `Todo` and whose labels do **not** include any of `needs-human-validation`, `ready-for-human`, `needs-info`, or `blocked`.
4. Stop at the first match across all PRDs.

Priority labels do not change this order. They serve human triage.

### Enforcing intra-PRD ordering

To enforce "slice B must wait for slice A," apply the `blocked` label to slice B **and** create GitHub's real dependency relationship (`…/issues/B/dependencies/blocked_by` with A's database id — see *Link a blocker* in [`issue-tracker.md`](./issue-tracker.md)). The `blocked` label is what the pick order filters on; the dependency is what makes the slice order machine-readable everywhere else. When slice A merges, remove `blocked` from slice B so it can be picked next.

Rule of thumb: when `to-tickets` opens slices for a new PRD, label every slice except the first as `blocked` and chain each slice's dependency to its predecessor. As each slice merges, unblock the next.

When closing an issue (or merging a PR that closes one), find the issues it was blocking with a query — the real dependency graph, not a prose scan:

```sh
gh api repos/MarcosACH/tickwright/issues/<closed>/dependencies/blocking --jq '.[] | "#\(.number)"'
```

For each returned issue, check whether any blocker is still open:

```sh
gh api repos/MarcosACH/tickwright/issues/<blocked>/dependencies/blocked_by \
  --jq '.[] | select(.state=="open") | "#\(.number)"'
```

If that returns nothing (no open blockers remain), remove `blocked` from the issue so it can be picked.
