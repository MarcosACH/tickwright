---
name: code-review
description: Use when the user asks to review a branch, a PR, or a diff before merge. Produces BLOCKING, WARN and NIT comments that gate the merge. Use blast-radius to find what a change could break beyond the diff.
disable-model-invocation: true
---

# Code review

Review a diff on two axes:

- **Standards**: does the code conform to this repo's documented coding standards?
- **Spec**: does the code faithfully implement the originating issue / spec?

A change can pass one and fail the other. Do both checks in full and report them apart, so one result
never hides the other.

The reviewer never fixes code. Every finding is a comment that the implementing agent must resolve.

## 1. Gather the context

- Read the issue the PR closes (`Closes #N`). If there is no issue and no other spec, **stop and ask
  the user.**
- Read its parent PRD. The parent says what is deferred to a later slice. Its "Out of scope" section
  is a hard limit on what to flag. If `parent` is null, the issue is the whole spec.
  ```bash
  gh api graphql -f query='{ repository(owner:"MarcosACH",name:"tickwright") { issue(number:N) { parent { number title body } } } }'
  ```
- Get the diff: `gh pr diff <PR#>`, or `git diff main...HEAD` for a local branch. If it is empty,
  stop and say so.
- List the touched modules and the ADRs that cover them.
- Pick the optimization axis: correctness, performance or maintainability. The default is correctness.
- On a re-review, read the earlier reviews and replies too. See [Merge gate](#6-merge-gate).

For a PR, read [pr-target.md](pr-target.md) now. It says how to read and run the PR head without
touching the user's branches, and how to post the review.

## 2. Run the mechanical checks

Run them on the code under review. If the PR head is not checked out, use the detached worktree from
`pr-target.md`. A green result on the wrong branch means nothing.

```bash
uv run ruff format --check .
uv run ruff check .
uv run mypy           # bare: a path argument skips `.claude/hooks`
uv run lint-imports
uv run pytest --cov --cov-report=term-missing --cov-fail-under=90
```

Any failure is BLOCKING. `.github/workflows/ci.yml` is the source for this list. If they disagree,
ci.yml wins and this list needs a fix. Its `compileall` and `pip-audit` steps run only in CI.

## 3. Review the diff

Do both checks yourself, Spec first. Do not start sub-agents, unless the user asks for them. Then
follow [two-agents.md](two-agents.md).

You may run code to prove a finding. Put scratch files outside the repo, and do not edit the checkout.

**Spec check.** Check each acceptance criterion against the diff. Do not skip this when the code looks
good. Look for:

- **Missing or partial.** The issue asks for it and the diff does not fully deliver it. BLOCKING.
  Work the parent PRD defers to a later slice is not missing.
- **Built wrong.** It looks delivered, but the code does something different. BLOCKING.
- **Not asked for.** Behavior the issue did not ask for. WARN.

Use `Category: spec` and quote the issue line in **Why**.

**Standards check.** Read [standards.md](standards.md) and [smells.md](smells.md) and follow them. Do
this in full, even when the Spec check already found a BLOCKING problem.

## 4. Check the findings

Before you publish a finding, open the cited line and confirm the claim. Then:

- Drop what you cannot confirm, what is only hypothetical, and what ruff or mypy already catches.
- If both checks find the same problem, keep it once, under the axis with the higher severity.
- If there are more than 5 NITs, raise the shared pattern as one WARN and drop the rest.
- Give each finding an ID.

## 5. Write the review

Use one block per finding. The implementing agent reads these blocks, so keep the format exact.

```
### [SEVERITY] R### | path/to/file.py:LINE | Short title
**Category**: spec | errors | typing | async | concurrency | performance | api | testing | tooling | docs | security | smell
**Why**: One sentence on what goes wrong.
**Fix**: One sentence with the change to make. Add a snippet if it is not obvious.
**Status**: open
```

IDs run in one sequence across both axes. Never renumber them. A re-review continues the sequence.

| Severity | Use it for | Effect |
| -------- | ---------- | ------ |
| BLOCKING | A requirement missing, partial or built wrong. A correctness bug or data loss. A swallowed exception on a critical path. New behavior with no test. A failed mechanical check. An unjustified breaking change to a public API. A security defect. A broken ADR or invariant. | Blocks the merge until resolved and verified. |
| WARN | Behavior nobody asked for. A broken repo convention. A slow path. A smell that makes a likely next change risky or harder. A missing edge-case test. A weak API. Missing type hints on a public surface. | Fix it, or the user waives it. |
| NIT | Style, naming, other smells, small doc problems. | Optional. |

The review body has this shape:

```markdown
# Review of <branch> @ <short-sha>
Reviewer: code-review skill
Reviewed: <ISO date>
Optimization axis: <correctness | performance | maintainability>

## Mechanical
- ruff format: pass | FAIL
- ruff check: pass | FAIL
- mypy: pass | FAIL
- lint-imports: pass | FAIL
- pytest: pass | FAIL (N failures, coverage N%)

## Standards
<finding blocks, BLOCKING first, or "No findings.">

## Spec
<finding blocks, BLOCKING first, or "No findings.">

## Summary
- BLOCKING: N open
- WARN: N open
- NIT: N open
- Merge: BLOCKED | READY

Review-State: changes-requested | passed
```

`Review-State` is `passed`, and Merge is `READY`, only when every BLOCKING and WARN is resolved or
waived and nothing is regressed. Otherwise use `changes-requested` and `BLOCKED`.

Put the review in one place only:

- **PR**: post it as `pr-target.md` says. Write no local review file in the repo.
- **Local branch with no PR**: write `review-<short-sha>.md` at the repo root.

If the diff is a one-way door with a wide blast radius, suggest in your reply that the user runs
`/blast-radius` before merge. The `pr` skill defines both terms under
[Merge danger](../pr/SKILL.md#merge-danger). This is not a finding and does not block the merge.

## 6. Merge gate

1. The implementing agent fixes a finding, commits, and records `**Status**: resolved, <commit-sha>`
   under its ID. On a PR it adds a reply and never edits an old comment. In a local file it edits in
   place.
2. Run this skill again on the new HEAD. The latest status for each ID wins.
3. Check that each `resolved` finding is really fixed at the cited SHA. If not, mark it
   `**Status**: regressed` and raise its severity one level. A smell never goes above WARN, but
   `regressed` still stops the merge.
4. Add new findings, then post the full updated review.

The PR can merge only when the latest review says `Review-State: passed` and the PR has the
`review:passed` label.

Only the user can waive a WARN: `**Status**: waived, <reason>`. An agent may record the user's
words, but it never waives a finding itself.
