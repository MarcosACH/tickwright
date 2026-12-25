---
name: improve-codebase-architecture
description: Scan a codebase for deepening opportunities, present them as a numbered list, then grill through whichever one you pick.
disable-model-invocation: true
---

# Improve Codebase Architecture

Surface architectural friction and propose **deepening opportunities**: refactors that turn shallow modules into deep ones. The aim is testability and AI-navigability.

This command is _informed_ by the project's domain model and built on a shared design vocabulary:

- Call the Skill tool with "codebase-design" for the architecture vocabulary (**module**, **interface**, **depth**, **seam**, **adapter**, **payoff**, **locality**) and its principles (the deletion test, "the interface is the test surface", "one adapter = hypothetical seam, two = real"). Use these terms exactly in every suggestion, and don't drift into "component," "service," "API," or "boundary."
- The domain language in `CONTEXT.md` gives names to good seams; ADRs in `docs/adr/` record decisions this command should not re-litigate.

## Process

### 1. Explore

**Scope before you scan: YAGNI.** Deepening a module pays off by making future changes to it easier, so put extra weight on the parts of the codebase that have recently changed. Decide *where* to look before you look:

- If the user named a direction (a module, a subsystem, a pain point), take it, and skip the inference below.
- Otherwise, walk back a good stretch of the commit history (`git log --oneline`) to find the codebase's hot spots, the files and areas that keep coming up, and let those paths pull your attention first. If the changes are scattered with no clear hot spot, widen the net.

Read the project's domain glossary (`CONTEXT.md`) and any ADRs in the area you're touching first.

Also pull the **open issues** on the tracker (`gh issue list --state open`, then `gh issue view <N>` for anything on-topic). The backlog is design context, not noise: a "deepening" that a planned slice already owns is not a finding — it's duplicate work, and the deferred stubs it touches are deliberate, not friction. Keep the on-topic issues in hand so you can validate every candidate against them in step 2.

Then spawn a sub-agent with a fresh context window to walk the codebase. Don't follow rigid heuristics; explore organically and note where you experience friction:

- Where does understanding one concept require bouncing between many small modules?
- Where are modules **shallow**, with an interface nearly as complex as the implementation?
- Where have pure functions been extracted just for testability, but the real bugs hide in how they're called (no **locality**)?
- Where do tightly-coupled modules leak across their seams?
- Which parts of the codebase are untested, or hard to test through their current interface?

Apply the **deletion test** to anything you suspect is shallow: would deleting it concentrate complexity, or just move it? A "yes, concentrates" is the signal you want.

### 1b. Verify every lead against the code

**A subagent's report is a lead, not a finding.** It returns *characterizations* — "N duplicated call sites", "a shallow wrapper", "public only for tests" — and a characterization is a claim about code, not evidence of it. Open the files it cites and read them before a lead becomes a candidate. **A count is not a reading**: N call sites that each vary the thing under test are N specifications, not N duplications, and only opening them tells you which.

Present only what you read yourself, and cite the lines you opened — not the lines you were told about. A lead that dissolves on inspection is this step working; presenting it would have been the skill failing.

Do not look for a confidence signal to trigger this check. A false lead arrives specific, plausible, and correctly `file:line`-cited — indistinguishable from a true one until you open the file. That is why this is a step and not a disposition.

Three questions retire most bad leads:

- **Does the friction survive reading?** Read every site the lead rests on, not a sample.
- **Does the deletion test hold?** For any lead that calls a module shallow, imagine deleting it: would complexity concentrate, or just move? A "yes, concentrates" is the signal you want; "just moves it" retires the lead.
- **Would the implied fix break something the repo enforces?** Check it against the ADRs and the mechanical gates (`lint-imports` contracts, CI checks) before it reaches the list. A "deepening" that inverts an enforced dependency direction is not a candidate.

### 2. Present candidates

Present a numbered list of deepening opportunities in the session. For each candidate:

- **Files**: which files/modules are involved
- **Problem**: why the current architecture is causing friction
- **Solution**: plain English description of what would change
- **Benefits**: explained in terms of locality and payoff, and how tests would improve
- **Recommendation strength**: one of `Strong`, `Worth exploring`, `Speculative`
- **Issue check** — the candidate's standing against the open issues (see below)

End the list with a **Top recommendation**: which candidate you'd tackle first and why.

**Validate every candidate against the open issues before presenting it.** This gates a candidate's **novelty**; step 1b gates its **truth**. Both are required and neither substitutes for the other — a false finding is exactly as novel as a true one, so a clean "No collision" says nothing about whether the friction is real. For each, cite the relevant issue number(s) and give one verdict:

- **No collision** — no open issue owns or overlaps it. Surface it as new work.
- **Collides with #N** — a planned slice already builds this. Drop it; it is that issue's work, not a finding. Only keep it if the friction is bad enough that #N's stated approach should change — mark that clearly and say why, same discipline as the ADR-conflict rule below.
- **Adjacent to #N** — no issue owns the extraction, but a planned slice will grow or exercise the same code. Surface it, but flag the **timing** question: pre-factor now, or fold it into #N when that slice brings the justifying complexity into view? Apply the deletion test against *present* complexity — if the two-plus instances that justify the deepening only arrive with #N, the honest recommendation is usually to defer.

**Use CONTEXT.md vocabulary for the domain, and the `codebase-design` skill's vocabulary for the architecture.** If `CONTEXT.md` defines "Order," talk about "the Order intake module," not "the FooBarHandler," and not "the Order service."

**ADR conflicts**: if a candidate contradicts an existing ADR, only surface it when the friction is real enough to warrant revisiting the ADR. Mark it clearly (e.g. _"contradicts ADR-0007, but worth reopening because…"_). Don't list every theoretical refactor an ADR forbids.

Do NOT propose interfaces yet. Ask the user: "Which of these would you like to explore?"

### 3. Grilling loop

Once the user picks a candidate, call the Skill tool twice, for "grill-with-docs" and "domain-modeling". Walk the decision tree with them: constraints, dependencies, the shape of the deepened module, what sits behind the seam, what tests survive.

Side effects happen inline as decisions crystallize:

- **Naming a deepened module after a concept not in `CONTEXT.md`?** Add the term to `CONTEXT.md`. Create the file lazily if it doesn't exist.
- **Sharpening a fuzzy term during the conversation?** Update `CONTEXT.md` right there.
- **User rejects the candidate with a load-bearing reason?** Offer an ADR, framed as: _"Want me to record this as an ADR so future architecture reviews don't re-suggest it?"_ Only offer when the reason would actually be needed by a future explorer to avoid re-suggesting the same thing; skip ephemeral reasons ("not worth it right now") and self-evident ones.
- **Want to explore alternative interfaces for the deepened module?** Call the Skill tool with "codebase-design" and use its design-it-twice parallel sub-agent pattern.

### 4. Open the PR

When the review is settled and the branch is pushed, open the PR as the last step. If the branch already has a PR, for example from `/tdd`, do not open another one.

1. **Ask the user which base branch the PR should merge into.** Never pick one silently. Wait for the answer, then pass it with `--base <branch>`.
2. Call the Skill tool with "pr" to write the body. Open the PR with `gh pr create`, `Closes #<n>` on the first line of the body, `--assignee @me` and `--label ralph:needs-review`. See [docs/agents/issue-tracker.md](../../../docs/agents/issue-tracker.md) for the conventions.
3. Check that the PR is linked to the issue, then move the issue to `In Review`.
