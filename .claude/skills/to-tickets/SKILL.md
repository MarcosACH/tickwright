---
name: to-tickets
description: Break a plan, spec, or the current conversation into a set of tracer-bullet tickets, each declaring its blocking edges, published as GitHub issues with native blocking links.
disable-model-invocation: true
---

# To Tickets

Break a plan, spec, or conversation into a set of **tickets**: tracer-bullet vertical slices, each declaring the tickets that **block** it.

The issue tracker is GitHub. Its conventions are in `docs/agents/issue-tracker.md`.

## Process

### 1. Gather context

Work from whatever is already in the conversation context. If the user passes a reference (a spec path, an issue number or URL) as an argument, fetch it and read its full body and comments.

Find the module map in `docs/module-maps/` whose `## Source` section names this PRD. Read it and use its module names exactly. If no map matches, tell the user before you draft slices.

### 2. Explore the codebase (optional)

If you have not already explored the codebase, do so to understand the current state of the code. Ticket titles and descriptions should use the project's domain glossary vocabulary, and respect ADRs in the area you're touching.

Look for opportunities to prefactor the code to make the implementation easier. "Make the change easy, then make the easy change."

### 3. Draft vertical slices

Break the work into **tracer bullet** tickets.

<vertical-slice-rules>

- Each slice cuts a narrow but COMPLETE path through every layer it touches (feed, strategy, exchange, engine, tests): vertical, NOT a horizontal slice of one layer
- A completed slice is demoable or verifiable on its own
- Each slice is sized to fit in a single fresh context window
- Any prefactoring should be done first

</vertical-slice-rules>

Give each ticket its **blocking edges**: the other tickets that must complete before it can start. A ticket with no blockers can start immediately.

**Every PRD ends with an `integrate-and-verify` ticket.** All its sibling tickets block it. Its acceptance criteria are the cross-slice scenarios that no single slice can assert. See [ADR-0050](../../../docs/adr/0050-trunk-based-delivery-and-prd-level-verification.md).

**Wide refactors are the exception to vertical slicing.** A **wide refactor** is one mechanical change (rename a column, retype a shared symbol) whose **blast radius** fans across the whole codebase, so a single edit breaks thousands of call sites at once and no vertical slice can land green. Don't force it into a tracer bullet; sequence it as **expand–contract**. First expand: add the new form beside the old so nothing breaks. Then migrate the call sites over in batches sized by blast radius (per package, per directory), each batch its own ticket blocked by the expand, keeping CI green batch to batch because the old form still exists. Finally contract: delete the old form once no caller remains, in a ticket blocked by every migrate batch. When even the batches can't stay green alone, keep the sequence but let them share an integration branch that all block a final integrate-and-verify ticket; green is promised only there.

GitHub does not close an issue when its PR merges into that shared branch. Those tickets must be closed by hand after the merge. Say so in each ticket body. This is the only integration branch [ADR-0050](../../../docs/adr/0050-trunk-based-delivery-and-prd-level-verification.md) allows.

### 4. Quiz the user

Present the proposed breakdown as a numbered list. For each ticket, show:

- **Title**: short descriptive name
- **Blocked by**: which other tickets (if any) must complete first
- **What it delivers**: the end-to-end behaviour this ticket makes work
- **Needs a human**: yes or no. Say yes when the ticket needs a human decision, review or action. Prefer tickets an agent can finish alone

Ask the user:

- Does the granularity feel right? (too coarse / too fine)
- Are the blocking edges correct: does each ticket only depend on tickets that genuinely gate it?
- Should any tickets be merged or split further?
- Are the right tickets marked as needing a human?

Iterate until the user approves the breakdown.

### 5. Publish the tickets to GitHub

Publish one issue per approved ticket in dependency order (blockers first) so each ticket's blocking edges can reference real identifiers. If the source was an existing issue, make each ticket its sub-issue.

Label each ticket by who can do it:

- **An agent can finish it alone**: one priority label (`tracer` by default).
- **It needs a human**: `needs-human-validation` if a human must check it before an agent starts, or `ready-for-human` if a human must do the work. Do not add a priority label, because an agent reads that as ready to pick up.

Follow `docs/agents/issue-tracker.md` for the other metadata, the project board, and sub-issue links. Use the template below for the body.

**You must set every blocking edge with GitHub's own blocking link.** Text in the issue body does not block anything. Follow *Link a blocker* in `docs/agents/issue-tracker.md`, which also covers the `blocked` label. Publishing is not done until you have read the links back from GitHub for every blocked ticket and they match the approved breakdown.

Work the **frontier**: any ticket whose blockers are all done. For a purely linear chain that means top to bottom.

Do NOT close or modify any parent issue.

<issue-template>

## Parent (optional)

The parent issue's title followed by its reference on the tracker.

## Architecture anchor

The path of the module map from step 1, such as `docs/module-maps/<slug>.md`. Read it before you start. Leave this section out only if no map matched.

## What to build

The end-to-end behaviour this ticket makes work, from the user's perspective, not layer-by-layer implementation.

## Acceptance criteria

- [ ] Criterion 1
- [ ] Criterion 2

</issue-template>

Avoid specific file paths or code snippets: they go stale fast. The module map path is fine. Exception: if a prototype produced a snippet that encodes a decision more precisely than prose can (state machine, reducer, schema, type shape), inline it and note briefly that it came from a prototype. Trim to the decision-rich parts, not a working demo, just the important bits.
