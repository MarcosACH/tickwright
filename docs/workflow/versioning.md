# Versioning, Tags & Releases

Canonical policy for how Tickwright is versioned, tagged, and released. Follow it for every release, human or agent.

We use [Semantic Versioning 2.0.0](https://semver.org/) (`MAJOR.MINOR.PATCH`). Versioning is **static**: the version lives in `pyproject.toml` and the git tag mirrors it by hand. There is no version-derivation tooling (`hatch-vcs` was considered and deliberately deferred — see [Static versioning, not VCS-derived](#static-versioning-not-vcs-derived)).

## When to propose a release — and who decides

A release is a **deliberate, maintainer-approved cut**, never automatic and never self-authorized by an agent. Two duties follow:

- **Propose proactively.** Whenever work reaches a coherent, shippable milestone — a PRD delivered, a meaningful feature set landed, an important fix merged — surface it: recommend the version number *with its SemVer rationale* (why patch vs. minor vs. major, per the rules below) and the scope it covers. Don't let releasable work sit untagged, and don't tag without proposing.
- **Get sign-off before tagging.** The version *number* is an outward-facing promise (a `MINOR` may signal a breaking `0.x` change; a `MAJOR` or the `0.x → 1.0.0` step is a stability commitment). That call is the maintainer's — propose and wait for approval; do not cut the tag or Release on your own judgment.

## The public API this versions

SemVer is a promise about a *public API*. For Tickwright that surface is:

- the **seam Protocols** a user implements or swaps — `Strategy`, `MarketFeed`, `Exchange`, `EventBus`, `Store`, `Clock`, `PreTradeGuard`, fill models (ADR-0032);
- the **config contract** — `AppConfig` / the `TICKWRIGHT_*` environment variables (`.env.example` is canonical);
- the **CLI** — `tickwright` / `python -m tickwright`.

Internal engine mechanics (saga internals, reconciler scheduling, private modules) are **not** part of the versioned contract; changing them is not a breaking change.

## Current phase: `0.x` (initial development)

The project is at major version zero. Per SemVer, `0.y.z` means **the public API is not yet declared stable — anything MAY change**. Concretely, while on `0.x`:

- **`0.MINOR.0`** (`0.2.0`, `0.3.0`, …) — any feature work or a change that *may* break the seam/config/CLI contract. Minor is the "might-break" lane in `0.x`; no ceremony beyond release notes.
- **`0.y.PATCH`** (`0.1.1`, …) — bug fixes with no contract change.

`0.1.0` is the first release: the complete v1 core-engine scope of PRD #9.

### Reaching `1.0.0`

Cut `1.0.0` only when the seam/config/CLI contract is one **users can depend on** — for Tickwright, when it is confirmed ready for real-money use and any changes that confirmation demands have landed. `1.0.0` is a stability *promise*; do not make it before you can keep it.

### After `1.0.0`

Versions only ever move **forward** — you can never return to `0.x`. Instability is then expressed precisely, not by a low major:

- **breaking** change to the public API → **`MAJOR`** bump (`2.0.0`). Known future scope — backtesting, fees/margin, multi-venue-in-process — is breaking-by-nature and lands as a new major.
- backward-compatible **feature** → **`MINOR`** (`1.1.0`).
- backward-compatible **fix** → **`PATCH`** (`1.0.1`).
- need to ship a not-yet-stable build → **pre-release tag** (`1.1.0-rc.1`), which sorts *below* the final `1.1.0`.

## Static versioning, not VCS-derived

`pyproject.toml`'s `version` is the **source of truth** — it is what `uv build` / `hatchling` stamp into wheel and sdist filenames and metadata, what a consumer's `tickwright>=…` resolves against, and what `importlib.metadata.version("tickwright")` returns once installed. The package's runtime `tickwright.__version__` is *derived* from that installed metadata (`src/tickwright/__init__.py` calls `importlib.metadata.version("tickwright")`, falling back to `"0.0.0+unknown"` in an uninstalled raw checkout), so there is no second hardcoded string to bump — `pyproject.toml` is the only in-repo copy (issue #97). **The git tag and `pyproject.toml` are two independent records kept in sync by hand.** Tagging does not read or change `pyproject.toml`; `pyproject.toml` does not know a tag exists. If they drift, built artifacts are mislabeled — a real bug, not cosmetic.

Consequence for the procedure below: **bump the file first, then tag the commit that carries the bump.** (`0.1.0` needed no bump — the scaffold already declared it — so its release was tag-only.)

> **Deferred: VCS-derived versioning.** `hatch-vcs` would make the git tag the single source of truth (version computed at build time, removed from `pyproject.toml`), eliminating drift and the manual bump. It is **not** adopted while the repo publishes no Python artifacts; revisit when a PyPI or automated-wheel publish step is added — that is when manual bumps and drift become real friction. Its one gotcha: builds need full git history (`actions/checkout` with `fetch-depth: 0`).
>
> The container image is published, but it does not change this. The `image` workflow tags it from the git tag. It stops before publishing if the tag does not match `pyproject.toml`. So a drift fails the publish instead of mislabeling the image.

## Release procedure

A tag and a GitHub Release are metadata pointing at an existing commit, **not** a commit to `main` — so the **tag itself** needs no PR and does not touch the PR-only / `Closes #N` branch protection (the `## History` entry it must capture still rides a PR — see step 1). A release that *does* bump `pyproject.toml` ships that bump as a normal PR first, then tags the merge commit.

1. **(If the number changes)** Bump `version` in `pyproject.toml` in a PR against its own chore issue, **and add this release's [`## History`](#history) entry in the same PR** — so the tag lands on a commit that documents its own release. Merge it. Write the *intended* cut date (this repo tags right after the merge, so it is reliable) and keep the entry to facts known now — scope, SemVer rationale — referencing the driving issue, not the bump PR's own not-yet-assigned number. Skip the bump if the target version already matches; a **tag-only release** (no bump PR, as `0.1.0` shipped) instead adds its History entry in a small *pre-tag* docs PR, since the entry must live in the tagged commit.
2. **Confirm `main` is in sync** with the remote, **and that both gates are green on the commit you are about to tag** — the `ci` check on that sha, and a `ci-live` run against it (dispatch one with `gh workflow run ci-live.yml`; its weekly cron may predate the commit). `ci` proves every hermetic path including the `PostgresStore` contract; `ci-live` is the only thing that has touched the real venue. A release is the aggregate checkpoint where a PRD is asserted as delivered rather than any one slice ([ADR-0050](../adr/0050-trunk-based-delivery-and-prd-level-verification.md)), so it is the right and last place to demand both. Then tag `main`'s HEAD — never an earlier "last feature" commit, which would omit merged work:
   ```bash
   git fetch origin main
   git tag -a vX.Y.Z <main-HEAD-sha> -m "Tickwright vX.Y.Z — <one-line scope>"
   git push origin vX.Y.Z
   ```
   Use an **annotated** tag (`-a`) — it carries tagger/date/message and is what Releases and `git describe` expect. Tag names are `v`-prefixed (`v0.1.0`).

   The tag push also runs the `image` workflow, which publishes the container image as `vX.Y.Z`. Check that run is green before you cut the Release.
3. **Cut the GitHub Release** from that tag, notes summarizing the delivered scope and linking the driving PRD/issues:
   ```bash
   gh release create vX.Y.Z --title "vX.Y.Z — <scope>" --notes-file <notes.md> --latest
   ```
4. **Close the parent PRD** (see next section).

> **Tag creation is ruleset-restricted.** A repository ruleset restricts creating refs under `refs/tags/*`; the maintainer with bypass rights pushes the tag (the push reports a bypassed restriction — expected, not an error).

## Parent PRD issues at release

Child vertical-slice issues auto-close on PR merge (`Closes #N`) — never close them by hand. The one exception is a [shared refactor branch](../agents/issue-tracker.md#closing-tickets-from-a-shared-refactor-branch). By this point the PRD's closing `integrate-and-verify` slice has merged too: it is the child that asserts the assembled whole, and a PRD is not delivered while it is open (ADR-0050). A **parent PRD**, by contrast, has no merge event of its own, so no `Closes #N` can close it (the rule and its rationale live in [issue-tracker.md → Linking PRs to issues](../agents/issue-tracker.md#linking-prs-to-issues)). At release, once all sub-issues are closed, **close the PRD deliberately**, commenting with the release URL — the release-time exception to "never close issues manually", applying only to parent PRDs. It is not the repo's only deliberate close: a wayfinder ticket likewise has no merge event of its own and closes on resolution, its map on hand-off (see [issue-tracker.md → Wayfinding operations](../agents/issue-tracker.md#wayfinding-operations)).

```bash
gh issue close <PRD#> --comment "Delivered in vX.Y.Z: <release-url>. All sub-issues complete."
```

> **Deferred: close-parent automation.** A tiny GitHub Actions job on the `issues: closed` event — "if the closed issue is a sub-issue and all its siblings are now closed, close the parent, commenting the release URL" — would remove the one manual step. It is **not** adopted yet: it needs the release URL threaded in (the parent closes at *release*, not on the last child's close), so the trigger is really "release cut", not "last child closed". Revisit if forgotten PRD-closes become real friction; until then the deliberate `gh issue close` above is the sanctioned path.

## History

- **v0.1.0** (2026-07-13) — first release; full v1 core-engine scope of PRD #9. Tag-only (scaffold already declared `0.1.0`).
- **v0.2.0** (2026-07-21) — hardening release; the `AppConfig` config-contract split (#71) sets the MINOR floor, alongside git-hook fixes, test-hermeticity gating, workflow docs, and dependency bumps. First bump-PR release (#96 moved `pyproject.toml` `0.1.0` → `0.2.0`), in contrast to `v0.1.0`'s tag-only cut.
- **v0.3.0** (2026-09-18). Trade economics and the live Hyperliquid exchange path. PRD #168 sets
  the MINOR floor: fees, funding, margin, mark price, the ledger, and reconcile heals. The seams
  grew (`Exchange` start/stop, `MarketFeed` owes a mark, the `Portfolio` read API, `Store` ledger
  members) and 15 `TICKWRIGHT_*` variables were added. Also the agent hooks and the
  `/verify-tickwright` skill. Bump PR backed by #371.
- **v0.4.0** (2026-09-27). Pre-trade limits. PRD #377 sets the MINOR floor. The real guard gains
  four optional caps: order size, order value, position, and order rate. They are off unless set,
  through the new `TICKWRIGHT_LIMITS` variable. `PreTradeGuard.check` now takes a
  `PreTradeReading`, so a custom guard must change. Boot now refuses a non-positive reconcile band
  mark max age (#389). Fixes: the Hyperliquid socket reconnects again (#393). An isolated position
  no longer raises a false margin divergence (#402). Bump PR backed by #406.
- **v0.5.0** (2026-10-17). Safe exit on real money. PRD #457 sets the MINOR floor. A strategy can
  send reduce-only orders and a `CancelAllSignal`. The operator gets `tickwright cancel-all` and
  `tickwright flatten`, run with the engine stopped. An exit run refuses a store no engine has
  used, unless you pass `--new-store`. The seams grew: `Exchange.cancel` takes a list, `Exchange`
  gains two reads, `MarketFeed` gains `add_symbols`, and `Store` gains a lock and a seq record. A
  running engine now holds an exclusive store lock. Config now refuses `__operator__` and
  `__unattributed__` as a strategy id. A Hyperliquid MARKET order is now capped by the mark too
  (#467). Fixes: Kafka seq reuse after a restart (#442) and the Postgres network hang (#498). The
  engine no longer crashes on a market order before the first mark (#509) or a LIMIT with no
  price (#513). A live position no longer reads a made-up liquidation price at boot (#515). Live
  isolated margin now reads right after an open, an add, a shared symbol, and a restart (#516,
  #518, #520, #522). Paper keeps its resting orders across a restart (#484). Bump PR backed by
  #527.
- **v0.6.0** (2026-10-24). Ready for an unattended testnet soak. PRDs #529 and #553 set the MINOR
  floor. A user strategy lives in its own repo and loads by `module:Class` import path. Each
  `TICKWRIGHT_STRATEGIES` entry now has `strategy`, `symbols`, and `settings`, so every existing
  config must change. A strategy constructor takes `emitter`, `portfolio`, and `settings`. The
  seams grew: `Strategy` gains `wake_interval_seconds` and `on_wake`, and `Portfolio` gains
  `open_orders`. The engine wakes a strategy on a clock grid, even when ticks stop. A boot
  refusal now exits `2`. A container image is published on every merge and every release.
  Python 3.14 can install Tickwright (#536). Fixes: old wake-ups, order intents, fills, funding
  and marks are handled right after a Kafka restart (#561, #563, #565). Bump PR backed by
  #570.
- **v0.6.1** (2026-10-25). Fixes found on day 1 of the testnet soak. PATCH, because no seam,
  `TICKWRIGHT_*` variable, or CLI behavior changed. The account reconcile no longer counts a
  venue-first fill twice (#574). A short fill read after a Hyperliquid placement is read again,
  so a market fill no longer waits for the open-order cycle (#575). A leaked socket now fails the
  test run (#572). Bump PR backed by #578.
- **v0.7.0** (2026-10-28). Fixes for ledger cash heals found in the testnet soak. MINOR, because
  the `Exchange` seam changed. `VenueAccountState` has a new required `cash_quantum` field, so an
  exchange adapter must now set it (#580). The cash check now reads each position's cost basis as
  signed `notional` minus `unrealized_pnl`. So an adapter must report both exactly as the venue
  does (#582). No `TICKWRIGHT_*` variable or CLI behavior changed.
  The reconcile no longer heals cash over a gap smaller than one USDC unit (#580). It compares
  net cash, so it no longer heals after a partial close on Hyperliquid (#582). msgpack is bumped
  so the dependency audit passes (#583). Bump PR backed by #587.
- **v0.8.0** (2026-11-08). Fixes from the testnet soak rehearsal. MINOR, because the CLI, the
  `Exchange` seam and the `MarketFeed` seam changed. The `tickwright` command now starts in
  `tickwright/__main__.py`. So `python -m tickwright.app` no longer starts an engine (#615).
  `OrderRefusal` gains `PRICE_BAND`. An adapter may now publish an `OrderRefusedReport` for an
  order it also reports `REJECTED` (#619). A stop during the connect now cancels
  `MarketFeed.start`, so a feed must let that cancellation through (#604). No `TICKWRIGHT_*`
  variable changed. A `SIGTERM` during boot now stops the
  engine with no order after it, and the image runs `tini` as PID 1 (#604). A stop during a
  venue outage at boot ends the boot at once (#614). A `SIGUSR1` or `SIGUSR2` during boot is
  held, then acted on before any order (#615). A clean stop logs `engine.stopped` (#605). A
  Hyperliquid reject logs the price sent, the last trade and the mark (#601). Flatten waits out
  oracle rejects for up to 5 minutes (#619). The README warns that a custom entrypoint drops
  `tini` (#625). Runtime bumps: `aiokafka` 0.15.0 and `websockets` 17.4. Bump PR backed by
  #626.
- **v0.8.1** (2026-11-11). Fixes from the testnet soak. PATCH, because no seam,
  `TICKWRIGHT_*` variable, or CLI command changed. Hyperliquid now ends an IOC order it fills
  only in part, so the strategy no longer stalls (#629). A Hyperliquid IOC order that matches
  nothing now ends `CANCELLED`, not `REJECTED`, the same as paper (#632). A shared test now fails
  when two venues end the same order differently (#632). Flatten logs a wait for a verdict. It
  waits at least 5 minutes for one. Then it gives up after 3 more passes and ends `stopped`, so
  it no longer waits forever (#630). A hung `ci` job stops after 30 minutes, and an `image` job after 15 (#634). Bump PR
  backed by #637.
- **v0.8.2** (2026-11-13). Fixes from the testnet soak. PATCH, because no `TICKWRIGHT_*`
  variable or CLI command changed. `OrderRef` gains an optional `listed_oid`. An adapter for a
  venue that keeps one order per cloid does not have to change. One for a venue that can keep
  several must read `listed_oid` in `fetch_order` (#652). The engine warns at
  boot when the kill switch is still tripped (#639). It no longer fails an order while its place
  request is still open (#640). It cancels an order the venue accepts after its saga failed
  (#642). It cancels our stray when two orders rest under one cloid (#652). The verify report
  shows what the open-order pass did (#654). Bump PR backed by #658.
- **v0.8.3** (2026-11-16). Fixes from the testnet soak. PATCH, because no seam,
  `TICKWRIGHT_*` variable, or CLI command changed. The engine no longer crashes when a fill
  reaches the saga before the place answer. That answer now only records the order id (#666).
  `reconcile.external_order` now logs at `warning`, so an operator sees it (#656). The docs say
  the strategy snapshot is also saved after `on_wake` (#657). Dependabot keeps the image on
  Python 3.13 (#661). Runtime bumps: pydantic 2.14.3 and pydantic-settings 2.16.2. Bump PR
  backed by #670.
- **v0.8.4** (2026-11-20). Fixes from the testnet soak. PATCH, because no seam,
  `TICKWRIGHT_*` variable, or CLI command changed. The Hyperliquid sockets now send a ping every
  30 s. So the funding socket stays open between hourly payments and no longer replays its
  history about once a minute (#672). A dropped socket logs a `venue.socket_dropped` warning
  (#672). A socket the venue drops during a resubscribe now reconnects. It no longer faults the
  engine (#674). The live round trip test waits out the testnet read lag after a resting ack
  (#660). Bump PR backed by #677.
- **v0.8.5** (2026-11-21). A fix from the testnet soak. PATCH, because no seam,
  `TICKWRIGHT_*` variable, or CLI command changed. A pass with valuation alerts now checks them
  again on the next mark. It waits at most 5 s. Only the figures still outside the band alert.
  So a one-update mark race no longer raises `valuation.divergence` (#682). No new mark in time,
  or a fill or funding payment during the wait, leaves every alert standing (#682).
  `account.reconciled` counts the cleared figures as `cleared`. `valuation.divergence` logs each
  mark and its age (#682). Runtime bump: pydantic-settings 2.16.3. Bump PR backed by #684.
- **v0.8.6** (2026-11-22). A diagnostic for the testnet soak. PATCH, because no seam,
  `TICKWRIGHT_*` variable, or CLI command changed. `venue.socket_dropped` now logs `closed_by`,
  `close_code` and `close_reason`. So an operator can tell a venue close from a client close. A
  keepalive ping timeout logs as a client close with code `1011` (#686). Bump PR backed by #688.
- **v0.8.7** (2026-11-24). A fix from the testnet soak. PATCH, because no seam,
  `TICKWRIGHT_*` variable, or CLI command changed. The valuation recheck now checks every mark
  update in its 5 s wait, not only the first. So a repeated mark price no longer raises
  `valuation.divergence`. The alerts clear only when one update puts every Tier-2 figure in the
  band, so a real gap can no longer hide behind a price move. `valuation.divergence` logs
  `rechecked`, the number of updates checked. `cleared` on `account.reconciled` is now 0 or
  every alert (#690). Bump PR backed by #692.
- **v0.8.8** (2026-11-26). Fixes to the account pass for the testnet soak. PATCH, because no seam,
  `TICKWRIGHT_*` variable, or CLI command changed. `VenuePositionState` now states that `notional`
  is at the venue's own mark. No type changed, and an adapter that breaks it keeps its alerts
  standing (#695). Flatten's account pass no longer waits for a mark. So one size gap no longer
  holds closes back 5 to 10 s (#694). A pass with no symbol to wait for no longer spins the CPU
  for 5 s (#696). A fill or funding payment during the mode check no longer makes the cash heal
  save wrong cash. `deferred` counts the heals it drops (#700). A fill during the mode check no
  longer hides a real valuation alert either (#698). The recheck clears alerts only at the venue's
  own mark (#695). A heal that opens an isolated position posts its margin on the same pass (#703).
  Runtime bump: pydantic 2.14.4. Bump PR backed by #712.
- **v0.9.0** (2026-12-20). Fixes from the testnet soak. MINOR, because two seams and the config
  contract changed. No CLI command changed. `SignalEmitter.cancel` no longer takes `symbol`. It
  reads the symbol from the target, so a strategy that passes it must drop it (#741). The `Store`
  seam loses `all_orders` and `seq_records`. It gains `open_orders` and `seq_high_water` (#728,
  #734). The new `TICKWRIGHT_ENGINE__MARK_STALE_AFTER_SECONDS` (default 60) logs
  `feed.mark_stale` and `feed.mark_resumed` (#717). The default of
  `TICKWRIGHT_ENGINE__BAND__MARK_MAX_AGE_SECONDS` drops from 60 to 10 (#730).
  **Warning:** never run v0.8.x on a store v0.9.0 has opened. The first v0.9.0 boot backfills the
  seq record once. v0.8.x does not raise that record when it writes an order. So a later v0.9.0
  boot can reuse a seq, and the engine then drops the new order as already seen (#734).
  Fixes: the guard judges an order by the newest mark, even while a slow call holds the bus
  (#714). Memory holds only working orders, so it stays flat (#728). Boot no longer reads every
  stored order to find the next seq (#734). A strategy can no longer cancel another strategy's
  order (#740). A cancel can no longer overtake its order on the bus (#741). The Hyperliquid feed
  reconnects after 10 s with no market data, not 50 s (#729). A Hyperliquid timeout names itself,
  and a JSON body that does not decode no longer faults the run (#715). A proxy's HTML page reads
  as a failed send (#720). A socket that cannot reconnect logs `venue.reconnect_failed`, and its
  return logs `venue.reconnected` (#726, #737). Replay sleeps now wake timers, so paper funding is
  charged for the right hours (#729). Runtime bumps: hyperliquid-python-sdk 0.24.1, msgspec
  0.23.0, and pydantic-settings 2.16.4. Bump PR backed by #751.
