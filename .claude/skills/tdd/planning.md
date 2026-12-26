# Planning a TDD session

Do this before the first test. Keep it cheap. Read the issue, the module map's table of contents, and
the map sections for the modules in scope. Leave everything else to the behavior that needs it.

## 1. Look for a saved plan

Get the issue number `N` from the user's message or from the branch name. Then look for
`.agents/plans/issue-<N>.md`. On an issue branch, the `resume-from-plan` hook has already printed the open
behaviors.

If there is a plan:

1. Check it against `git log --oneline <base>..HEAD`. The plan is written by hand, so it can be wrong.
2. Tell the user where the work stopped, what comes next, and anything that does not match.
3. Ask before you continue. Then go to the loop. Skip the steps below that the plan already settles.

If there is no issue number, there is no plan file. Skip steps 2 and 3, and keep the plan in the chat.

## 2. Pick up the issue

- Read it: `gh issue view <N> --comments`.
- Remove `needs-triage` if it is there, and move the Status to `In Progress`. Do this now, not when
  the PR opens. The commands are in [issue-tracker.md](../../../docs/agents/issue-tracker.md).

## 3. Create the branch

**Ask the user which base branch to use.** Never branch from whatever is checked out. Show the
candidates: `main`, a feature branch, or the branch of a parent slice. After the user confirms,
name the branch as [CONTRIBUTING.md](../../../CONTRIBUTING.md#branches-commits-and-prs) says:

- **Default:** `git checkout -b <type>/issue-<N>-<short-name> <base>`.
- **Worktree:** use one only when the tree is dirty or a second issue is in progress. Put it outside
  the repo, or ruff and pytest will pick it up.

```bash
git worktree add ../tickwright-issue-<N> -b <type>/issue-<N>-<short-name> <base>
cd ../tickwright-issue-<N>
uv venv && uv sync          # a worktree has no .venv, so tests cannot run without this
cp ../tickwright/.env .     # ignored by git, so it is not copied. Skip if there is none
mkdir -p .agents/plans      # also ignored. Copy the issue's plan here if one exists
```

## 4. Agree on the plan

Use the terms in `GLOSSARY.md` for names, and respect the ADRs in the area. For a new or changed
interface, call the Skill tool with "codebase-design" and look for a deep module. Then confirm with
the user:

- [ ] The interface changes
- [ ] The seams under test, with what each one catches and misses
- [ ] The behaviors to test, in order of priority. List behaviors, not implementation steps

Do not write code or tests until the user approves.

## 5. Save the plan

Write the approved plan to `.agents/plans/issue-<N>.md`. It survives `/clear` and compaction. Git
ignores it, because it is session state.

```markdown
# issue-<N>: <title>

base: <branch> | worktree: <path or ->
seams under test: <the confirmed seams>

- [x] 1. refuses a leverage below 1 (domain/leverage.py) a1b2c3d
- [ ] 2. refuses a leverage above the instrument cap (domain/leverage.py)
```

Keep the `- [ ]` format. The `resume-from-plan` hook reads only those lines. Do not copy ADR text into
the plan.
