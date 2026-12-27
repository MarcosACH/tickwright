# Extending Tickwright

Tickwright is extended by **implementing a Protocol** — never by registering a plugin or wiring a
config-DSL (that's a deliberate non-goal; see the [README](../README.md)). Every swappable boundary
is a structural `Protocol` in [`domain/protocols.py`](../src/tickwright/domain/protocols.py): an
adapter satisfies a seam *by shape*, so your implementation imports `domain` and nothing imports it
back. Selection is one explicit `match` arm in the composition root
([`app/build.py`](../src/tickwright/app/build.py)) keyed off a `Literal` discriminant in
[`app/config.py`](../src/tickwright/app/config.py).

Strategies are the one exception. Your strategy lives in your own repo, so config names its class by
import path and the engine imports it at boot (ADR-0061).

The seams and their two shipped implementations:

| Seam (`Protocol`) | Discriminant | Shipped impls |
| --- | --- | --- |
| `Strategy` | `strategies[].strategy` (import path) | `SingleShotMarketStrategy`, `SingleShotLimitStrategy` |
| `MarketFeed` | `feed` | `replay`, `hyperliquid` |
| `Exchange` | `exchange` | `paper`, `hyperliquid` |
| `EventBus` | `bus` | `in_memory`, `kafka` |
| `Store` | `store` | `sqlite`, `postgres` |
| `PreTradeGuard` | `guard` | `real`, `noop` |
| `Clock` | *(derived from `feed`)* | `LiveClock`, `ManualClock` |
| `FillModel` (paper-internal) | `paper.fill_model` | `immediate`, `stochastic` |

> **Two implementations per seam — no more.** One looks hardcoded; three is scope creep. The repo
> ships exactly two of each on purpose, so don't grow the shipped set. Your own strategy stays in
> your repo and loads by import path (ADR-0061). A third feed, exchange, bus or store cannot load
> from outside the repo. It has to replace one of ours.

---

## The pull-then-subscribe strategy contract

This is the one contract a strategy author **must** internalize. It is the reason a strategy can be
trivially small and still be crash-safe.

A `Strategy` is subscribed to the `EventBus` **last** — after the engine's startup sequence has
recovered durable state, rebuilt the `Cache`, cleared the reconciliation barrier, and (only then)
started the feed (ADR-0024). Everything that happened during startup — including the reconciler's
synthetic `OrderEvent`s that heal missed fills — was published **before your handlers were
subscribed**, and on the `InMemoryBus` those events are already gone (at-least-once pub/sub, no
per-consumer replay). So:

> **Never rely on having seen an event published before you subscribed.** Reconstruct "what is true
> now" by *pulling* current state, then *subscribe* for the deltas that follow.

Concretely, the engine does the pulling **for** you before it subscribes you (in `StrategyHost`):

1. **`restore(snapshot_bytes)`** — your last `snapshot()` is fed back so you rebuild your own state
   *content*. Returning bad/old bytes is not fatal: the engine logs
   `strategy.snapshot_incompatible` and starts you fresh (ADR-0016). Never let seq-safety depend on
   the snapshot.
2. **`set_next_seq(next_seq)`** — your monotonic `seq` is resumed from the **saga store's
   high-water mark**, not from your snapshot, so a stale snapshot can never reuse a consumed
   `signal_id` (ADR-0006/0016). Place, cancel, and cancel all intents each consume a `seq`.
3. Only then are your `on_tick`, `on_wake` and `on_order_event` handlers subscribed, and the feed
   starts.

Your snapshot can be stale after a restart. Startup may have settled an order before your handlers
were subscribed, so you never saw that event. To rebuild your open orders, call
`portfolio.open_orders()` in `restore()`. It returns this strategy's orders that are not yet
terminal, as a tuple of frozen `OpenOrderView`s. Each carries its `signal_id`, the id a
`CancelSignal` targets (ADR-0041 §3). Do not call it from your
constructor. It raises `OpenOrdersReadBeforeStart` there, because startup has not yet checked the
orders against the venue. The corollary discipline:

- **Keep state minimal and reconstructible.** Version your snapshot payload (`{"version": 1, …}`)
  and reject unknown shapes in `restore()` — the engine turns that into a clean start.
- **Keep `snapshot()` cheap, and never let it raise.** The engine calls it once at start and after
  every `on_tick`, `on_wake` and `on_order_event`, and writes it to the store when the bytes changed
  (ADR-0016). A state that moves on every tick costs one store write per tick. A `snapshot()` that
  raises is not contained: the engine faults, because a strategy it cannot persist cannot recover.
- **Signal ids must be deterministic and gap-free**, driven only by the engine-set `seq` — replay or
  restart must produce the same `signal_id`, or idempotent recovery breaks (ADR-0006).
- **Handler exceptions are contained, not fatal.** The `StrategyHost` catches them, emits a
  correlated `strategy.error`, and continues; only an `InvariantViolation` pierces. Don't swallow
  errors trying to "protect" the engine — that's the host's job.

---

## Checklist: add a `Strategy`

A strategy consumes ticks and lifecycle events and emits `PlaceSignal`/`CancelSignal`/
`CancelAllSignal`s. It depends on
`domain` **only** — no saga, store, or venue knowledge. Study
[`strategies/single_shot.py`](../src/tickwright/strategies/single_shot.py) as the reference.

- [ ] Write a class in your own repo that implements the `Strategy` Protocol: `strategy_id`,
  `wake_interval_seconds`, `on_tick`, `on_wake`, `on_order_event`, `set_next_seq`, `snapshot`,
  `restore`. Install Tickwright as a dependency. Your class does not go in
  `src/tickwright/strategies/`.
- [ ] Declare `wake_interval_seconds`, the seconds of clock time between your
  wake-ups. Set it to `None` if the strategy never wakes, and write an empty
  `on_wake`. Otherwise it must be a number of at least 1. You may set it in `__init__` from your
  `settings`. The engine reads it once at boot. A change after that, for example in `restore`,
  has no effect. See ADR-0062.
- [ ] Declare a `Settings` attribute on the class that names a Pydantic model. The engine checks
  the config entry's `settings` against it at boot. A strategy with no settings declares an empty
  model. An unknown settings field is refused, even if your model allows extra fields.
- [ ] Accept exactly three keyword arguments: `emitter`, `portfolio` and `settings`. Accept all
  three, even if you read no portfolio.
- [ ] Emit signals through a composed `SignalEmitter`
  ([`domain/emitter.py`](../src/tickwright/domain/emitter.py)) — it owns the `seq`,
  clock-stamps each signal, and publishes it. Never build a `signal_id` by hand.
- [ ] Take the emitter as a constructor argument, and set `self.strategy_id = emitter.strategy_id`.
  Do not build one yourself. `app/build.py` gets it from `engine.emitter_for(strategy_id)`, as it
  gets `portfolio_for`. The engine's emitter saves each seq before it publishes, so a restart never
  reuses one (ADR-0016).
- [ ] Give a `LIMIT` order a `price`, and give a `MARKET` order none. Otherwise `place` raises
  `ValueError` at your own call. Nothing is sent and no seq is used. The engine logs
  `strategy.error` and keeps running (#513).
- [ ] Close a position with a reduce-only order. It can only shrink the account net, never grow it
  or flip it. An order larger than the net is shrunk to it, and the cut part ends `CANCELLED`
  (ADR-0057). The real guard denies it unless it shrinks your own position. Your open orders on
  the same side count as filled, so cancel a resting exit before you send another. Under the min
  notional, it must close the whole net. It skips the size, value, and position caps, but not the
  rate cap or the kill switch (ADR-0058):

  ```python
  await self._emitter.place(
      symbol="BTC",
      side=Side.SELL,
      quantity=Decimal("1"),
      order_type=OrderType.MARKET,
      time_in_force=TimeInForce.IOC,
      reduce_only=True,
  )
  ```
- [ ] Cancel one of your orders with `await self._emitter.cancel(target_signal_id=placed)`, where
  `placed` is the id `place` returned. The cancel takes its symbol from that id, so it stays in
  order behind its place on the bus (ADR-0026). A malformed id raises `ValueError`.

  > **Breaking change for a strategy written before #741.** `cancel` no longer takes `symbol`. An
  > old call raises `TypeError` inside your handler, so the cancel is never sent. Remove the
  > argument.
- [ ] Cancel all your open orders on a symbol with `await self._emitter.cancel_all(symbol="BTC")`.
  It cancels only the orders you sent before it. To clear every symbol, send one per symbol. There
  is no "all done" event. Each order gives you one `OrderCancelled`, or a fill if the fill wins the
  race. If a cancel may not have reached the venue, send a new cancel all to retry. It goes out
  even while the kill switch is tripped (ADR-0055).
- [ ] Make `snapshot()`/`restore()` a versioned, minimal payload; raise on an unknown version.
- [ ] Read your own economics through the [`Portfolio`](../src/tickwright/domain/protocols.py)
  seam, if the strategy needs them. It is the `portfolio` constructor argument. The composition
  root hands you a facade already scoped to your `strategy_id`, so no method takes a strategy or
  account argument. Four synchronous calls, each returning a frozen snapshot. The fourth,
  `open_orders()`, is covered in the recovery section above:

  ```python
  class MyStrategy:
      class Settings(BaseModel):
          quantity: Decimal

      def __init__(self, *, emitter: SignalEmitter, portfolio: Portfolio, settings: Settings):
          self._portfolio = portfolio
          ...

      async def on_order_event(self, event: OrderEvent) -> None:
          if isinstance(event, OrderFilled):
              view = self._portfolio.position(event.symbol)  # PositionView | None
              account = self._portfolio.account()  # AccountView
              if view is not None and view.unrealized_pnl is not None:
                  ...
  ```

  `position(symbol)` is your position in one symbol, or `None` if you never traded it. A flat
  position with history is not `None`: it reads `size = 0` with its realized PnL kept.
  `open_positions()` is every position of yours still holding exposure. `account()` is the whole
  account, not a slice of it: collateral is one pool. Every mark-dependent field, such as
  `unrealized_pnl`, `notional`, `margin_used`, `liquidation_price`, `equity`, `free_margin`, and
  the two `effective_leverage`s, is `None` until the first mark for that symbol arrives, so check
  for `None` before you do arithmetic. Reads are method calls, never a PnL subscription
  (ADR-0004). A read inside `on_order_event` for a fill is coherent with that fill: the projection
  applied it before the event was published (ADR-0041 §7).
- [ ] Name the class in config as `module:Class`. The module must be importable by the engine
  process, for example installed in its environment or on `PYTHONPATH`:

  ```
  TICKWRIGHT_STRATEGIES=[{"strategy": "my_strats.momentum:Momentum", "strategy_id": "mom", "symbols": ["BTC"], "settings": {"quantity": "0.5"}}]
  ```

  These make the CLI exit `2` before the store or the venue is touched: a path that is not
  `module:Class` or does not import, a class with no `Settings`, a constructor that cannot take the
  three keyword arguments, a missing `Strategy` method, and settings that do not validate. Two
  more exit `2` once the class is built, before the engine runs: a constructor that raises, and
  a `strategy_id` that is missing or differs from the entry's. A missing or bad
  `wake_interval_seconds` also exits `2` at that point.
- [ ] TDD it: a `ReplayFeed` tick → your strategy → `PaperExchange` → the expected `OrderEvent` on the
  bus, plus a snapshot/restore round-trip and a seq-resumes-after-restart test.

## Checklist: add a venue package

A venue is the **extension unit** (ADR-0031/0032): one self-contained package under
`src/tickwright/venues/<venue>/` owning *all* venue knowledge — symbol/asset mapping, endpoints,
auth, quirk translation — and importing no other adapter. It provides both a `MarketFeed` and an
`Exchange`, and sources its own `InstrumentSpec`s. Study
[`venues/hyperliquid/`](../src/tickwright/venues/hyperliquid/) as the reference.

- [ ] Create `src/tickwright/venues/<venue>/` with a `MarketFeed` adapter
  (`add_symbols`/`start`/`run`/`stop`, publishes `MarketTick`s **and `MarkTick`s** — the
  obligation and its consequence are stated on the
  [`MarketFeed` Protocol](../src/tickwright/domain/protocols.py) itself, and made executable by the
  shared feed contract in the TDD bullet below), an `Exchange` adapter (`start`/`run`/`stop` plus
  `place`/`cancel`/`fetch_order`/`fetch_open_orders`/`fetch_positions`/`fetch_account_state`/
  `verify_account_mode`/`account_spec`/`instrument_specs`), spec sourcing, and a `<Venue>Config`.

  > **Breaking change for an `Exchange` written before the safe exit work (#457).** `cancel(ref)`
  > became `cancel(refs)`, which takes a list of orders. The seam also gained two reads,
  > `fetch_open_orders` and `fetch_positions`. Cancel all and flatten need them (ADR-0052,
  > ADR-0054). An adapter without them no longer matches the `Exchange` Protocol.
- [ ] Honor the `Exchange` contracts: a failed read is **never venue truth** (never `[]`, never a
  view — an outage must not look like "no orders", ADR-0011 inv 1), and the two read grains say so
  differently. `fetch_order` returns a **`VenueReadFailure`**, whose member says *which way* it
  failed: `SEND_FAILED` when no body arrived (the reconciler stops its whole pass — the venue may
  be unreachable, and every order behind this one would pay a full request timeout to learn the
  same) and `UNREADABLE_BODY` when a body arrived and could not be parsed (only that order is
  skipped, against a per-cloid span that faults once the condition is proven durable, ADR-0049).
  A third member, `RATE_LIMITED_IP`, means the venue refused the read because this IP is over its
  rate limit. The reconciler stops its pass on it, as on `SEND_FAILED` (ADR-0056).
  `fetch_account_state` reads one grain with no worklist behind it, so it collapses all and
  returns **`None`**. `place`/`cancel` emit raw `ExecutionReport`s on the bus rather than
  returning them; a cancel of an unknown order is a benign no-op. `place` never raises for one
  order. A raise faults the whole engine, so every outcome is a report on the bus. The
  [`OrderAnchor.place`](../src/tickwright/domain/protocols.py) docstring lists which report goes
  with which outcome (#509).
  The reconciler also reads `fetch_open_orders` on every open-order pass, to find stray and
  external orders (ADR-0063). Its failures follow the same three members. An unreadable list is
  charged to one span for the whole account. Report `LIVE` outside reconciliation only as a place
  answer. A place answer may arrive after the order's fills. The engine then records its oid and
  moves no state. It logs one that reaches a `FAILED`, `REJECTED` or `DENIED` saga as a late
  place answer (#666).
  For a saga with no oid, `fetch_order` gets one read per listed oid, in `OrderRef.listed_oid`.
  The [`OrderRef`](../src/tickwright/domain/venue.py) docstring says how to read it (#652).
- [ ] Answer the four questions the accounting surface asks of an `Exchange`. Each is a member the
  seam-claims gate below will make you name a test for.
  - `account_spec()` returns an `AccountSpec`: the qualified `account_id` the store keys the ledger
    on (ADR-0038), the netting mode (v1 is `NET` only), and the genesis collateral if the venue
    cannot report one. Paper takes it from config. A live venue leaves it to the startup barrier,
    which reads `accountValue − Σ unrealized_pnl` from the venue (ADR-0042).
  - `instrument_specs()` returns every symbol the venue publishes, with `max_leverage` set.
    `start()` refuses a boot where a traded symbol is missing, because its configured leverage
    would have no cap to check against (ADR-0044 §9).
  - `fetch_account_state()` returns a `VenueAccountState`, or `None` when you have no venue truth.
    `None` is never "flat". The ledger reconciler freezes on it and heals nothing. Paper answers
    `None` always, because it holds no account state. A live adapter answers `None` on a failed
    read. Set its `cash_quantum` to the smallest cash unit the venue reports, such as `0.000001`
    for USDC to 6 decimals. The reconciler rounds both cash lines to it before comparing, so a
    coarser unit hides real gaps (#580). A unit that is not `1` or `0.0…01` raises
    `InvariantViolation`. The cash check compares net cash, not the cash line. On the venue side,
    net cash is `equity − Σ signed notional` (#582). So report `notional` as the figure the venue
    builds its equity from. Report `unrealized_pnl` at the same mark. On Hyperliquid that figure is
    `positionValue`, not `ntl`, because the venue truncates `ntl` on a partial close. See
    [`venues/hyperliquid/account.py`](../src/tickwright/venues/hyperliquid/account.py). A stale or
    rounded `notional` heals cash to a wrong figure. See **Cost basis** and **Net cash** in
    [`GLOSSARY.md`](../GLOSSARY.md). Its peer method `verify_account_mode()` guards the one path that
    writes a venue number to disk: answer `VERIFIED` only while the account is in a mode whose
    numbers may be healed toward (ADR-0046 §4). Paper answers `VERIFIED` always, for the same
    reason it answers `None` above.
  - Funding. If the venue pays funding, publish each payment as a `FundingAccrual` event with the
    venue's own amount, never one you recomputed (ADR-0037). If nobody can be asked, generate it
    in `run()` as `PaperExchange` does. `run()` is where that loop lives, and the bullet below says
    why.
- [ ] Put venue alignment in `start()`, a loop of your own in `run()`, and release in `stop()` —
  never in `__init__` or a placement.
  The runner drives `start()` at ADR-0024 step 4 — after the bus, **before** the startup barrier — so
  a refusal there (an `InvariantViolation`) faults the process before any order can go out, and the
  barrier reads an already-aligned venue. Retry a transient venue blip inside the
  `startup_reconciliation_timeout` budget yourself; the runner does not retry the call, so raising
  spends the last of it. That budget is **yours to enforce** — the runner neither retries nor bounds
  `start()`, so it **must not hang**: a wedged boot has no bound. A stop cancels the boot (#614),
  and it cancels the feed's start too. So SIGINT or SIGTERM ends a wedged `start()` at step 4 or
  step 7. Without a stop, a wedged step 4 waits forever and never faults. A wedged step 7 leaves
  the engine running with no data (#604).
  Put a timeout on any blocking venue call you make here, as a constant of your own rather than a
  knob: the shipped websocket transport bounds its handshake with `WS_OPEN_TIMEOUT_SECONDS` beside
  `post_json`'s `ClientTimeout`, and neither is injected config — `startup_timeout_seconds` is a
  *retry budget across boot guards* (ADR-0044 §6), which is a different thing from a per-call bound.
  `run()` is the **supervised long-lived half** — the peer of `MarketFeed.run()`, one seam over,
  and since [#227](https://github.com/MarcosACH/tickwright/issues/227) the two seams share
  `start()`, `run()` and `stop()`, with the same meaning, so this whole bullet reads across both.
  Anything of yours that loops for the life of the run goes here and nowhere else: the runner
  task-creates it inside its `TaskGroup`, so a failure in it aborts the group and faults the engine
  **at the moment it happens**. A loop you spawn for yourself in `start()` has no fault channel at
  all — it dies alone while the engine runs on, accruing nothing, and exits 0
  ([#226](https://github.com/MarcosACH/tickwright/issues/226)). `start()` cannot be that loop: the
  runner awaits it inline and it must return for the barrier to run. Returning at once is a
  legitimate implementation: an adapter that only answers requests has nothing to supervise. Both
  shipped adapters run ADR-0037's funding there. `HyperliquidExchange` ingests the payments the
  venue reports. `PaperExchange` settles the funding boundaries itself, because it has nobody to
  ask. Note the instant: the `TaskGroup` opens *behind* the barrier, so anything `run()`
  publishes is produced after reconciliation cleared.
  `stop()` is driven once the feed is cut **and** the reconcile cadences are
  cancelled — nothing is left to call `fetch_order` on you — and still ahead of the bus drain,
  because your `run()` loop — which the runner cancels in this same slot, not you — would otherwise
  publish into that drain and keep raising its high-water mark, so it would never quiesce. Let that
  cancellation through: `CancelledError` is the ordinary end of `run()` and must not be caught.
- [ ] Write `stop()` to tolerate all three edges the runner's teardown creates. A `start()` that
  never ran or refused (the fault path releases either way). A **second** call — one membership is
  walked twice, the faulted pass restarting at the top, so a graceful step that raises behind you
  drives you again; make it a no-op, not a failure. And a **late `place`/`cancel`**: the drain runs
  behind your release and still dispatches, and the strategies stop one step later still, so an
  in-flight tick can turn into a `Signal` after you have released. Keep those two answerable —
  refuse cleanly on a dead link, never hang, or you wedge the drain you were released ahead of.
- [ ] Keep secrets env-only: never persist a signing key, and register it for log redaction.
- [ ] Add the venue to the `feed` and `exchange` `Literal`s in
  [`app/config.py`](../src/tickwright/app/config.py).
- [ ] Add one `match` arm each to `build_feed(...)` and `build_exchange(...)` in
  [`app/build.py`](../src/tickwright/app/build.py), plus the clock pairing in `build_clock(...)` if the
  feed drives virtual time (a live feed uses `LiveClock`).
- [ ] Confirm the import boundary: `uv run lint-imports` must pass — the package imports `domain` and
  `observability` only, never `engine` or another adapter.
- [ ] Add one row per half to the maps in
  [`tests/app/test_seam_answers.py`](../tests/app/test_seam_answers.py): the config value, your
  adapter's class name, and the directory of its suite. That test reads your suite for the
  gates below and fails naming each one you have not answered yet. It reads the source, not a run,
  so write the class name as a string literal in each gate call (`feed="MyFeed"`,
  `name="MyExchange"`). A name passed through a variable reads as never answered. The test also
  fails the moment your value is in the `Literal` and not in the map, so nothing here can be
  skipped by not importing it ([#303](https://github.com/MarcosACH/tickwright/issues/303)).
- [ ] Drive your `MarketFeed` half through the **shared feed contract**
  ([`tests/_support/feed_contract.py`](../tests/_support/feed_contract.py)): subscribe with
  `record_market_data(bus)`, drive your feed however your feed is driven — a file, recorded frames,
  whatever your transport needs — and hand the transcript to `assert_every_traded_symbol_is_marked`,
  as both shipped adapters do. The driving is yours because the two shipped feeds share no lifecycle
  worth parametrizing (one reads a finite file and returns, the other opens a socket and does not);
  the obligation is not yours to restate. Assert *how* you source the mark in your own suite —
  provenance is one per deployment by design (ADR-0039) and deliberately outside the contract.
- [ ] Drive **both** halves through the **shared lifecycle contract**
  ([`tests/_support/lifecycle_contract.py`](../tests/_support/lifecycle_contract.py),
  [#277](https://github.com/MarcosACH/tickwright/issues/277)). For each adapter: subscribe with
  `record_publishes(bus)`, run the adapter's `run()` as a task, get at least one event of its own
  onto the bus, then hand the transcript, the adapter and the task to `assert_quiet_once_stopped`.
  It ends the adapter the way the runner does, `stop()` then cancel then wait, and asserts `run()`
  ended within a bound and nothing more reached the bus once it had. All four shipped adapters
  drive it. Whether your `run()` returns on `stop()` alone is yours to decide. The live feed does,
  the replay one does not. The helper refuses an empty transcript rather than pass on a loop that
  never ran, so a `run()` that publishes nothing cannot answer it today. No shipped adapter is
  silent, so that case is open. If yours is, the helper needs a clause for it, not an opt-out.
- [ ] Drive your `Exchange` half through the **shared exchange contract**
  ([`tests/_support/exchange_contract.py`](../tests/_support/exchange_contract.py),
  [#632](https://github.com/MarcosACH/tickwright/issues/632)). Each `OrderEnd` member names one way
  a venue ends an order, such as an IOC order filled only in part. For each member, drive an order
  to that end through the real `ExecutionManager`. Then hand the saga to `assert_order_ends`, with
  `case=OrderEnd.<NAME>` and `name="MyExchange"`. The contract holds the state every venue must
  end in, so your venue cannot drift from the others. A member added later goes red on every
  exchange suite that does not drive it yet.
- [ ] TDD the adapters at their own seam, and give **both** halves a **claim per member**:
  `assert isinstance(exchange, Exchange)`, plus a `_SEAM_CLAIMS` map — member → the test that says
  what that member does on *your* venue — handed to `assert_every_member_is_claimed`
  ([`tests/_support/seam_claims.py`](../tests/_support/seam_claims.py)), as both shipped adapters do.
  The `isinstance` check alone cannot be that gate: you must implement every member for the engine
  to run at all, so it goes green the moment the member exists while nothing asserts what it *does*.
  The gate is member-grained, not clause-grained — it catches a forgotten member, never a forgotten
  clause, so the three `stop()` edges above still need a reviewer.
- [ ] Document the new config in [`.env.example`](../.env.example), and add an ADR if the integration
  makes a load-bearing decision.

## Checklist: add a bus or store backend

The `EventBus` and `Store` seams are pure infrastructure swaps — same interface, different durability.
"Swapping the backend changes durability, never behavior." Study
[`adapters/bus/`](../src/tickwright/adapters/bus/) and
[`adapters/store/`](../src/tickwright/adapters/store/) as the reference.

- [ ] Add the adapter under `src/tickwright/adapters/{bus,store}/` implementing every method of the
  `EventBus` / `Store` Protocol.
- [ ] Preserve the shared bus contract: **at-least-once** delivery, **per-symbol** ordering only
  (`partition_key`), pub/sub only (no query surface — queries are direct method calls, ADR-0004). A
  `Store` stays synchronous (the checkpoint is one atomic, no-yield step) and holds only the three
  things ADR-0019 allows (saga records, strategy snapshots, kill-switch state).
- [ ] Add the discriminant to the `bus` / `store` `Literal` in
  [`app/config.py`](../src/tickwright/app/config.py), and a `<Backend>Config` in the adapter's package.
- [ ] Add one `match` arm to `build_bus(...)` / `build_store(...)` in
  [`app/build.py`](../src/tickwright/app/build.py). Import a heavy driver **inside** the arm, not at
  module top, so selecting the hermetic default never loads it (see the `kafka`/`postgres` arms).
- [ ] TDD it against the same behavioral contract the shipped backends are tested against, so
  delivery/durability parity is *demonstrated*, not assumed.
- [ ] Document the new config in [`.env.example`](../.env.example).

---

## Deferred extension points

The accounting surface ships with seven named gaps. Each was decided in an ADR, and each is
additive when taken. The table says what is missing, what would make someone take it, and where
the reasoning lives. If you find yourself needing one, open an issue that names the trigger.

| Extension point | What ships today | Take it when | ADR |
| --- | --- | --- | --- |
| Margin-tier table | A flat tier-0 maintenance rate, `1/(2·max_leverage)`. Exact only below an asset's first tier band. | A position crosses its first band. The bands differ by network: mainnet BTC's first band opens at $150M, testnet BTC's at $10k, so a paper run against testnet specs can reach it. Read the bands from the raw `meta.marginTables`, never from a doc. | [0040 §4](adr/0040-reported-margin-leverage-liquidation-model.md) |
| Ledger line-item log | Current-state rows: one per position, one per account. A sum, not a trail. | An audit or a per-fill replay needs the history. Never retroactive: the log starts the day it lands. | [0043 §1](adr/0043-accounting-ledger-durability-and-recovery.md) |
| Dynamic isolated margin | Isolated collateral is fixed at open. No `updateIsolatedMargin` write. | Paper can model a top-up. Live gains nothing until then, because a write with no paper twin breaks the identical-compute rule. | [0044 §8](adr/0044-venue-leverage-and-margin-mode-write.md) |
| Memoized Tier-2 cache | Every read recomputes unrealized PnL, margin, and liquidation price from `(position, mark)`. | Read volume makes the recompute measurable. Invalidate on the mark. | [0035](adr/0035-accounting-surface-topology-and-placement.md) |
| `on_mark` strategy callback | Strategies see the mark only as `mark_ts` on a `PositionView`. The mark is an accounting input, not a signal. | A strategy needs the raw mark value as a signal. The event is already on the bus, so this is one default-no-op method. | [0039](adr/0039-mark-price-data-model.md), [0041 §6](adr/0041-strategy-read-api-portfolio-protocol.md) |
| Replayed historical funding rates | Paper accrues funding at a configured flat rate on the venue's schedule. | A replay needs venue-faithful funding. It requires a funding-rate channel in the feed, which the trades-only replay feed does not carry. | [0037](adr/0037-perp-funding-model.md) |
| Non-strategy read surface | `Portfolio` is strategy-only. Telemetry and reconciliation read the `engine` concrete directly. | A CLI or a read-only guard needs the account-net position or the unattributed partition. It lands on the `engine` concrete, never on the `domain` seam. | [0041 §8](adr/0041-strategy-read-api-portfolio-protocol.md) |

Two related items are not on this list because they are not extension points of the accounting
surface. `HEDGE` netting is a declared v1 non-goal (ADR-0034), and margin enforcement or
liquidation is a future risk map (ADR-0017).

## Why one `match` arm, and nowhere else

Exactly one module — the composition root — knows every concrete
([ADR-0032](adr/0032-package-topology-dependency-direction-composition-root.md)). Adding an impl is
one `Literal` value plus one `match` arm there; nothing in `engine` or another adapter changes,
because they only ever see the Protocol. `match` over an `assert_never`-closed `Literal` means a new
discriminant that you forget to wire is a **compile-time** (mypy) error, not a runtime surprise. That
is the whole extensibility story — no registry, no entry-point discovery. Strategies are the one
exception, and they load by import path because no `match` arm can name your code (ADR-0061).

See [`GLOSSARY.md`](../GLOSSARY.md) for the vocabulary and
[`docs/module-maps/v1-core-engine.md`](module-maps/v1-core-engine.md) for each module's full
interface and depth rationale.
