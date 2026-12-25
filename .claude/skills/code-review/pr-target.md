# Reviewing a PR

## Leave the user's branches alone

The review is read-only on the user's working tree. Do not run `gh pr checkout`, `git checkout`, or
any fetch that names a local branch.

Read the PR head without creating a branch:

```bash
gh pr view <PR#> --json headRefOid --jq .headRefOid   # gives <SHA>
git fetch origin pull/<PR#>/head                      # fills FETCH_HEAD only
git show <SHA>:path/to/file.py
gh pr diff <PR#>
```

If the PR head is not what you have checked out, use a detached worktree. Run the checks there.

```bash
git worktree add --detach ../tickwright-pr-<N> <SHA>   # outside the repo, or ruff and pytest scan it
cd ../tickwright-pr-<N> && uv venv && uv sync          # a worktree has no .venv of its own
```

Remove it after you have confirmed the findings. Do this even when a check failed.

```bash
git worktree remove ../tickwright-pr-<N>
```

At the end, `git worktree list` shows only the user's own worktrees. `git branch --list 'pr-*-review'`
is empty.

## Read earlier reviews

`gh pr view <PR#> --json reviews,comments` gives every review and reply. Rebuild the status of each
`R###` from them. The latest one wins.

## Post the review

Write the body to a file outside the repo, then post it:

- Any open BLOCKING: `gh pr review <PR#> --request-changes --body-file <file>`
- Otherwise: `gh pr review <PR#> --comment --body-file <file>`
- GitHub rejects `--request-changes` on your own PR. Use `--comment` then.

## Set the label

Every open PR has exactly one `ralph:*` label. The `pr-policy` check enforces it. Set the new label and
clear the others in one edit:

```bash
# Ralph-State: changes-requested
gh pr edit <PR#> -R MarcosACH/tickwright --add-label ralph:changes-requested \
  --remove-label ralph:needs-review,ralph:review-addressed,ralph:ready
# Ralph-State: ready
gh pr edit <PR#> -R MarcosACH/tickwright --add-label ralph:ready \
  --remove-label ralph:needs-review,ralph:changes-requested,ralph:review-addressed
```

The state machine is in [`docs/agents/issue-tracker.md`](../../../docs/agents/issue-tracker.md) →
"Ralph PR lifecycle".
