# Tickwright verification map

This directory is the maintained source for verifying the engine as an operator runs it. Read this
index, then use the matching feature file as the recipe. `../SKILL.md` explains the helper.

## Baseline preconditions

- `V=.claude/skills/verify-tickwright/scripts/verify` and `$V doctor` says the package imports.
- Every recipe starts with `$V init <run-id>` and ends with `$V cleanup <run-id>`.
- Never drive the repo root `.env` or `tickwright.db`. The helper never touches them.
- The paper presets carry BTC and ETH specs with `max_leverage` 20 and frictionless fees. A recipe
  that needs fees or funding passes its own `TICKWRIGHT_PAPER__INSTRUMENT_SPECS`.
- The shipped strategies are `tickwright.strategies.single_shot:SingleShotMarketStrategy` and
  `tickwright.strategies.single_shot_limit:SingleShotLimitStrategy`, named by import path in
  `TICKWRIGHT_STRATEGIES`. Their cloids come from `$V cloid <strategy_id>:<symbol>:<seq>`.

## Driving conventions

- One `run-id` per feature attempt. A second life in the same run shares the store on purpose.
- `init` refuses a run id that already has a directory. When a recipe's id is taken, add a
  suffix, such as `rt-2`, and use it in every command of that recipe.
- Wait on the store row (`--order`, `--sql`) for anything that must be durable. Wait on the log
  (`--event`) for anything that is only observable there.
- Every life ends with `$V signal ... TERM`, `$V await ... --exit`, `$V dump ...`. A life you
  crashed with `KILL` still gets the `--exit` and the `dump`.
- Treat every command as literal. The JSON in `--env` is quoted with single quotes.

## Proof and skip reporting

- Every `Sub-features` id has at least one `check` in the recipe. The recipe's `report` line
  says the verdict the map expects today, including known FAILs named in Gotchas.
- A fill is proven by the `orders` row, the `positions` row, and the `account` row together.
- An exit code is proof. `0` is graceful, `1` is a fault, `2` is a boot refusal, `-9` is your
  `KILL`. A `KILL` to an `--image` life exits `137`.
- Report the number you expected next to the number the dump shows.
- Report a feature you could not reach with the command you ran and the unmet precondition
  (Docker down, no key, no network). Never report a path as verified through a different path.

## Feature entry contract

Each file has an H1, one paragraph, then exactly four H2 sections in this order: `Sub-features`,
`How to get to it (user POV)`, `Driving it with verify`, `Gotchas`.

## Features

- [Paper round trip and restart](./paper-round-trip.md): the quickstart path, a market fill, a
  resting limit, a graceful stop, and a restart that recovers the fill and keeps the limit.
- [Crash recovery](./crash-recovery.md): `KILL` mid-run, restart, the saga and ledger converge.
- [Kill switch](./kill-switch.md): `USR1` denies every new strategy order, survives a
  restart, `USR2` clears it.
- [Pre-trade limits](./pre-trade-limits.md): the size, value, position, and rate caps each deny
  one order, and a close bigger than the size and value caps still fills.
- [Ghost reconcile](./ghost-reconcile.md): a restart keeps a resting order past the 90 second
  grace window, on both clocks. A real ghost is unreachable from the helper today.
- [Paper economics](./paper-economics.md): taker fees, hourly funding, the seeded stochastic fill
  model with partial fills.
- [Config refusals](./config-refusals.md): the engine refuses to start on a missing genesis, a
  changed genesis, a dead leverage entry, a reserved strategy id, a strategy that does not
  import, and a held store lock, with a readable error. A held lock exits 1. The others exit 2.
- [Portfolio strategies](./portfolio-strategies.md): four throwaway strategies that read the
  `Portfolio` seam, including margin at 5x and a two-symbol book.
- [Strategy wake-ups](./strategy-wake.md): the reference limit order is cancelled after N seconds
  with no tick on its symbol, and stays `LIVE` when time stops before the deadline. Wake-ups stay
  on the clock grid across a `KILL` and a restart, on both buses. A Kafka restart with a fresh
  group replays no old wake-up.
- [Kafka bus](./kafka-bus.md): the same paper run over `KafkaBus`, messages counted on the topic.
- [Postgres store](./postgres-store.md): the same paper run on `PostgresStore`, restart included.
- [Container restart](./container-restart.md): the published image with an import-path strategy,
  `KILL`, and a restart that resumes from `open_orders()` on both soak setups. A strategy that
  does not import exits 2 and compose stops after 3 restarts.
- [Hyperliquid feed](./hyperliquid-feed.md): mainnet public trades into the paper venue. No key.
- [Hyperliquid testnet](./hyperliquid-testnet.md): a real round trip on the testnet exchange, a
  partial close with no cash heal, the account reconcile cadence, and key redaction.
- [Safe exit](./safe-exit.md): on testnet, `cancel-all` and `flatten` leave the account flat, and
  a restart after `flatten` trades nothing until the kill switch is reset. An engine on a fresh
  store logs a resting order it did not send and leaves it alone. On paper, the store
  lock refuses an exit run and `flatten` works with no key.
