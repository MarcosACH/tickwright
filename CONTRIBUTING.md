# Contributing to Tickwright

Tickwright is a trading engine that can move real money. Correctness comes first. Keep changes
small, tested, and easy to read.

Before you start, read [`GLOSSARY.md`](GLOSSARY.md) for the vocabulary and skim
[`docs/adr/`](docs/adr/) for the decisions already made.

## Setup

Python 3.13, managed with [uv](https://github.com/astral-sh/uv). Dependencies live in the project
`.venv`. Never install them globally. Tickwright also supports 3.14, and CI runs the suite on both.
Develop on 3.13, the lowest supported version, so you never use a newer language feature by mistake.

```bash
uv venv && uv sync
git config core.hooksPath .githooks   # once per clone
```

The git hooks run ruff on commit and mypy on push. They are a convenience. CI is the gate.

If you use Claude Code, `.claude/hooks/` enforces the rules in [`CLAUDE.md`](CLAUDE.md) at each
tool call. How they work is in [`docs/agents/hooks.md`](docs/agents/hooks.md).

## Checks

| Check | Command |
| ----- | ------- |
| Tests | `uv run pytest -v` |
| Lint | `uv run ruff check .` |
| Format | `uv run ruff format .` |
| Types | `uv run mypy` (no `.`, it would skip `.claude/hooks`) |
| Imports | `uv run lint-imports` (dependency direction, ADR-0032) |

CI runs all five and fails under 90% coverage.

## Test tiers

The default run is hermetic. It uses the paper exchange, the in-memory bus, SQLite, and an
in-process fake Kafka broker. It needs no service, no API key, and no `.env`.

Every test has a 60 second timeout (`pytest-timeout`). A test that hangs prints every stack and
ends the run. It never runs on for hours. A test that needs longer sets
`@pytest.mark.timeout(<seconds>)`, as the `live` tests do.

Two markers reach real infrastructure. Both skip themselves when it is not configured.

- `postgres` runs the `PostgresStore` contract against a real server. Start one with
  `docker compose up -d postgres`, then run
  `STORE_POSTGRES_DSN=postgresql://tickwright:tickwright@localhost:5432/tickwright uv run pytest -m postgres`.
  CI runs this tier.
- `live` places real orders on Hyperliquid testnet. It needs `TICKWRIGHT_LIVE_TESTNET=1` and a
  funded key in `TICKWRIGHT_HYPERLIQUID__SIGNING_KEY`. Run it with
  `TICKWRIGHT_LIVE_TESTNET=1 uv run pytest -m live`. CI runs it weekly, never on a PR.

The container image has its own check. `.github/scripts/image-smoke.sh IMAGE` runs
`compose.example.yaml` with that image and expects a fill, a kill switch trip on `USR1`, and exit
`0`. It then stops a second boot at once and expects no Docker kill. It needs Docker but no key. It
refuses to run while `.env.secrets` exists, because the compose would load it. The `image`
workflow runs it on every PR, for `amd64` and `arm64`, before anything is published.

To try the real Kafka bus, run the app rather than the tests: `docker compose up -d kafka`, then
`TICKWRIGHT_BUS=kafka uv run tickwright`. [`.env.example`](.env.example) lists every variable.

Skill evals in [`evals/`](evals/README.md) test the agent skills, not the engine. You only need
them when you change a skill.

## How we work

- **Spec first.** Requirements are written down before code. Decisions go in an ADR.
- **Test first.** Write a failing test, make it pass, then refactor if the new code needs it. One
  behavior at a time.
- **Mock at process boundaries only.** HTTP, WebSocket, the Kafka client, the clock, randomness.
  Databases and the file system are rare exceptions. Prefer `SQLiteStore` and `tmp_path`.
  Never mock our own classes.
- **Stay hermetic.** A test must not depend on a developer `.env` or an exported `TICKWRIGHT_*`
  variable. Build `AppConfig` directly, never `AppSettings`.
- **Vertical slices.** A change crosses every layer it touches in one PR.
- **Docs stay in sync.** If a change makes another file wrong, fix it in the same PR.
- **Closed lists get a coverage test.** The seams, the config backends, and the event catalog are
  fixed lists. Each has a test that every member is exercised. The rule and the list of tests
  are in [`docs/agents/invariants.md`](docs/agents/invariants.md).

## Branches, commits, and PRs

- Every change starts as a GitHub issue. Work on `<type>/issue-<N>-<short-name>`, for example
  `fix/issue-346-keep-resting-orders`. The type is one of the commit types below. The short name is
  a few lowercase words joined by hyphens. This follows
  [Conventional Branch](https://conventionalbranch.org/), plus our extra types `docs`, `refactor`,
  `test`, and `ci`.
- Commits follow [Conventional Commits](https://www.conventionalcommits.org/):
  `type(scope): subject`, with type one of `feat`, `fix`, `docs`, `refactor`, `test`, `chore`,
  `ci`. One logical change per commit.
- One PR per issue, targeting `main`, with `Closes #<N>` in the body. Merging closes the issue.
  Never close it by hand. The one exception is a
  [shared refactor branch](docs/agents/issue-tracker.md#closing-tickets-from-a-shared-refactor-branch).
- Open with the problem, then the solution. Keep the diff focused.
  The full body shape is in [`.claude/skills/pr/SKILL.md`](.claude/skills/pr/SKILL.md).

## Code style

Line length 100. Ruff formatter, double quotes. Ruff rules `E, W, F, I, B, C4, UP`. Mypy with
`check_untyped_defs`. Comments say why, not what.

## License

By contributing, you agree that your contributions are licensed under
[Apache-2.0](LICENSE).
