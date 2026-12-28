# Standards

What the Standards check covers.

## Read these first

1. [`docs/agents/invariants.md`](../../../docs/agents/invariants.md). Walk every entry against the
   diff. A regression is BLOCKING. Cite the entry's ADR.
2. The ADRs that cover the touched modules. Read them with `.agents/tools/doc-slice`. A diff that breaks an ADR's
   decision is BLOCKING. Cite the ADR.
3. `CLAUDE.md`: the rules, and "How to write" for every new line of prose, comment or docstring.
4. [smells.md](smells.md).

Then walk the diff one module at a time against the list below. Do the smell check across all modules
at once.

## Docs

Past reviews found more problems here than in any other category. Check docs-only diffs too.

- If the diff makes a doc wrong, the same PR fixes that doc. Search for every copy of the old claim in
  `CLAUDE.md`, `GLOSSARY.md`, `docs/`, `.claude/skills/`, `tests/`, docstrings, comments and CI
  workflows. A copy can be split across two lines.
- A stale doc is WARN. A contradicted canonical source, like an ADR or `issue-tracker.md`, is BLOCKING.
- A claim in a comment, a docstring or the PR body must be true of the code. Check it.

## Comments and docstrings

These rules bind new and changed text. Do not flag old text that the diff leaves alone.

- Comment only what the code cannot say: a reason, a danger, a unit, or an exchange quirk.
- A docstring opens with one line of about 15 words. Then it gives only what a caller needs: what
  comes back, when it fails, and what `None` means.
- Safety rules stay, such as write order and crash behavior. Shortening a comment never removes one.
- A design argument goes in the ADR. The code keeps one short reason and the ADR number. A reason
  that no ADR holds stays in the code.
- History goes in git. Leave out "used to" and "a later slice will".
- State each fact once, next to the code that owns it.
- Leave out counts of callers, members or tables. They go out of date.
- A change to the code updates its comments in the same PR.
- If a comment is longer than its code, simplify the code or shorten the comment. Safety rules are
  the exception.

## Errors

- No `except Exception` and no `pass`-only `except`, unless a comment says why. It is acceptable at a
  process boundary, and it must log with `exc_info=True`. BLOCKING on order, request and IO paths.
- No `assert` for runtime checks in `src`. Python removes it under `-O`. Raise a typed exception.
- An error at a boundary names the bad value, when that value is safe to log.

## Typing

- Public functions have full type hints. Mypy does not enforce this here.
- `Any`, a bare `dict` and `# type: ignore` each need a reason. So does `# noqa`, plus its rule code.

## Async and shared state

- No blocking IO or long CPU loop on the event loop. BLOCKING on an engine path.
- Every task has an owner that awaits or cancels it. Check what happens on stop and on cancel.
- State shared between tasks stays correct if another task runs at any `await`. Do not hold a lock
  across a slow `await`.
- A session or connection has one clear owner that closes it.
- Every wait on the outside world has a limit that this repo chose.
- Engine code takes time from the injected `Clock`. It never calls `time.time()` or `asyncio.sleep`
  directly (ADR-0005).

## Money and performance

- Prices, sizes and notionals are `Decimal` from end to end (ADR-0029). A `float` is BLOCKING.
- No network call per item in a loop when a batch or a cache works.

## API

- Each package has a narrow `__all__`. Other packages import from it, not from a private helper. No
  star imports.
- A constructor with more than 3 parameters, or any optional one, takes them by keyword only.
- Exchange SDK types stay inside the venue adapter. Public functions return our own types.
- Public dataclasses are `frozen=True` unless mutation is intended.

## Tests

- New behavior has a test through the public interface. Include the failure path, not only success.
- Mock only at process boundaries. For the exchange, mock the SDK client, never our own adapter.
  Prefer the paper exchange when it covers the same seam.
- `pytest.raises` checks the type, and the message when callers rely on it.
- Use one parametrized test instead of near copies.
- Tests move time with `ManualClock`. They never sleep and never patch time (ADR-0005).

## Security

- No secret in a log, an error or a commit.
- No user input in `shell=True`. SQL uses parameters, never an f-string. External APIs use HTTPS.

## Smells

- A smell is a judgement call, so it is never BLOCKING. Use WARN when it makes a likely next change
  risky or harder. Use NIT for the rest.
- A documented repo rule wins over the smell list.
- Flag only smells this diff adds or makes worse. `/tdd` cleans up after each cycle, so look first for
  smells that build up across commits, like the same logic added twice.
- Use `Category: smell`. Name the smell in the title and cite every place it appears.
- If the code also has a bug or breaks a rule, report that under its own category and severity.
