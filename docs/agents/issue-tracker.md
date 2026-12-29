# Issue tracker: GitHub

Issues and PRDs for Tickwright live as GitHub issues in a **single repository** — `MarcosACH/tickwright`. Use the `gh` CLI for all operations. All issues are tracked on a single user project board: **Tickwright - Workflow** (`https://github.com/users/MarcosACH/projects/2`).

## Issue routing

- **Parent PRDs** and **child slice issues** both live in `MarcosACH/tickwright`.
- A PRD breaks into one or more child vertical-slice issues, all linked as GitHub sub-issues of the parent.
- Every slice is a vertical tracer through the relevant layers (event bus → strategy → exchange adapter → reconciliation), filed as its own child issue under the PRD.

## Anatomy of a well-formed issue

Comprehensiveness is not optional. An issue missing metadata is invisible to triage; an issue with a thin body cannot be picked up without a round-trip. Whoever files an issue — a skill or a human — is responsible for filling **all** of the following before the issue counts as created. One command sets every field. See *Create an issue* below.

**Required metadata on every new issue:**

| Field | PRD (`to-spec`) | Slice (`to-tickets`) | Bug |
| --- | --- | --- | --- |
| **Title** | imperative capability name (e.g. "Crash-safe order-lifecycle saga") | the single vertical behavior (e.g. "Reject limit order when price crosses band") | observed defect (e.g. "Paper exchange double-fills on restart") |
| **Kind label** | `prd` | one priority label — `tracer` (default) / `critical` / `infra` / `polish`. If it needs a human, `ready-for-human` or `needs-human-validation` instead | `bug` |
| **Domain label(s)** | every heavy label that applies (`engine`, `exchange`, `recovery`, `chain`, `concurrency`, `unsafe`) | same | same |
| **Assignee** | `@me` | `@me` | `@me` |
| **Project + Status** | added to project 2, Status `Todo` (or `Backlog` if deferred) | same | same |
| **Parent link** | — | real GitHub sub-issue of its PRD | — |
| **Blocker links** | — | GitHub blocking link to every blocker, plus the `blocked` label (see *Link a blocker*) | same, if blocked |
| **Body** | template in [`to-spec`](../../.claude/skills/to-spec/SKILL.md) | template in [`to-tickets`](../../.claude/skills/to-tickets/SKILL.md) | [`bug_report.md`](../../.github/ISSUE_TEMPLATE/bug_report.md) template |

Milestones are **not** used; sequencing comes from Status plus the `blocked` label (see [pick order](./triage-labels.md#pick-order-and-intra-prd-ordering)).

## Conventions

- **Create an issue**: always use `.agents/tools/file-issue.py`. Do not use `gh issue create`, because it leaves the issue off the project board, and triage cannot see it there.
  ```sh
  .agents/tools/file-issue.py --title "..." --body-file body.md --label tracer --label engine \
    --parent 700 --blocked-by 774 --blocked-by 775
  ```
  - It assigns `@me` and puts the issue on project 2 with Status `Todo`. Add `--backlog` only to defer the issue.
  - `--parent` and `--blocked-by` are optional. They create GitHub's real links. A blocker also adds the `blocked` label.
  - Use `--body-file -` to read the body from stdin.
  - It reads the issue back from GitHub, then prints the URL.
  - On an error it exits 1. If the issue already exists, it prints the number and what is missing. Finish those steps by hand with the commands below. Do not run it again, because that files a second issue.
  - Each `gh` call has 30 seconds to answer. If the create call does not answer, the issue may exist. Look for it on GitHub before you run the command again.
- **Assignee**: every issue has the assignee `@me`, the GitHub user that `gh` is logged in as. An unassigned issue is not picked up. To fix an existing issue, use `gh issue edit <n> -R MarcosACH/tickwright --add-assignee @me`.
- **Issue kind (by label, not GitHub Issue Type)**: this repo is user-owned, and GitHub custom Issue Types are an organization-only feature, so they are **not** used here. Distinguish kind by label instead — every newly-filed issue must carry exactly one kind:
  - **PRDs** (filed by `to-spec`) → `prd`
  - **Child slice issues** (filed by `to-tickets`) → one priority label (`tracer` by default; `critical` / `infra` / `polish` as appropriate) and **never** `prd`. A slice that needs a human gets `ready-for-human` or `needs-human-validation` instead of a priority label
  - **Bug reports** → `bug`

  Pass it as a `--label` when you file the issue, or add it afterward with `gh issue edit <n> -R MarcosACH/tickwright --add-label prd`. The parent-vs-child distinction is thus `prd` (parent) versus a priority label or a human label (child slice).
- **Link as a sub-issue of a parent**: when an issue has a parent (e.g. a slice ticket under its PRD), make it a real GitHub sub-issue, not just a `## Parent` text reference. For a new issue, pass `--parent`. For an issue that already exists, use the REST API:
  ```sh
  CHILD_DB_ID=$(gh api repos/MarcosACH/tickwright/issues/<child-number> --jq '.id')
  gh api -X POST repos/MarcosACH/tickwright/issues/<parent-number>/sub_issues \
    -F sub_issue_id=$CHILD_DB_ID
  ```
  Note `-F` (numeric) not `-f` (string) — the API rejects a string-typed `sub_issue_id`. Verify with:
  ```sh
  gh api repos/MarcosACH/tickwright/issues/<parent>/sub_issues \
    --jq '[.[] | {number, title, repo: .repository.full_name}]'
  ```
  The `## Parent` body section in the issue template is human-readable redundancy, not a substitute for the API link.
- **Link a blocker**: when an issue is blocked by another (e.g. slice B must merge after slice A), you must create GitHub's real issue-dependency relationship and add the `blocked` label. Do not write blockers in the issue body. Always set both: the `blocked` label is what the [pick order](./triage-labels.md#pick-order-and-intra-prd-ordering) filters on (it does **not** read GitHub's dependency), and the relationship is what feeds the UI's blocked-by panel, GitHub's merge gating, and the unblock sweep in [`triage-labels.md`](./triage-labels.md). For a new issue, pass `--blocked-by`, which sets both. For an issue that already exists, add the label and use the REST API:
  ```sh
  BLOCKER_DB_ID=$(gh api repos/MarcosACH/tickwright/issues/<blocker-number> --jq '.id')
  gh api -X POST repos/MarcosACH/tickwright/issues/<blocked-number>/dependencies/blocked_by \
    -F issue_id=$BLOCKER_DB_ID
  ```
  `issue_id` is the numeric **database id** (`.id`), not the issue number — the same trap as `sub_issue_id` above. Passing the number would not error; it would silently link whatever issue holds that database id, in some unrelated repo. Always resolve it via `--jq '.id'`. Verify from either direction:
  ```sh
  gh api repos/MarcosACH/tickwright/issues/<blocked>/dependencies/blocked_by --jq '.[] | "#\(.number)"'
  gh api repos/MarcosACH/tickwright/issues/<blocker>/dependencies/blocking  --jq '.[] | "#\(.number)"'
  ```
- **Read an issue**: `gh issue view <n> -R MarcosACH/tickwright --comments`.
- **List issues**: `gh issue list -R MarcosACH/tickwright --state open --json number,title,body,labels --jq '[.[] | {number, title, labels: [.labels[].name]}]'`.
- **Comment**: `gh issue comment <n> -R MarcosACH/tickwright --body "..."`.
- **Apply / remove labels**: `gh issue edit <n> -R MarcosACH/tickwright --add-label "..."` / `--remove-label "..."`.
- **Close**: never manually — the PR's `Closes #N` does it on merge. The exceptions are the issues that have **no merge event of their own**, so no `Closes #N` can ever reach them: a **parent PRD**, closed deliberately at release (see [Linking PRs to issues](#linking-prs-to-issues)), and a **wayfinder ticket**, closed on resolution, with its **map** closed on hand-off (see [Wayfinding operations](#wayfinding-operations)). Never a child slice issue, with one exception: the [shared branch of a wide refactor](#closing-tickets-from-a-shared-refactor-branch).

## When a skill says "publish to the issue tracker"

File it with `.agents/tools/file-issue.py`. See *Create an issue* in [Conventions](#conventions).

## When a skill says "fetch the relevant ticket"

Run `gh issue view <number> -R MarcosACH/tickwright --comments`.

## Creating PRs

When a skill says to open the PR, follow these steps:

1. **Ask the user which base branch the PR should merge into.** Never pick one silently. Wait for the answer, then pass it with `--base <branch>`.
2. Call the Skill tool with "pr" to write the body. Open the PR with `gh pr create`. Put `Closes #<n>` on the first line of the body, and pass `--assignee @me` and `--label review:needed`.
3. Check that the PR is linked to the issue. Then move the issue to `In Review`.

These rules apply to every PR:

- **Assignee**: **every** PR — opened by any workflow skill (e.g. `/improve-codebase-architecture` — see [skill section 4](../../.claude/skills/improve-codebase-architecture/SKILL.md)), by `/tdd`, or by hand for a one-off chore/fix — must set `--assignee @me`. There is no "manual PR" exemption. Same convention as issue creation: the assignee resolves to the GitHub user whose token the `gh` CLI is authenticated as (the project owner running the workflow). Unassigned PRs are treated as drive-by; the review pipeline expects a named owner.
  ```sh
  gh pr create -R MarcosACH/tickwright --assignee @me --title "..." --body "..."
  ```
  For PRs already opened without an assignee, use `gh pr edit <n> -R MarcosACH/tickwright --add-assignee @me`.
- **Linked issue on the project board**: a PR's `Closes #<N>` issue must be on project 2, with Status **In Review** once its PR is open. This includes a one-off `infra` or `bug` issue filed only to back the PR. File it with `file-issue.py` (see **Conventions** → *Create an issue*). If an existing issue is not on the board, add it with `gh project item-add 2 --owner MarcosACH --url <issue-url>`, then set its Status.

## Linking PRs to issues

Every implementation PR must include `Closes #<issue-number>` in its body. The `no-unlinked-prs` hook refuses a `gh pr create` whose body it can read and which carries no closing reference, handing back the `Closes #<N>` line the branch name implies — so `pr-policy`'s check answers at the call rather than as a red run on a PR that already exists ([docs/agents/hooks.md](./hooks.md)). GitHub then:

- Links the PR to the issue (visible from both)
- Auto-closes the issue when the PR merges to the default branch — no manual `gh issue close` needed
- The "Item closed" project automation flips Status to `Done` when the PR merges

Every implementation PR targets **`main`**, and that is load-bearing rather than incidental: GitHub interprets these keywords only against the default branch, and against any other base the keywords are ignored, no PR↔issue link is created at all, and merging affects no issue — while `pr-policy`'s closes-an-issue check still passes, so the ceremony would report green with none of the effect. A PRD is therefore assembled on `main` slice by slice, with its verification carried by a closing `integrate-and-verify` child rather than by an integration branch ([ADR-0050](../adr/0050-trunk-based-delivery-and-prd-level-verification.md)).

Each child PR's `Closes` clause references **its own child slice issue**, never the parent PRD — closing the parent on a child merge would kill the tracking issue while slices are still open. A **parent PRD** is an epic with no merge event of its own: its completion is an *aggregate* condition — every sub-issue Done **and** the release cut — that no `Closes #N` keyword can express. So a PRD is **not** auto-closed; it is closed **deliberately at release**, once every sub-issue is Done, by the maintainer (or a future close-parent automation), commenting the release URL. This is a sanctioned exception to "never close manually". A wayfinder map or ticket is another, because it likewise has no merge event of its own (see [Wayfinding operations](#wayfinding-operations)). What the rule targets is **child slice issues**: those close on their own PR's merge, never by hand, except in the case below. The release-time step and command live in [versioning.md → Parent PRD issues at release](../workflow/versioning.md#parent-prd-issues-at-release).

### Closing tickets from a shared refactor branch

A wide refactor may need a shared integration branch when its batches cannot pass CI alone. It is the only integration branch [ADR-0050](../adr/0050-trunk-based-delivery-and-prd-level-verification.md) allows. GitHub ignores `Closes #N` in a PR that merges into that branch. After the merge, close that PR's issue by hand with `gh issue close <n>`.

## Issue lifecycle for agents

The project board has Status column `Backlog → Todo → In Progress → In Review → Done`. Agents drive these transitions explicitly except for the final `Done`, which is automated on merge.

| Trigger                                | Agent action                                                              |
| -------------------------------------- | ------------------------------------------------------------------------- |
| Issue filed by `to-spec` / `to-tickets` | Status set to `Todo` immediately (skips `Backlog`)                       |
| Item intentionally deferred            | Human drags Status to `Backlog`                                           |
| Picking up an issue                    | Remove `needs-triage` if present; move Status to `In Progress`            |
| Opening the PR (with `Closes #<n>`)    | Move Status to `In Review` — signals the ticket is awaiting review        |
| Reviewer approves and merges PR        | Nothing manual. Issue auto-closes; Status auto-moves to `Done` on close   |

`Backlog` is a human-only hold state. Only issues with Status `Todo` are picked up, so items in `Backlog` are intentionally skipped until promoted. Never manually close the issue. The merged PR does it, except on a [shared refactor branch](#closing-tickets-from-a-shared-refactor-branch).

## PR lifecycle

PR labels are the review state machine.

| Event                           | New state label            |
| ------------------------------- | -------------------------- |
| PR opened                       | `review:needed`            |
| Code review blocks merge        | `review:changes-requested` |
| Fixer addresses review findings | `review:addressed`         |
| Review passes merge gate        | `review:passed`            |

Set exactly one `review:*` label per PR, clearing the others, e.g.:

```sh
gh pr edit <PR> -R MarcosACH/tickwright \
  --add-label review:needed \
  --remove-label review:changes-requested,review:addressed,review:passed
```

Every open PR must have exactly one `review:*` state label; a PR with zero or multiple state labels is a drift bug to fix by hand. **Dependabot PRs are the exception**: the `pr-policy` check skips its `review:*`-label and `Closes #N` gates for `dependabot[bot]` (see `docs/workflow/labels.md` and `.github/workflows/pr-policy.yml`), so a dependency PR needs neither.

Provision required labels (one-shot, idempotent):

```sh
.agents/tools/ensure-labels.sh
```

### Moving Status with `gh`

The Status field on the project needs three IDs (project, field, option). Constants for the project (`https://github.com/users/MarcosACH/projects/2`):

```sh
PROJECT_ID=PVT_kwHOCO3Woc4BcODC
STATUS_FIELD=PVTSSF_lAHOCO3Woc4BcODCzhW4djE

# Status option ids
BACKLOG=2ca48215
TODO=5afbb6d2
IN_PROGRESS=fb92732f
IN_REVIEW=b35df904
DONE=4b33f99e
```

Find the project item id for an issue and update the field. Read the item from the issue, not from
`gh project item-list`. On 2026-09-23 that list missed every item added after 2026-09-18, so it
could not find a new issue (#386).

```sh
ISSUE=92                                    # the issue number
ITEM_ID=$(gh api graphql -F issue="$ISSUE" -f query='
  query($issue: Int!) { repository(owner: "MarcosACH", name: "tickwright") {
    issue(number: $issue) { projectItems(first: 10) { nodes { id project { id } } } } } }' \
  --jq ".data.repository.issue.projectItems.nodes[] | select(.project.id==\"$PROJECT_ID\") | .id")

gh project item-edit \
  --project-id "$PROJECT_ID" \
  --id "$ITEM_ID" \
  --field-id "$STATUS_FIELD" \
  --single-select-option-id "$IN_PROGRESS"
```

If the option ids ever drift (e.g. someone renames a Status option in the GitHub UI), re-discover them with the query below. Then update them here and in `.agents/tools/file-issue.py`:

```sh
gh api graphql -f query='query{node(id:"'"$STATUS_FIELD"'"){... on ProjectV2SingleSelectField{options{id name}}}}'
```

## Wayfinding operations

Used by [`/wayfinder`](../../.claude/skills/wayfinder/SKILL.md) to plan a huge, foggy effort as a **map** issue with **decision-ticket** child issues. These reuse the mechanics above (project board, sub-issue linking, native dependencies, Status transitions) — this section only says how `/wayfinder` composes them. Labels are provisioned by `.agents/tools/ensure-labels.sh` (`wayfinder:map`, `wayfinder:research`, `wayfinder:prototype`, `wayfinder:grill-with-docs`, `wayfinder:task`; canonical in [`labels.md`](../workflow/labels.md)).

- **Map**: a single issue labelled `wayfinder:map`, holding the Destination / Notes / Decisions-so-far / fog body. File it with `file-issue.py --label wayfinder:map` (see *Create an issue* above). It is the canonical artifact; its child tickets hold the detail.
- **Child ticket**: an issue linked to the map as a real **GitHub sub-issue**, carrying one `wayfinder:<type>` label. File it with `file-issue.py --parent <map> --label wayfinder:<type>`. Its body is a single `## Question`.
- **Blocking**: GitHub's **native issue dependency** (`dependencies/blocked_by`, the `issue_id` = blocker **database id** — see *Link a blocker* above). This is what renders the frontier visually in GitHub's UI. `/wayfinder` does **not** use the `blocked` label here (that label is the slice pick-order filter; the wayfinder frontier is computed from dependencies + Status). So do not pass `--blocked-by` for a wayfinder ticket, because it adds that label. Use the REST call.
- **Claim — solo-repo caveat**: assigning a ticket would be the natural claim signal (unassigned = unclaimed), but that can't work here — this repo assigns **every** issue to `@me` at creation (the Assignee convention above), so the assignee never distinguishes claimed from unclaimed. Instead, **claim a wayfinder ticket by moving its Status `Todo → In Progress`** (the *Moving Status with `gh`* recipe above) before any work. Concurrent sessions are rare in a solo repo, so this is a light convention, not a lock.
- **Frontier query**: the map's open child issues whose blockers are all closed and whose Status is still `Todo` (unclaimed); first in map order wins. List the map's sub-issues, drop any with an open `blocked_by`, drop any already `In Progress`:
  ```sh
  gh api repos/MarcosACH/tickwright/issues/<map>/sub_issues --jq '.[] | select(.state=="open") | .number'
  # for each, an open blocker disqualifies it:
  gh api repos/MarcosACH/tickwright/issues/<child>/dependencies/blocked_by --jq '[.[] | select(.state=="open")] | length'
  ```
  (Read each candidate's Status from the issue to skip the `In Progress` ones:
  `gh issue view <child> -R MarcosACH/tickwright --json projectItems --jq '.projectItems[] | select(.title=="Tickwright - Workflow") | .status.name'`.
  The filter keeps the Status from this board only. Do not use `gh project item-list`, which can miss new items. See *Moving Status*.)
- **Resolve**: `gh issue comment <n> --body "<answer>"`, then `gh issue close <n>` (its Status auto-moves to `Done` on close — the same automation as a merged PR), then append a one-line context pointer (gist + link) to the map's Decisions-so-far. A wayfinder ticket closes on **resolution**, not via a PR `Closes #N`; it has no code merge of its own, so this deliberate close is legitimate (it is not a child slice issue — the "never close manually" rule targets those).
- **Land**: when the frontier empties and the map's **Not yet specified** section is empty, the effort's research notes move onto `main` in one docs-only PR and every `blob/<branch>/…` URL in the map body and in the research tickets' resolution comments is repointed at a `main` path. Edit the map body with `gh issue edit <map> --body-file`; correct a resolution comment by **appending** a new comment rather than editing the original, so the record of what was answered when stays intact. Two rules make it safe:
  - **Bodies land verbatim.** A note is dated evidence, not a maintained document. Where later work refined or falsified a claim, add a **supersession header** and leave the body untouched. The header is a short table that names what was confirmed, refined, or falsified, and links the ADR that now owns the answer. Do not restate the ADR's rule unless the summary is accurate.
  - **Land before the branches are the only copy.** An accepted ADR that cites a note on a branch loses its source when that branch is deleted. A reused branch breaks the link with no warning. Nothing checks these links. [#155](https://github.com/MarcosACH/tickwright/issues/155) shows both failures.
- **Close the map**: once the destination's artifact exists and the notes have landed, the map is done — `gh issue comment <map>` then `gh issue close <map> --reason completed` (Status auto-moves to `Done`, as for a ticket). Close it on the **map's own** lifecycle, not the effort's: a map whose destination was a PRD closes when that PRD is filed and sliced, and the PRD then tracks execution on its own (it is the one issue closed deliberately at release — see [`versioning.md`](../workflow/versioning.md)). Leaving an emptied map open is board noise — it advertises a frontier that no longer exists. The closing comment is the part that matters: name where the effort continues — the PRD, the module map, the slice range — because ADRs cite the map for *why* a decision went the way it did, and a reader arriving from one must not dead-end. The map body itself stays untouched; it is the readable record. Like a ticket, a map has no code merge of its own, so this deliberate close is legitimate — the "never close manually" rule targets child slice issues. Worked example: [#107](https://github.com/MarcosACH/tickwright/issues/107).
