# Tickwright

The event-driven core of an algorithmic trading engine: it turns a market feed into orders
through `MarketFeed → Strategy → Exchange`, coordinated by an `EventBus`, with a crash-safe
order-lifecycle saga, idempotent recovery, and exchange reconciliation. A readable reference
implementation, not a product. Apache-2.0 licensed.

## Language

**Engine**:
The single `asyncio` process that hosts the whole pipeline on one event loop and owns the
order-lifecycle saga, reconciliation, and recovery. There is exactly one runtime topology;
the [[EventBus]] backend never changes it. See ADR-0001.
_Avoid_: runner, node, worker, service (the prior system's multi-process "workers" are not
this).

**Operator**:
The person who runs the [[Engine]] process: starts it, watches its logs, and sends it OS
signals (`SIGUSR1`, `SIGUSR2`, `SIGTERM`).
One person may also be the strategy author and a contributor, but the roles stay distinct.
_Avoid_: user (ambiguous across the three roles), admin.

**Event**:
An immutable fact published on the [[EventBus]] (`MarketTick`, `Signal`, `OrderPlaced`,
`OrderFilled`, `OrderRejected`, `OrderCancelled`, …). The system's only currency; never
mutated after dispatch (replay/audit depend on stability). Modelled as a `frozen` dataclass with a
small envelope — a deterministic `event_id` (the dedup key), `ts_event`/`ts_init` (UTC epoch ns),
and a `partition_key` property (the bus's ordering key). It returns `symbol` on every event
except `Wake`, which returns its `strategy_id` (ADR-0062). Serialization is a boundary concern of the [[EventBus]] backend, not the domain type. See ADR-0025.
_Avoid_: message, record (reserve "message" for the transport-level envelope).

**EventBus**:
The transport every component couples through — publish/subscribe by event type. A swappable
*backend* (`InMemoryBus` = in-loop dispatch, `KafkaBus` = same topology over Kafka topics for
durability/replay), **not** a process-topology switch. Delivery is **at-least-once**
(duplicates legal, [[Idempotent consumer|consumers must be idempotent]]) and ordered
**per symbol only** (cross-symbol order is not guaranteed). Every event is keyed by symbol
except `Wake`, which is keyed by strategy (ADR-0062). The
interface is **pub/sub plus lifecycle** (`publish`/`subscribe`, and `start`/`drain`/`close`
for the runner's ordered startup and reverse shutdown, ADR-0024 — all no-ops in-memory);
never query-shaped: reads (e.g. reconciliation reading the exchange) are direct Protocol
method calls, not bus messages. Dispatch on the
`InMemoryBus` is **synchronous and inline**, with a drain-to-quiescence FIFO for reentrant
publishes (so a cascade mirrors `KafkaBus`'s poll-loop). On both backends a publish made inside a
handler is neither delivered nor durable until that handler returns (ADR-0023, issue #350).
[[Conflation]] of market data happens
upstream at the feed, never in the bus. On the Kafka path all events ride **one topic keyed by
`partition_key`** so a symbol's whole causal chain stays on one partition. See
ADR-0001, ADR-0002, ADR-0003, ADR-0004, ADR-0023, ADR-0028.
_Avoid_: message queue, broker, channel (those imply a specific backend).

**Idempotent consumer**:
A subscriber that converges to the same state whether it sees an [[Event]] once or many
times, by deduping on a deterministic idempotency key. The engine's correctness rests on
this plus [[Reconciliation]] — **never** on the [[EventBus]] delivery guarantee. See
ADR-0002.
_Avoid_: exactly-once consumer (we never promise exactly-once at the transport).

**Order saga**:
The explicit state machine that governs one order's life: `PENDING → SUBMITTED → LIVE →
PARTIALLY_FILLED → FILLED`, with terminals `CANCELLED`/`DENIED`/`REJECTED`/`FAILED`. Keyed by
[[Client order id|cloid]], crash-recoverable, idempotent on re-applied terminal transitions.
A timeout never transitions it — only [[Reconciliation]] moves a stuck `SUBMITTED`. The
`PENDING` record is written **before** the network send (write-ahead intent), and recovery
**reconciles by cloid before any resend**. See ADR-0007, ADR-0008.
`LIVE` means the venue acked the order with its oid. It does not mean the order rested. An
order that fills on placement is acked `LIVE` first, then its fills move it on (#328).
A fill can still reach the saga before the place answer. The saga then skips `LIVE`, and the
late answer only records the oid (#666).
_Avoid_: order state machine (fine informally), workflow, process.

**Working state**:
`LIVE` or `PARTIALLY_FILLED`. The venue acked the order and still works it. The domain names
the pair once, as `WORKING_STATES`. [[Reconciliation]] asks the ghost gate only about a missing
order in a working state. A restarted [[Paper exchange]] rebuilds only these (#484).
_Avoid_: open order. In the [[Cache]], "open" means every non-terminal saga, `PENDING` included.

**cancel_requested marker**:
A checkpointed boolean+timestamp the [[ExecutionManager]] sets on a `LIVE` [[Order saga]] when it
sends a cancel — **not** a `CANCELLING` state (the order stays `LIVE` and can still fill). It lets
[[Reconciliation]] resolve a vanished order correctly: fills → `FILLED`; no fills + marker →
`CANCELLED`; no fills + no marker → `REJECTED` ([[Ghost]]). See ADR-0026.
_Avoid_: CANCELLING state, pending-cancel (there is no such saga state).

**DENIED** vs **REJECTED** vs **FAILED**:
The three negative terminals, split on "was it sent, and who decided?". `DENIED` = our
pre-trade guard refused it, **never sent** (safe to recreate). `REJECTED` = **sent**, the
**venue** refused it (includes ghost-reconciled). `FAILED` = **sent (or attempted)**, we proved it **never
landed** (recovery resolves a never-landed `PENDING`/`SUBMITTED` here, never a blind resend). Never collapse them — their recovery differs. See ADR-0010.
_Avoid_: error, cancelled (a cancel is none of these).

**MarketFeed** *(Protocol)*:
Produces [[MarketTick]] events for configured symbols. A live [[Flatten]] run also covers every
symbol the account holds (ADR-0059). Impls: `HyperliquidFeed`, `ReplayFeed`
(deterministic, file-backed — for tests/dev, not a backtester). See ADR-0015.
_Avoid_: data source, provider, feed handler.

**Strategy** *(Protocol)*:
Consumes [[MarketTick]]s (`on_tick`), reacts to lifecycle (`on_order_event`), and emits
[[Signal]]s with deterministic [[signal_id]]s. Owns its state *content* via `snapshot()`/`restore()`; the engine persists those bytes into the
shared durable store. Its [[signal_id]] seq high-water-mark is recovered from the **saga store**
(not the snapshot), so it is robust to stale snapshots. v1 runs **N strategies concurrently**
(unique `strategy_id`, per-strategy routing/seq/snapshot); the shipped strategies stay minimal
reference impls (engine capability, not a library). See ADR-0006, ADR-0015, ADR-0016, ADR-0018.
It also declares `wake_interval_seconds` and handles each [[Wake]] in `on_wake`. Both are
required. A strategy that never wakes sets the interval to `None` and leaves `on_wake` empty. See
ADR-0062.
_Avoid_: algo, bot, trader.

**Wake**:
An event the engine sends to one [[Strategy]] every `wake_interval_seconds` of [[Clock]] time.
It lets a strategy act when no tick or order event arrives. The strategy declares the interval,
and `None` means it never wakes. See ADR-0062.
_Avoid_: timer event, tick.

**User strategy**:
A [[Strategy]] that lives in the user's own code, outside the engine's source. The user installs
Tickwright as a dependency and writes only the strategy and the config. The engine does the rest.
Upgrading the engine never means merging into the user's edits. The opposite is a **reference
strategy**, one of the two the engine ships to exercise its own pipeline.
_Avoid_: plugin (there is no registry or discovery), custom strategy, third-party strategy.

**Symbol ownership**:
Which [[Strategy]] declared which symbol, and the rule that **at most one** may declare each:
`(strategy, symbol)` disjoint per [[Account]] — process-wide, one account per process (ADR-0038).
Not a preference but a consequence of `NET` netting: a one-way venue merges two same-symbol
strategies into a single real [[Position]], so their per-strategy books would stay arithmetically
consistent while describing an isolation the venue does not provide. Same-symbol isolation is a
**separate account**, and therefore a separate process. Carried as the `SymbolOwnership` value
(`domain/ownership.py`), which owns the symbol→owner index and the sentence a violation is refused
with; **two gates** read it — `AppConfig` refuses a *configured* overlap at load, `StrategyHost`
a *registered* one — differing only in exception type, since pydantic converts a `ValueError`
where the registry raises `InvariantViolation`. Unconditional in v1 (both adapters `NET`); a
`HEDGE` adapter is the documented extension point that would relax it. See ADR-0034, ADR-0038,
ADR-0018.
_Avoid_: exclusivity (reserved for ADR-0038's one-process-per-account invariant), symbol
allocation, sharding, routing (the `StrategyHost` wrapper's per-strategy tick filtering is a
*delivery* concern and holds whether or not symbols overlap).

**Exchange** *(Protocol)*:
A **thin boundary adapter** translating venue ↔ our types: `place`/`cancel`/`fetch_*` and
emitting raw [[ExecutionReport]]s. Owns no saga. A failed `fetch_*` never answers as truth (the
[[Connectivity guard]]), and the grain decides how: `fetch_order` returns a [[Failed read]] —
never a view — because the reconciler behind it drives a worklist and acts on *which way* the
read failed; `fetch_account_state` reads one grain with nothing behind it to spare and collapses
both to `None`. **Composed of its two anchors** — [[Order anchor|OrderAnchor]] and
[[Account anchor|AccountAnchor]] — plus what answers for the venue itself: the lifecycle
(`start`/`run`/`stop`) and the two static declarations (`account_spec`, `instrument_specs`). An
*adapter* satisfies the whole seam; a *caller* below the runner is constructed against the anchor
it reads. Impls: [[Paper exchange|PaperExchange]], `HyperliquidExchange`; the seam
**accepts N** — each real venue is a self-contained [[Venue adapter]] (two ship only to prove the
seam). See ADR-0011, ADR-0015, ADR-0031, ADR-0034.
_Avoid_: broker, venue client, gateway (fine informally).

**Order anchor** / `OrderAnchor` *(Protocol)*:
The half of [[Exchange]] keyed by [[Client order id|cloid]] — `place`, `cancel`, `fetch_order` —
and the seam the order grain is constructed against: the [[ExecutionManager]] sends on it, the
[[Reconciliation|Reconciler]] reads back on it, and the ExecutionManager never touches the
account. Commands and a query together rather than split again, because a placement's outcome is
*learned by reading it back*: one anchor, two halves of one loop. See ADR-0011, ADR-0015, ADR-0034.
Since #242 `fetch_order` takes an `OrderRef` rather than a bare cloid. The ref adds the symbol,
the venue's oid, and the ack time, which the read needs once the venue has dropped the order
record and only the fill history is left (ADR-0011 inv 2).
Since #354 `cancel` takes the same ref, and the ref also carries the saga's creation time. A
cloid can name more than one venue order across lives of the account. So a read or a cancel
goes by the oid once the saga holds one, and before that a read refuses a record the venue
placed before the saga existed (ADR-0011 inv 2, invariant 12).
Since #460 `cancel` takes a list of refs. A single cancel sends a list of one, and a cancel all
is one call that a venue can send as one batch (ADR-0055).
Since #478 the ref also carries the size the saga asked for. A venue that shrank a reduce-only
order reports it `filled` for less, and only the asked size shows the cut part (ADR-0057).
Since #629 an IOC order the venue filled only in part reads the same way.
Since #642 the Reconciler also sends on it, to cancel a [[Stray order]]. That cancel writes no
saga, so the [[ExecutionManager]] stays the one saga writer. To find a stray, the Reconciler reads
the open-order list on the [[Account anchor]].
Since #468 `fetch_open_orders()` lists every order resting in the account, ours or not. Paper
answers it. Hyperliquid answers it from #470 on.
_Avoid_: order API, order client (the anchor is what makes it one seam, not the verb shapes).

**Venue order** / `PlaceOrder`:
The order [[Order anchor|`OrderAnchor.place`]] takes: a `LimitOrder`, whose price is always set,
or a `MarketOrder`, which has no price. `place_order_of` builds it from the [[Order saga]]. So
the type checker proves that no venue reads a price from a market order (#513).
_Avoid_: order request (a [[Signal]] is the request).

**Account anchor** / `AccountAnchor` *(Protocol)*:
[[Order anchor]]'s peer one grain up: the half of [[Exchange]] keyed by the **account** —
`fetch_account_state` (the snapshot every cycle of [[Ledger reconciliation]] is anchored on) and
`verify_account_mode` (whether that snapshot's account-grain figures still mean what they meant at
boot, [[Account abstraction mode]]). The mode guard sits *on* the anchor rather than beside it
because it is a statement about this snapshot and nothing else. Its one caller is live-only, but
**both adapters answer it** — the cycle is constructed on every path and scheduled on one, so
paper answers permanently (`None` and `VERIFIED`) rather than being withheld from the seam. See
ADR-0034, ADR-0043, ADR-0046.
_Avoid_: account API, balance client; **[[Reconciliation]]**'s anchor unqualified (that one is the
cloid).

**Venue adapter**:
The self-contained per-venue module that packages a venue's [[MarketFeed]] + [[Exchange]] +
[[Instrument spec]] sourcing + its `*Config`. Tickwright runs **one venue per process** — scaling to
N exchanges is **N processes**, one per venue, never one engine routing across venues — so venue is a
deployment fact and instrument identity stays symbol-scoped (see [[signal_id]]). Adding an exchange
is an additive adapter module plus a process, never a core change. See ADR-0031, ADR-0032.
_Avoid_: plugin, connector, driver (fine informally); do not imply a runtime registry — wiring is an
explicit [[Composition root]].

**ExecutionManager**:
The single engine-internal orchestrator (not a Protocol) that owns the [[Order saga]]: it
subscribes to [[Signal]]s and [[ExecutionReport]]s, assigns the [[Client order id|cloid]],
checkpoints, drives the FSM, and publishes canonical `OrderEvent`s. The saga is written once and
serves every [[Exchange]]. See ADR-0015.
_Avoid_: execution engine (fine informally), order manager, router.

**ExecutionReport** vs **OrderEvent**:
The two event layers. An **ExecutionReport** is a *raw venue fact* the [[Exchange]] emits
("venue acked/filled/rejected cloid X"). An **OrderEvent** is the *canonical saga transition*
the [[ExecutionManager]] publishes after applying that fact. Both are **typed variant classes**:
`ExecutionReport` splits into `OrderStatusReport` + `FillReport`; `OrderEvent` is one class per
saga transition (`OrderPlaced`/`OrderSubmitted`/`OrderLive`/`OrderPartiallyFilled`/`OrderFilled`/
`OrderDenied`/`OrderRejected`/`OrderFailed`/`OrderCancelled`). See ADR-0015, ADR-0025.
_Avoid_: using them interchangeably — one is venue truth, one is engine state.

**Signal**:
An [[Event]] a [[Strategy]] emits expressing an order intent. Typed variants: **`PlaceSignal`**
(side, qty, price, MARKET/LIMIT, GTC/IOC, `post_only`) and **`CancelSignal`** (its own seq'd
[[signal_id]] plus a `target_signal_id` naming the order to cancel — the strategy references the
`signal_id` it emitted, and the engine re-derives the [[Client order id|cloid]]). A
**`CancelAllSignal`** has its own seq'd [[signal_id]] and a symbol, and no target. It cancels the
strategy's earlier orders on that symbol (ADR-0055). A strategy can cancel only its own orders. A
`CancelSignal` whose target another strategy placed changes nothing, and the engine reports it as a
strategy bug (#740). A `CancelSignal` takes its symbol from its target, so the bus keeps it in
order behind the place it cancels (#741). Each carries a
deterministic [[signal_id]] so replays converge; the [[ExecutionManager]] consumes signals and
turns each into an order saga. See ADR-0026.
_Avoid_: order request, command (the bus has no command pattern — a signal is just an event).

**signal_id**:
The deterministic identity of a [[Signal]], `{strategy_id}:{symbol}:{seq}` with `seq` a
strategy-owned monotonic counter resumed on restart from the saga-store high-water mark —
never the snapshot (ADR-0016). The engine's saga and dedup are keyed on it. **Must be a
pure function of strategy state — never random.** The `SignalId` value object (`domain/ids.py`)
is the single owner of this format: `Signal.signal_id` composes it (`render`) and seq
high-water recovery reads it back (`parse`), so the wire form and the recovery read can never
drift. See ADR-0006. The store also keeps a per-strategy seq record that only goes up. The
[[SignalEmitter]] writes each seq there before it publishes the signal. Each order write also
raises it to the order's place and cancel seqs. So the record is never below any stored order,
and the high-water is the record alone (#734). A restart never reuses a sent seq, even one the
crash left unhandled (ADR-0016, ADR-0055). `Order.consumed_seq` is the higher of the order's place
and cancel seqs. An `Order` refuses a malformed id with `InvariantViolation` when it is built or
gets a cancel, because each write reads the seq from it (#734).
_Avoid_: signal uuid, request id.

**SignalEmitter**:
The strategy-author's helper (`domain/emitter.py`) that owns a [[Strategy]]'s monotonic
`seq` counter and builds/publishes its [[Signal]]s (`place`/`cancel`/`cancel_all`, clock-stamped,
returning the [[signal_id]]). Concentrates the one piece of strategy mechanics that is a
correctness spine — never reusing a [[signal_id]] across restart — so it is not each author's problem. A strategy
**composes** an emitter (holds one as a field); it is never a base class, because the [[Strategy]]
seam is satisfied by shape, not inheritance (ADR-0032). The engine's `set_next_seq()` (ADR-0016)
sets the counter through it. The [[Composition root]] builds each strategy's emitter with
`Engine.emitter_for(strategy_id)` and passes it to the constructor, like the [[Portfolio]]. The
strategy takes its `strategy_id` from the emitter. So no strategy wires the seq record itself (#442).
_Avoid_: strategy base class, signal factory.

**Client order id** / `cloid`:
The exchange-facing order identity (Hyperliquid `cloid`: a 128-bit hex string), derived
deterministically from [[signal_id]]. Stable handle for cancel-by-cloid and reconciliation
matching. The engine — not the venue — is the dedup authority. See ADR-0006.
_Avoid_: order id (reserve that for the exchange-generated id), oid.

**Clock**:
The injected source of all time — reads (`now`/`timestamp_ns`), waits (`sleep`), and timers.
Engine code never touches `asyncio.sleep` or `time.time()` directly. `LiveClock` uses the
wall clock and real async waits; `ManualClock` advances virtual time explicitly so tests are
deterministic and never sleep. Canonical timestamp is UTC epoch nanoseconds. See ADR-0005.
_Avoid_: timer, scheduler (those are facets of the Clock, not separate concepts).

**Store** (durable store) *(Protocol)*:
The system-of-record behind the [[Cache]] and the [[PortfolioProjection]]: holds order saga
records (keyed by [[Client order id|cloid]]), [[Strategy]] snapshots, the kill-switch state, and
the accounting ledger — [[Position]] rows keyed by `(strategy_id, symbol)`, a single [[Account]]
row, and one funding watermark per symbol. Ledger rows are **current-state, upserted in place**
(recovery is a read, never a replay), and a ledger mutation is written in **one transaction with
the order checkpoint** it belongs to. Impls: `SQLiteStore` (default, zero-setup) +
`PostgresStore` (production parity).
One engine owns a store at a time. The engine takes the store's exclusive lock before it writes
anything, and a held lock faults the run. The lock ends at `close()` or when the holding process
dies, so a crash never leaves it stuck. See ADR-0052.
Paired with the [[EventBus]] backend — InMemory+SQLite or Kafka+Postgres. See ADR-0019, ADR-0043.
_Avoid_: database, persistence layer (fine informally), repository.

**Cache**:
The in-memory read-model of current order/position state — a **write-through projection** of
the durable order store, not the source of truth. Rebuilt from the store on restart. Answers
"what is true now"; the store answers "how did we get here." See ADR-0009.
It holds only working orders. A lookup for a finished order reads the store (#728).
_Avoid_: source of truth, database (the durable store is the truth; the cache projects it).

**Checkpointer**:
The engine-internal owner of a [[Store]]'s **two** read-models — the order [[Cache]] and the
[[PortfolioProjection]] — and of the ordered writes that move them. It **builds** both from one
store, so the identity the fill's single transaction rests on (`store is cache's is
portfolio's`, ADR-0043 §4) is a constructor fact rather than a convention a wiring site has to
remember; it holds the run's [[Clock]] for the same reason, so a saga's event stamps and its
durable stamps share one timeline. Three verbs, each a rule a caller could otherwise invert:
the atomic fill write, the narrow non-fill checkpoint, and [[Recovery]]'s ledger-before-order-cache
order. It lends the two projections out for **reads** — the [[Reconciliation|reconciler]]'s
worklist, the [[ExecutionManager]]'s saga lookups, the scoped [[Portfolio]] facade — and owns
only what writes them. Introduced by issue #213.
_Avoid_: unit of work, transaction manager (it sequences writes, it does not open transactions —
the [[Store]] owns those), repository, read-model registry.

**Recovery** (snapshot-plus-reconcile):
On restart: restore the [[Cache]] from the durable store, [[Reconciliation|reconcile]] each
non-terminal order by [[Client order id|cloid]] against the venue, resume sagas. Event replay
is **not** the recovery path — only idempotent event *application* converges. See ADR-0009.
_Avoid_: event replay, event sourcing (those are a deferred audit capability, not recovery).

**Reconciliation**:
The healer that periodically compares local order state against the venue's truth and applies
the difference, in two phases (startup mass-rebuild, continuous loops) and two cadences (fast
in-flight check, slower open-order/ghost reconcile). The correctness net under at-least-once
delivery and crash recovery. Anchored on the **cloid**; its economic sibling is
[[Ledger reconciliation]], a separate cycle on a separate anchor. See ADR-0011.
_Avoid_: sync, refresh, polling (those undersell the heal-against-truth role).

**Ledger reconciliation**:
[[Reconciliation]]'s economic sibling — the [[PortfolioProjection]]'s own healing loop, anchored on
the venue's **account/position snapshot** rather than on a cloid, and **live-only** (paper has no
venue to heal from). Splits by tier: **Tier-1** divergence (the accumulated ledger) heals through a
[[Synthetic event]] on the same idempotent apply path *and* alerts; **Tier-2** divergence (recomputed
valuations) only ever alerts, inside a band scaled by the notional the quantity's mark-sensitivity
flows through (`VALUATION_DIVERGENCE`). Per-strategy attribution is **never** reconciled — the venue
has no per-strategy truth — so the residual lands in the unattributed partition and Σ holds by
construction. The [[Connectivity guard]] applies unchanged, plus one of its own: the
[[Account abstraction mode]] is re-verified before any cash heal, and a changed *or unverifiable*
mode **freezes** the account-grain cycle (`ACCOUNT_MODE_UNVERIFIED`) rather than faulting. See
ADR-0034, ADR-0040, ADR-0046, ADR-0044.
_Avoid_: portfolio sync, PnL refresh; **[[Reconciliation]]** unqualified (that one is the order
saga's, on a different anchor with a different freeze grain).

**Ledger reading** (`LedgerReading`):
The ledger's **whole side of one [[Ledger reconciliation]] pass**, folded in one call — the name the
comparison's venue side always had as its account snapshot and its own side did not. Carries the
[[AccountView]] plus one `SymbolValuation` row per symbol, with every account-grain figure the
cycle compares on it (net size, unrealized PnL, notional, margin used, maintenance margin), and each
mark's **stamp** and **price**. It owns the cycle's one **held-ness** predicate,
`holds(symbol)`, which reads the row's **net** so that flat and absent are one state at both tiers.
Deliberately **not** the leverage book: that is configuration resolved at startup, which no fill
can move, so it is not part of one-fold-per-pass. A row does report the leverage pair its figures
were valued against, the same reported input a [[PositionView]] carries. Taken once is the point —
the pass *writes*, and equity is `cash + Σ uPnL`, so a second reading after the heal reports the
venue as disagreeing by exactly the amount the cycle just moved. A **reading**, not a snapshot or a
view: those are the [[Portfolio]] seam's words for what a strategy is handed, and this is the engine
concrete's wider surface, read by one caller for one comparison. See ADR-0034, ADR-0041 §8.
_Avoid_: portfolio snapshot / account view (those are the [[PositionView]]/[[AccountView]] the seam
hands a strategy), ledger state, bundle.

**Connectivity guard** (never-`[]`):
The invariant that a failed venue read returns a [[Failed read]] — never a view, never `[]`; on
one, [[Reconciliation]] **freezes** and removes nothing. An outage must never be misread as "all
orders vanished." The value reads as *no truth to compare against*, which an outage is one route
to: on the account pull [[Ledger reconciliation]] anchors on, the paper exchange answers `None`
**permanently and without failing**, holding no account state to report — same freeze, different
route, and the only value that stays fail-closed if a paper ledger cadence is ever wired by
mistake. Bounded by [[Permanent refusal]], which is the one venue answer this must *not* carry.
See ADR-0011, ADR-0048, ADR-0049.
_Avoid_: empty result, no orders (the whole point is that these differ from a failure).

**Failed read** (`VenueReadFailure`):
The three-member vocabulary the [[Connectivity guard]] answers with, and the whole of what a
caller needs to decide **how much** one order's failure costs. `SEND_FAILED`: no body arrived,
so the venue may be unreachable — the pass stops, since every order behind this one would pay a
30s request timeout to learn the same thing. A body the venue did not send counts as no body.
An HTML page from a proxy is one, at any status. It means the venue was not reached (#720).
`UNREADABLE_BODY`: a body arrived and could not be read, from a venue that is up and answering at full speed — that order alone is skipped, its
per-cloid span runs, and the pass carries on. `RATE_LIMITED_IP`: the venue answered HTTP 429
because this IP is over its rate limit. Every other read would be refused too, so the pass stops,
as on `SEND_FAILED` (ADR-0056). All are still "not venue truth"; none is ever a view. The span is what makes the durable case escape the transient verdict: staying unreadable
across `unreadable_grace_seconds` of waiting is the more-than-one-sample a [[Permanent refusal]]
cannot be told from otherwise, and spending it raises `VenueReadUnresolvable` — never a terminal
state invented for an order whose body was never read. Measured in **wall-clock and never in
reads**: the three drivers poll 5s, 30s and the startup barrier's backoff apart, so a count
would buy a different amount of waiting under each. See ADR-0049 §4.1, ADR-0048.
_Avoid_: `None` read, failed request (the first names the old single sentinel, the second is
what an operator sees on either member); unreadable-read *budget* (says count where the unit is
time).

**Permanent refusal**:
A venue answer that is understood and cannot be represented — a fill fee settled in a token
other than USDC, against money that is a bare `Decimal` with USDC implicit (ADR-0029). Named
against the two *transient* failures beside it, a dead transport and an unreadable body, which
the [[Connectivity guard]] answers with a [[Failed read]] and a retry at the next deadline. The
venue has already stored the fact, so a retry re-reads it identically forever: answered as
transient it would freeze the reconcile cycle permanently and silently. It refuses as
`VenueFactUnsupported`, deliberately outside the `UNREADABLE` vocabulary every transient guard
catches, and **faults** the engine — the one condition an operator, not a deadline, has to
resolve. Its sibling `VenueReadUnresolvable` faults for the same reason with less knowledge:
nothing was ever read there, and the permanence is *inferred* from a spent budget rather than
observed in one sample ([[Failed read]]). See ADR-0048, ADR-0049, ADR-0036.
_Avoid_: parse error, bad response (both read as the transient case this exists to be distinct
from); hard failure (says how loud, not why it cannot be retried).

**Ghost** / ghost-reconciled:
An order absent from the venue continuously across the grace window. Only after a fill-history
cross-check (it may have filled) is it resolved: `REJECTED` if truly gone, `FILLED` if fills
are found. A ghost is an *order* the reconciler removes — distinct from a duplicate/stale
*fill*. See ADR-0011.
_Avoid_: orphan, stale order, dead order.

**Recent-order protection window**:
The second clause of ADR-0011 invariant 3: ghost evaluation is skipped for a resting order whose
last saga event is fresher than the window (default ~30s) — the grace clock never arms — so a
just-acked order the venue's open-orders snapshot has not yet propagated is never raced onto the
ghost path. The fill-history cross-check still runs inside the window, so a recent order that
filled heals immediately. Phase-neutral, like the grace window it fronts: every phase that reads
an absence goes through the same [[Ghost gate]], the startup mass-rebuild included. Inert at boot
all the same — `Cache.rebuild()` clears event recency, so a recovered saga has none to be fresh
by and the grace window is boot's only guard. See ADR-0011 (invariant 3, as amended).
_Avoid_: cooldown, debounce (those undersell the race-the-venue guard).

**Ghost gate**:
The `engine/ghost_gate.py` module that owns ADR-0011 invariant 3 in full: the [[Recent-order
protection window]] pre-filter in front of the grace window, ruling on one absent resting order
with a single verdict — protected, waiting, or [[Ghost|ghost]]. A pure decision object (no bus,
clock, or telemetry) composing the grace-window tracker, so the "is it a ghost yet?" timing rule
reads in one place rather than smeared across the reconciler. See ADR-0011.
_Avoid_: throttle, filter (too generic — this is the specific two-phase ghost-timing rule).

**Stray order**:
A venue order that rests under a cloid whose saga is terminal, any terminal but `DENIED`. It is
the opposite of a [[Ghost]]: the venue works an order the books call finished. A late send can
make one, for example a send from a previous life that lands after boot resolved it `FAILED`.
The open-order cycle finds it and cancels it by oid. The saga stays terminal, and its fills are
logged but never booked. [[Ledger reconciliation]] books any position it left as unattributed
(ADR-0063, #642).
_Avoid_: orphan, stale order, zombie order.

**External order**:
A venue order the engine did not place. Its cloid is unknown to the books, or it is an earlier
life's order under a cloid a saga holds. That shows as a record older than the saga (invariant
12). A saga with an oid reads by it, so any other oid listed under its cloid is external (#354).
A saga with no oid reads each listed oid, and the age check runs on each read (#652). An earlier
life's order placed within the skew allowance passes that check, so it is cancelled as a stray.
A `DENIED` saga's cloid on
the venue is external too, since that saga never sent. The engine logs it and never acts on it. Only an
operator `cancel-all` or `flatten` may cancel it. See ADR-0011, ADR-0052, ADR-0063.
_Avoid_: foreign order, unknown order.

**Synthetic event**:
A lifecycle [[Event]] the reconciler generates (a healed fill, a ghost rejection) rather than
the venue pushing it. Carries a deterministic id and a `reconciliation` flag so it is
idempotent on replay and auditable as reconciler-sourced. See ADR-0011.
_Avoid_: fake event, manual event.

**Paper exchange** / `PaperExchange`:
The in-process deterministic `Exchange` impl and the default v1 target. Holds a book of resting
LIMIT orders, fills MARKET on receipt against the latest [[MarketTick]], re-checks limits each
tick. It also stamps each fill's [[Fee]], computed after matching from the instrument's rates —
so the [[Fill model]] still emits price + quantity only. It generates [[Funding]] in `run()` at
the venue's schedule, because paper has no venue to ask. It holds no position, cash or equity
state: those live in the [[PortfolioProjection]], so `fetch_account_state` answers `None` always.
See ADR-0012, ADR-0036, ADR-0037, ADR-0013.
_Avoid_: simulator, mock exchange, backtester (it is a live/paper venue, not a backtest engine).

**Fill model**:
The swappable seam deciding whether/at what price an order fills inside the [[Paper exchange]].
`ImmediateFillModel` (default) is deterministic, optimistic, zero-slippage, full-fill;
`StochasticFillModel` adds seeded-random queue/slippage/partials/latency. Both take an injected
RNG and [[Clock]], so fills are deterministic in tests. See ADR-0012.
_Avoid_: matching engine (fine informally), execution model.

**PreTradeGuard** *(seam)*:
The thin pre-trade check the [[ExecutionManager]] runs before placing: min-notional,
quantity/price validity, [[Kill-switch]]. Failure → `DENIED`. Impls: a real guard + `NoopGuard`.
The real guard also checks the optional [[Pre-trade limits]]: max order size, max order value,
max position, and the rate cap. `NoopGuard` checks none of them, so any limit with it refuses to
start. It is **not** a RiskEngine. It judges one order at a time. It never closes a position, and a
broken cap never trips the kill switch. Portfolio risk is deferred. See ADR-0017, ADR-0026,
ADR-0051.
_Avoid_: risk engine, risk manager (those imply the deferred portfolio-risk surface).

**Pre-trade limits**:
Four optional caps the real [[PreTradeGuard]] checks before an order is sent. Max order size in
coins, max order value in USD, and max position in coins are set per symbol. Max orders per time
window, the rate cap, is set for the whole engine. Each cap is off unless the user sets it. An order that breaks a
cap is `DENIED` with a reason that names the cap, and nothing else happens. The position cap
measures the worst-case position if same-side open orders and the new order all fill. ADR-0051
holds the formula. An order that only reduces that worst case, without crossing zero, skips max
order size and max order value. It is still checked against max position and the rate cap. A
[[Reduce-only order]] skips max position too, and a [[Flatten]] order skips every cap (ADR-0058).
_Avoid_: risk limits (implies the deferred RiskEngine), circuit breaker (a breach never trips the
[[Kill-switch]]).

**PreTradeReading**:
The snapshot the [[PreTradeGuard]] judges an order against, for one symbol and one side. It holds
the [[Account net size]], the unfilled remainder of same-side open orders, and the latest mark with
its time. The [[Checkpointer]] builds it. The [[ExecutionManager]] passes it into each check. It
makes no judgment itself. See ADR-0051.
The latest mark is the newest one the feed has published, even if the bus has not delivered it yet.
A mark waiting in the bus queue is not stale. Its age is measured at check time, just before the
send (#714).
_Avoid_: exposure, risk view.

**Kill-switch**:
A **global, halt-only** flag on the [[PreTradeGuard]]: tripped, every new strategy order is `DENIED`
(never sent) while resting `LIVE` orders are left untouched ([[Cancel all]] and [[Flatten]] are
separate operator actions). A strategy's [[Reduce-only order]] is denied too. A flatten order is
never denied by it. Flatten trips it before it sends anything, so the next boot comes back halted
(ADR-0053). Tripped **manually only**
(`trip_kill_switch(reason)` wired to `SIGUSR1`, reset to `SIGUSR2`; automatic circuit-breakers
deferred), and **durable/sticky** — persisted to the [[Store]] and restored on restart, cleared only
by an explicit reset, so a halt outlives a crash. See ADR-0026.
_Avoid_: circuit breaker (implies the deferred automatic-trip policy), panic button (it does not flatten).

**Cancel all**:
An action that cancels every resting order in its scope and sends no trade. The operator's scope
is the whole account, including orders placed by hand at the venue. A strategy's scope is its own
orders. The operator runs it as a one-shot command with the engine stopped (ADR-0052). A strategy
sends one cancel all per symbol. It cancels only the orders it sent before that signal
(ADR-0055). Operator cancel all is done when a final venue read finds no resting order. If orders
remain, it cancels them once more, then exits 1 if any still rest (ADR-0060). Operator cancel all
is built on paper (#468) and on Hyperliquid (#470). On Hyperliquid it covers perp orders on the
first perp dex. It leaves spot orders resting and names each one (ADR-0052). A strategy's cancel
all is built (#464). A redelivered one sends no cancel twice. A newer one sends the cancel again for
an order still open, so a second cancel all is how a strategy retries. The kill switch does not
block it (ADR-0055).
_Avoid_: flatten (that closes positions), mass-cancel.

**Flatten**:
An operator action that closes every open position in the account to zero size, including
positions the engine did not open. It runs after [[Cancel all]], so no resting order can fill and
reopen exposure. Like cancel all, it is a one-shot command with the engine stopped (ADR-0052). A
strategy never flattens. It exits its own position with a [[Reduce-only order]]. Flatten sends one
reduce-only market order per symbol at a time, sized to the venue's position, once the books match
it. After each one, it reconciles and sends another until the venue is flat. It gives up after 3
attempts in a row that fill nothing (ADR-0056). After an attempt that fills nothing, it waits 2
seconds. A venue rate limit does not count as such an attempt. Flatten waits 10 seconds and tries
again, with no cap. On Hyperliquid, a close rejected as too far from the oracle does not count
either, for up to 5 minutes. Flatten waits 2 seconds and tries again. A fill restarts the 5
minutes. After them, the reject counts (ADR-0056, #619). Any other refusal counts as an attempt
that fills nothing. Before a refused or
dead attempt counts, flatten looks up its order by cloid. One read with no record is not proof, so
the next attempt waits for the in-flight verdict (ADR-0011). That verdict and the wait start when
the attempt ends and run at the same time. The next attempt goes when both are done, with a new
seq. With the defaults the verdict takes about 15 seconds, so after a refused or dead attempt the
real gap is about 15 seconds, not 2 or 10. All symbols close at the same time, each with its own
order (ADR-0056). The order is priced like any market order, with the same slippage bound
(ADR-0056). On Hyperliquid that bound is capped by the mark, so a stale trade cannot widen it
(ADR-0059). The run starts the feed for its prices. Live, the feed also subscribes to every symbol
the account holds. Under replay, it plays the whole file first, so a paper flatten fills at the
last row's price (ADR-0059). It is owned by the reserved id `__operator__`, not by a strategy.
Its fills split pro rata over every [[Position]] partition of the symbol, so each strategy reads
flat (ADR-0054). When no order can close a strategy's leftover, it moves into the unattributed
partition at the strategy's entry price. A failed venue read also counts as an attempt that fills
nothing (ADR-0060). A read in the close loop refused for a rate limit does not count. It waits
like an order.
Flatten waits for each close's saga to end before it sends the next. A reconcile pass that reads
the venue but leaves the saga open does not count either, for at least 5 minutes. The wait is
longer when the reconcile windows are longer, such as the ghost grace. Flatten logs
`flatten.verdict_wait` when it starts. After the wait, each such pass counts as an attempt that
fills nothing (ADR-0060, #630).
Flatten is done only when the venue holds no resting order and no position. The fill split is built
(#471). #472 built one attempt per symbol on paper replay. A symbol the feed never priced gets no
order, and the final read reports it. #473 built the size check before an order, and #475 added
the account pass to it. #474 built the resume after a crash. #475 runs flatten on Hyperliquid. Each close takes a new seq.
_Avoid_: close out, liquidate (that is the venue's forced close), panic sell.

**Reduce-only order**:
An order that may only shrink the account's net position toward zero, never grow it or flip its
side. The venue checks it against the account net, not a strategy's partition. The guard denies a
strategy's reduce-only order unless it shrinks that strategy's own position. An order larger than
the net is shrunk to it, and the cut part ends `CANCELLED`. With nothing to reduce, it is rejected.
A resting one shrinks as the position shrinks and is cancelled when the position closes. Under the
min notional, $10 on Hyperliquid, it is rejected unless it closes the whole net. Paper copies the Hyperliquid rules (ADR-0057). It
skips the size, value, and position caps, but not the rate cap (ADR-0058). A strategy sets it with
`reduce_only=True` on `SignalEmitter.place()`. Both venues get the flag. Paper applies the
placement table. Both venues end an order shrunk at placement `CANCELLED`. Paper re-checks its
resting orders after every fill. On Hyperliquid, reconcile ends a shrunk order `CANCELLED` once its
fill total holds for one open-order interval. A resting order takes the same path.
_Avoid_: close order, exit order.

**Cut part**:
The part of an order the venue will never fill, because it ended the order short. Two kinds of
order have one. A [[Reduce-only order]] the venue shrank to the net has one (ADR-0057). So does an
IOC order the book could fill only in part (#629). The venue calls the order done, but the saga
still asks for the full size. So the cut part ends `CANCELLED`, with the fills kept. Any other order
the venue calls done filled in full, and a short fills read means a fill is missing.

**Exit run**:
A one-shot run of `tickwright cancel-all` or `tickwright flatten`, with the engine stopped
(ADR-0052). It is the same [[Engine]] process with an exit job in place of the strategies. It takes
the store lock, boots and reconciles like a normal run, does its one job, and exits 0, 1, or 2
(ADR-0060). The job is `OperatorCancelAll` or `Flatten`. See `docs/module-maps/safe-exit.md`.
`OperatorCancelAll` is built on paper (#468). `Flatten` is built on paper replay (#472).
_Avoid_: exit mode, maintenance run.

**Split basis**:
The partition sizes of a symbol, read when a [[Flatten]] order is placed and stored on that order
in its `PENDING` write. Every fill of the order splits pro rata against it, including a fill
booked by [[Reconciliation]] after a crash (ADR-0054, ADR-0056).
_Avoid_: snapshot (that is a strategy's state bytes).

**Figure**:
One numeric value as an outside source *reports* it — a venue response body, a replay row —
before it is a domain quantity. A figure is unreadable, and therefore a failed read at whatever
grain read it, unless it is an exact number: `Decimal("nan")`/`Decimal("Infinity")` construct
cleanly, and a figure re-typed as a JSON *number* has already lost digits and scale to `float`
in `json.loads` before any parse of ours sees it, so neither is caught by the
absence of an exception. The universal half of the guard is `domain.exact_figure`; what a
figure may be *encoded* as is each venue's own contract (Hyperliquid: a decimal string, in
`venues/hyperliquid/reading.py`). See ADR-0029, ADR-0011 inv 1.
_Avoid_: value, amount, number (all read as "the quantity we hold" rather than "what the venue
said"). A figure is the *reported* form; the `Decimal` it becomes is a domain quantity.

**Quantization**:
Rule-based rounding of an order's price and size at the boundary, so the venue never silently
rejects it: size rounds **down** to `sz_decimals` (rounds-to-zero → `DENIED`), price rounds
toward the passive side under the sig-figs ∧ decimals rule (Hyperliquid has no fixed tick).
Uses [[Instrument spec]]s. See ADR-0017.
_Avoid_: rounding (too generic), tick size (Hyperliquid price granularity is
significant-figures-based, not a fixed grid).

**Instrument spec**:
The minimal per-symbol metadata the guard and [[Quantization|quantizer]] need — `sz_decimals`,
`max_decimals`, optional `max_sig_figs`, min-notional — from config (paper) or the venue meta
endpoint (Hyperliquid). **Sourced by the
[[Venue adapter]]**, exposed via the [[Exchange]] Protocol, and wired into the guard by the
[[Engine]] at startup, so the guard stays venue-agnostic. Not a full instrument provider. See
ADR-0017, ADR-0031.
_Avoid_: instrument, contract definition (we model only these few fields).

**MarketTick**:
The immutable [[Event]] a [[MarketFeed]] emits — a **last-trade tick** carrying `price`, `size`,
`aggressor_side`, and the venue `trade_id`, sourced from Hyperliquid's `trades` channel; the only
market input the [[Strategy]] and [[Paper exchange]] consume in v1. Single-price: the
[[Paper exchange]] fills MARKET at the latest price and a LIMIT when a tick crosses it. Prices and
sizes are `Decimal`, never `float`. See ADR-0027, ADR-0029.
_Avoid_: quote, bar, candle (v1 has only ticks — a `MarketTick` is a trade tick, not a quote; bars
are a strategy-internal aggregation, not an engine type — ADR-0027).

**MarkTick**:
The immutable [[Event]] a [[MarketFeed]] emits carrying only a symbol's **mark price** — defined
here, having no entry of its own: the venue's robust-median valuation price, distinct from the
last-trade [[MarketTick]] price. It is the input the
[[PortfolioProjection]] recomputes Tier-2 valuations from (unrealized PnL, equity, margin, effective
leverage, liquidation price); **never a fill input** and **never seen by a [[Strategy]]** in v1
(reached only through the [[Portfolio]] seam). Provenance differs by deployment, compute does not:
live carries the venue mark (`activeAssetCtx`), paper and replay carry the **last-trade proxy** (the
latest [[MarketTick]] `price`), so there is one mark per deployment and no runtime fallback.
[[Conflation|Conflates]] last-value-wins per symbol like a [[MarketTick]] — on its own stream,
never against one; a stale mark **freezes**
at its last value, a wholly-absent mark makes the mark-dependent Tier-2 reads **`None`** (never a
fabricated flat). Prices are `Decimal`. See ADR-0039, ADR-0034, ADR-0027.
_Avoid_: oracle price (a different venue price — used for funding, not margining), mid, index price.

**Mark outage**:
A span in which a symbol the engine trades gets no new [[MarkTick]] for longer than
`mark_stale_after_seconds`. It starts with `feed.mark_stale` and ends with `feed.mark_resumed`,
which carries its length. It changes no order decision. See ADR-0039.
A mark too old for the account check (`mark_max_age_seconds`, 10 s) is not an outage. It only
holds back an account alert, counted on `suppressed` (ADR-0040 §6).
_Avoid_: feed down, socket dropped (a dropped socket that reconnects fast is not an outage).

**Conflation**:
Shedding stale market data under backpressure by keeping only the **latest value per stream per
symbol** — [[MarketTick]] and [[MarkTick]] are two streams, each last-value-wins **on its own**,
because a mark is not a later version of a trade and swallowing one for the other would stop the
account filling against a stream that is still arriving. The
live [[MarketFeed]] conflates at ingress (emitting a `feed.lagged` named event on each drop), never
the [[EventBus]]; it is **market-data only** — [[Signal]]s and order-lifecycle [[Event]]s are never
dropped — and happens **upstream of publish**, so both bus backends see the same stream. The
file-backed replay feed never conflates (replay must stay faithful). See ADR-0023.
_Avoid_: throttling, sampling, debounce (conflation is last-value-wins, not rate-limiting).

**Component lifecycle**:
The shared contract of every long-lived component (`MarketFeed`, `Strategy`, `Exchange`,
`Engine`): `async start()`/`stop()`, a `state` of `READY → RUNNING → STOPPED` plus `FAULTED`,
and `on_start`/`on_stop` hooks. `DEGRADED` is deferred. That pair is the shared *minimum*, not
the whole of any one lifecycle: a component running a loop of its own also has a **supervised
long-lived half** the engine's `TaskGroup` holds, so a failure in it faults the run instead of
killing a task nobody watches. Both `MarketFeed` and `Exchange` declare that half as a third
verb, `run()`. The runner creates neither `run()` until its `start()` returns, so `start()` must
return. It awaits `Exchange.start()` inline. It runs `MarketFeed.start()` as a task, so a stop can
cancel a slow connect (#604). `stop()` is
a request, not a proof: the runner ends every supervised half the same way, by cancelling its
task and waiting it out before the bus drains. A `run()` must let that cancellation through and
publish nothing after it. See ADR-0014, ADR-0024.
_Avoid_: service lifecycle, daemon (those imply separate processes — see [[Engine]]).

**Invariant violation** vs **handler error**:
The two error classes. A **handler error** (a `Strategy`/`Feed` handler raising on one event)
is logged with the correlation id and the component continues. An **invariant violation** (an
illegal saga transition, a failed checkpoint) is **fail-fast → `FAULTED` → crash-only**
restart. See ADR-0014.
_Avoid_: exception, crash (be specific about which class).

**Write verb** vs **restore constructor**:
The two ways an aggregate's state moves, and the reason [[Event]]s and value objects in `domain/`
carry **no `__post_init__`**. A **write verb** (`Order.apply`, `Position.apply`,
`Account.accrue_realized`) advances state from a fact in flight and is **where a precondition is
stated** — it raises an [[Invariant violation]] rather than admitting a value that would corrupt the
operation. Each rule attaches to the verb that cannot proceed without it, so a verb whose
preconditions are all owned upstream states none: `Account.accrue_realized` writes the cash line
**unconditionally**, because `Position.apply` already owns the key it would have deduplicated on.
A **restore constructor** (`Order.restore`, `Account.restore`,
`restore_position`) rebuilds persisted state
field-by-field and **deliberately bypasses those checks**, because a checkpointed row is the outcome
of transitions already adjudicated — re-adjudicating it would refuse to recover a correct saga.
`apply` guards the future; `restore` reproduces the past. Constructor-level validators are reserved
for **configuration chosen at wiring** (`StochasticParams`, `ReconcileConfig`), validated at its
declaration site in the config layer because there is no later operation to attach a rule to —
never on the domain dataclass a configured value is deserialized into ([[AccountSpec]],
[[Instrument spec]]): a knob's rule belongs to the config model that declares it
(`PaperExchangeConfig`, `AppConfig`), and a **venue-sourced** spec is a *report* of venue truth, a
fact in flight like any other. See ADR-0047, ADR-0014, ADR-0008, ADR-0043.
_Avoid_: validation, sanitization (name the verb that is guarded).

**Correlation id**:
A `ContextVar`-bound id auto-injected into every log line, in two scopes: a **run id** (per
process) and a **per-operation id** — the [[Client order id|cloid]] in a saga, the [[signal_id]]
in signal handling, a reconcile-cycle id during [[Reconciliation]]. See ADR-0020.
_Avoid_: request id, trace id (fine informally), session id.

**Named lifecycle event**:
A stable, documented telemetry name emitted as a structured record (`order.placed`,
`reconcile.frozen`, `ghost.reconciled`, …) — distinct from free-text logs. The catalog is a
**test-assertable contract**: a state-affecting path with no named event is a defect. Each name
declares its field set, so one name has one shape. Observability is a first-class priority of this
system. See ADR-0020.
_Avoid_: log message, log line (a named event is structured and asserted-on).

**Closed set**:
A vocabulary the engine branches on by member, with no member added at runtime: a seam Protocol,
the named-event catalog, `DivergenceField`, an `AppConfig` `Literal`. Each has a hand-written list
on the test side. That list must cover the set exactly, both ways, or a member nobody answers for
fails silently (#194). `tests/_support/closed_sets.py` is the one place the rule is written.
_Avoid_: enum (a closed set is also a Protocol or a `Literal`), registry (nothing is added at
runtime).

**Composition root**:
The single place that wires the engine: `build_engine(config)` reads the typed `*Config` objects and
constructs the concrete impls, which the [[Engine]] then receives already-built (the engine never
imports a concrete class). Impl selection is an explicit `match` over a small config discriminant —
adding an impl adds **one arm** at the top of the app, touching no adapter and no engine internal.
**No plugin registry and no discovery** (a deliberate non-goal). See ADR-0032, ADR-0021. Strategies
are the one exception to the `match`. Config names each strategy by import path, and the engine
imports that one class (ADR-0061).
The wiring itself is `assemble_engine(config, bus=, leverage=)`. It builds the engine with no
strategy registered. `build_engine` calls it. So do tests and the verify runner that register their
own strategies. Some parts reach more than one reader, like the latest-mark view (#714). A copy of
the wiring could hand two readers different ones.
_Avoid_: registry, plugin loader, DI container (implies the rejected runtime-pluggability surface).

**Dependency direction** (adapter isolation):
The inward ports-and-adapters rule: a central `domain` (events + seam Protocols + value types)
depends on nothing; concrete impls depend on `domain` only; the [[Engine]] depends on Protocols,
never on a concrete impl; **no adapter imports another adapter and core never imports an adapter.**
Enforced mechanically by an `import-linter` contract in CI — a cross-adapter or core→adapter import
**fails the build**, so decoupling is a gate, not an aspiration. See ADR-0032.
_Avoid_: layering, tidy imports (undersell the enforced boundary).

**Position**:
The per-`(account, strategy, symbol)` economic aggregate of one instrument's net exposure —
signed size, average entry, realized PnL, accrued fees and funding, cash impact (the exact
Tier-1 "ledger" it accumulates through an idempotent `apply`) — with unrealized PnL and notional
**recomputed from a mark**, never stored. The `account` is ambient (one per process, ADR-0038) and
`strategy` is nullable: **`None` is the reserved unattributed partition** holding flow the engine
never placed. A pure `domain` aggregate, the economic sibling of the [[Order saga]]. See ADR-0035,
ADR-0034, ADR-0038.
A [[Flatten]] fill is the one fill that books into more than one partition, the unattributed one
included. It is split pro rata so every partition of the symbol reaches zero (ADR-0054).
_Avoid_: holding, lot, order (the FSM saga is the [[Order saga]]).

**Account net size**:
How much of one symbol the [[Account]] holds, **signed** — `Σ(per-strategy signed size)` over
**every** [[Position]] partition of that symbol, the reserved unattributed one included. The
left-hand side of ADR-0034's bridging invariant `Σ(per-strategy signed size) = account net size =
venue szi`, and the one answer to "how much is held": a symbol traded to flat reports a **zero**
rather than dropping out, so "held nothing" stays distinguishable from "never traded". Linear and
summable, unlike PnL — which is why *this* is what reconciles against the venue and per-strategy
PnL never does. Computed by `domain.account_net_size` over whichever partitions the caller has
(the durable mass-read on recovery, the projection's map in flight). The [[Paper exchange]] reads
it for its funding notional because it holds no position state of its own; a live venue is asked
nothing, because a real one knows. See ADR-0034, ADR-0037, ADR-0043 §4.
_Avoid_: net exposure (the deferred RiskEngine's signed portfolio quantity — [[Notional]]),
position size unqualified (a *partition's* size is one term of this sum), venue size (the
right-hand side, which is the venue's own report and only equal by invariant).

**Account**:
One collateral pool's balances — `total = locked + free` — plus its **reported** margin, effective
leverage, and liquidation price recomputed from marks; the boundary reconciled against the venue's
account snapshot (the sole reconciliation anchor, ADR-0034). A **deployment fact**: one [[Engine]]
process trades exactly one, owned exclusively (ADR-0038). See ADR-0035.
_Avoid_: wallet, balance (a facet); not `eth_account.Account` (the signing library's unrelated type).

**Agent wallet**:
A key that signs orders for a master [[Account]] on Hyperliquid. It holds no funds and has no
positions of its own. Every agent wallet of one master trades that same [[Account]]. So a second
agent wallet never gives a second [[Engine]] its own account. A second account needs a new address
with its own key. Set through `account_address` (ADR-0021, ADR-0038).
_Avoid_: API wallet used as if it were a separate account, sub-account (a distinct venue
mechanism, signed through `vaultAddress`).

**Account abstraction mode**:
The venue-side setting that decides whether an [[Account]]'s spot and perps balances are separate
or pooled — and therefore **what the venue's perps account snapshot means**. Tickwright supports
**Manual/Standard only** (`userAbstraction` reading `default` or `disabled`), where the perps
clearinghouse *is* the account boundary; under `unifiedAccount` or `portfolioMargin` the same
snapshot reports only the collateral posted into perps, so equity and free margin read an order of
magnitude low. Not configuration — it is **read from the venue** and verified at boot, and again
before any Tier-1 cash heal. The guard **fails closed at both points**: at boot an unsupported *or
unreadable* mode refuses to start (`VenueAccountModeUnsupported` exits 2,
`VenueAccountModeUnreadable` exits 1 so a supervisor retries); in flight a mode that changed or
could not be verified refuses the heal, freezes the account-grain reconcile and alerts
(`ACCOUNT_MODE_UNVERIFIED`) — an unverified mode is never read as an unchanged one. A
[[Venue adapter]] concern that never reaches `domain`. See ADR-0046, ADR-0038, ADR-0034.
_Avoid_: margin mode (that is per-symbol cross/isolated — see [[Leverage]] & Margin mode), account
type, unified margin.

**AccountSpec**:
The venue adapter's **static declarations** about the [[Account]] it trades — the qualified
`account_id` (venue + network + venue-native identifier) and the `NET`/`HEDGE` netting semantics —
exposed on the [[Venue adapter]]'s `Exchange` seam beside the instrument specs and read once at
composition. `AccountSpec` is to [[Account]] as the instrument spec is to the instrument: static
declaration, never live balances. Carries **no collateral currency** in v1 (USDC is implicit,
ADR-0042 §2); on the paper venue the `account_id`'s label half comes from `PaperExchangeConfig`
(lowercase slug, no hyphen, so `paper-<label>` stays unambiguously two segments against live's
three). See ADR-0038, ADR-0042, ADR-0031.
_Avoid_: account config (it is adapter-authored, not operator-authored), account state/snapshot
(that is the venue's live truth the [[PortfolioProjection]] reconciles against).

**Portfolio** *(seam)*:
The pull-style read seam a [[Strategy]] queries for [[Position]]/[[Account]] state and its own open
orders — reads are
**synchronous method calls, never a PnL subscription** (ADR-0004). Four methods: `position(symbol)`
and `open_positions()` (frozen [[PositionView]]s — this strategy's **own** attribution beside the
whole-position economics), and `account()` (the account-wide shared pool, a frozen [[AccountView]]).
The fourth is `open_orders()`. It returns this strategy's orders that are not yet terminal. A
strategy reads it after a restart, because the startup barrier can settle an order before the
strategy subscribes. It refuses a read until the strategies start, so a read from the constructor
fails loudly instead of reporting no orders. It works from `restore()` onward.
**Scoped to the strategy at injection** (a per-`strategy_id` facade, like the `SignalEmitter`) and
**constructor-injected by the [[Composition root]]** — no `strategy_id`/`venue`/`account_id`
argument, no change to the [[Strategy]] Protocol. The unattributed partition (`strategy_id=None`) is
**off the seam** (engine/telemetry-only). Delivers ADR-0017's deferred positions-tracker; **not**
the portfolio-*risk* surface. See ADR-0041, ADR-0035.
_Avoid_: portfolio risk, RiskEngine (enforcement, deferred), position manager.

**PositionView** & **AccountView**:
The **frozen `domain` value snapshots** the [[Portfolio]] seam returns — read-only copies computed at
read time, **distinct from** the mutable [[Position]]/[[Account]] aggregates (which carry `apply()`
and move under the reader). Each is **internally coherent by construction** (all fields from one
`(position, mark)` read). `PositionView` carries **two grains** — the strategy's **own-attribution
slice** (size, entry, realized/unrealized PnL, fees, funding) and the symbol's **whole-position
economics** off the account-net `szi` (notional, leverage, margin mode, margin used, maintenance,
liquidation price, effective leverage, plus `mark_ts`), which coincide in v1 except under foreign
flow; `AccountView` carries the shared pool (equity, cash, total margin/maintenance, free margin,
effective leverage). The raw mark **value** is not exposed — only its freshness `mark_ts` (ADR-0039:
the mark is an accounting input, not a strategy signal). **Tier-1 fields are never `None`;
mark-dependent Tier-2 fields (and every account Σ with a mark-dependent term) are `Decimal | None`**
— `None` only when the mark is absent **and that field's own terms need it**, so a flat position's
valuations read `0` rather than `None` (a stale mark freezes; the strategy judges staleness from
`mark_ts`, ADR-0039); effective leverage is additionally `None` on a non-positive denominator.
`position()` returns `None` only for a never-traded symbol; a **flat-with-history** record reads
`size=0` with realized retained, its position-grain valuations degenerating (no liquidation price).
See ADR-0041.
_Avoid_: PositionSnapshot/AccountSnapshot (overloads `Strategy.snapshot()`), live view (they are
frozen), DTO.

**OpenOrderView**:
A frozen copy of one of the strategy's open orders, returned by `Portfolio.open_orders()`. "Open"
means not yet terminal, so a `PENDING` intent counts. The strategy knows the order by its
`signal_id`, the same id a `CancelSignal` targets. The view never carries a `cloid` or a venue order
id. See ADR-0041.
_Avoid_: Order (the mutable saga), open order snapshot.

**PortfolioProjection**:
The write-through projection of [[Position]]/[[Account]] state implementing [[Portfolio]] —
the accounting sibling of the [[Cache]]. Its **Tier-1** ledger is applied **synchronously on the
fill-apply path** (not a fill-bus subscriber); its **Tier-2** mark is fed by **subscribing to
[[MarkTick]]** into a private latest-value map (a non-accumulated cache, ADR-0039). Reconciled
against venue truth on live, rebuilt from the [[Store]] on restart. See ADR-0035, ADR-0034, ADR-0039.
_Avoid_: cache (that's the order read-model), ledger (reserved — the projection is never *a* ledger,
though one pass's read of its side is a [[Ledger reading]]), portfolio tracker.

**Realized PnL** & **Unrealized PnL**:
The two halves of a [[Position]]'s trade profit — **realized** is booked when a fill reduces or
closes exposure (`signed_closed_size × (exit − entry)` — signed with the closed exposure, so a short
closed below its entry books a profit; accumulated as Tier-1); **unrealized** is the open
exposure marked to a price (`signed_size × (mark − entry)`, Tier-2, recomputed each read from the
[[MarkTick]] mark). Both are **gross**: [[Fee|fees]] and [[Funding]] accrue on their own ledger
lines and are **never** folded in — a venue reporting them bundled is un-bundled at its
[[Venue adapter]]'s `Exchange` seam, so `domain` never carries a venue's convention. Realized is
retained on a flat record; unrealized reads `0` there, needing no mark. See ADR-0045, ADR-0036,
ADR-0037, ADR-0040.
_Avoid_: PnL unqualified (always say which), **Total PnL** (realized + unrealized — deliberately
not a term: no field carries it), net PnL (implies fees deducted; they are not).

**Fee**:
The per-fill trading cost a [[Position]] accrues — a signed `Decimal` (negative = a **maker
rebate**), settled in USDC, decided at the **fill boundary** by whether the fill **took** liquidity
(crossed on arrival) or **made** it (rested), computed there (paper: `notional × maker/taker rate`
on the instrument; live: read from the venue) and accrued as its **own ledger line**, never folded
into entry price or realized PnL. **Making liquidity is not what makes the fee negative**: the base
maker rate is a positive cost, and a rebate is a property of the account's volume tier — a measured
maker fill (`crossed: false`) carried `fee` **`+0.019571`**, the base `0.015 %` (ADR-0036, #152).
See ADR-0036, ADR-0013.
_Avoid_: commission (a taken-liquidity synonym; "fee" spans rebates too), cost basis (that's entry
price), slippage (a fill-*price* effect, not a fee).

**Funding**:
The periodic **cash adjustment** a perpetual [[Position]] accrues to its [[Account]] collateral —
a signed `Decimal` (negative = **paid**, positive = **received**, mirroring the venue's
`userFunding.usdc`), settled hourly at epoch-aligned boundaries as **`FundingAccrual`** events
`(account, symbol, boundary_ts, amount)`, keyed idempotent so catch-up, reconcile, and restart
converge. A payment settled at or before the [[Genesis collateral|genesis]] instant is dropped
before the watermark is read, because the opening cash already holds it (ADR-0043 §5.2). Paper
**generates** it on the [[Clock]] cadence (`amount = − signed_size × price ×
funding_rate`, `funding_rate` a per-boundary rate on the instrument); live **ingests** the venue's
reported payment. Its **own ledger line**, never entry price or realized PnL. See ADR-0037, ADR-0034.
_Avoid_: interest, carry, funding **fee** (it is not a [[Fee]] — no trade, no maker/taker),
funding **rate** (the input rate, not the cash accrual).

**Notional**:
A [[Position]]'s gross market value — **unsigned**: `|size| × mark`, the magnitude **that**
`maintenance_margin`, **cross** `margin_used` and [[Leverage|effective leverage]] are computed from
(an **isolated** position's `margin_used` is computed too, but from its own collateral and uPnL
rather than from notional — [[Margin]]). The
[[Account]] total is the **sum of those magnitudes** — *gross*, never net: two opposite positions
of equal size total twice one of them rather than zero, because each independently ties up
collateral and each is independently liquidatable. Tier-2. See ADR-0045, ADR-0040.
_Avoid_: **net exposure** / net notional (a signed portfolio-risk quantity, and the deferred
RiskEngine's concern — ADR-0017; this word is a magnitude), position value, exposure unqualified.

**Margin** *(reported)*:
The **reported** collateral a [[Position]] ties up — `margin_used`, with its sibling
`maintenance = notional × margin_maint` at a flat tier-0 rate **exact only below the asset's first
margin-tier band** (above it the venue charges `notional × mmr(tier) − deduction(tier)`, and the
flat rate under-reports — ADR-0040 §4) — **never enforced**: the
[[Paper exchange]] never rejects an order for margin and never liquidates (a future map). What
`margin_used` *is* depends on the mode, but **both are Tier-2, recomputed each read**: a **cross**
position shares one account pool and computes `notional / leverage`; an **isolated** position
computes `isolated_collateral + uPnL` — its backing collateral plus its unrealized PnL, which moves
with the mark. The `isolated_collateral` underneath it *is* Tier-1 and **persisted** (static at open
on paper, ingested on live as `marginUsed − unrealizedPnl` — never the venue's `rawUsd`, which is
the cash leg net of cost basis and is negative for a long). `max_leverage` and `margin_maint` are
additive `InstrumentSpec` fields. Both `margin_used` computations sit inside ADR-0040 §6's alert
band. The account-level **maintenance** total is reported over every position but **cross-checked
only over the cross subset** — the venue's `crossMaintenanceMarginUsed` excludes isolated positions,
which have no venue maintenance counterpart at all (ADR-0046 §2.1); `margin_used`'s account total
needs no such narrowing, since `marginSummary.totalMarginUsed` includes them.
See ADR-0040, ADR-0041, ADR-0043, ADR-0045, ADR-0046, and the [#142](https://github.com/MarcosACH/tickwright/issues/142)
testnet measurement that settled the tiering.
_Avoid_: **initial margin** (conventionally the collateral reserved when an *order* is submitted —
an admission gate this surface does not implement), margin **call**, buying power
(enforcement/broker terms — this surface only reports), margin **tier** (the piecewise table is a
deferred extension point).

**Cost basis**:
A [[Position]]'s signed size times its entry price. It is what the open position cost. The venue side
is recovered as `signed positionValue − unrealizedPnl`. See issue #582.
_Avoid_: entry notional ([[Notional]] is unsigned and valued at the mark), `ntl` (Hyperliquid's
field name, which the venue truncates on a partial close).

**Net cash**:
The [[Account]]'s cash line minus the [[Cost basis|cost basis]] of every open [[Position]]. The venue
side is `equity − Σ signed positionValue`. The Tier-1 cash check compares net cash, not the cash
line, because a venue can round its cost basis and so move its cash line without moving net cash.
See issue #582.
_Avoid_: raw USD (`rawUsd` is a Hyperliquid field, and its per-position form was once mistaken for
collateral), collateral.

**Unposted bucket**:
A live isolated `isolated_collateral` the venue has not posted since our last open, add or partial
close of that [[Position]], so its value is unknown and the figures built on it read `None`. Only an
account read that carries the position posts it. Paper never has one. See ADR-0041 §6, ADR-0043 §3.
_Avoid_: waiting bucket, pending collateral.

**Leverage** & **Margin mode**:
A **per-symbol / per-position** input (not an [[AccountSpec]] fact): the integer leverage and
`cross`/`isolated` mode that set a [[Position]]'s [[Margin|margin_used]], carried together as one
`LeverageSpec` because the venue sets them in one action. **Config-authoritative on both paths** —
declared venue-agnostically in `AppConfig.leverage` (default **1x / isolated**, the safest pair) and
live-ingested as a cross-check. What an operator writes is **sparse** and what both consumers receive
is a **`LeverageBook`** — the same map completed over `AppConfig.traded_symbols`, so an unnamed traded
symbol carries the default rather than a hole; the composition root does the completing, because it
is the only scope holding the strategy-declared set. The book also owns §9's bound
(`1 ≤ leverage ≤ max_leverage`, refused in `Exchange.start()` on both paths). The engine **pushes** it to the venue **once, at boot** (ADR-0044):
symbols already aligned are skipped, symbols holding no position are written blind, and a
disagreement on a symbol that *does* hold a position **refuses to start** rather than re-margining a
live position — after which the venue is left alone for the run, with drift **alerted, never
re-pushed**, on a direct exact-match check (`LEVERAGE_DIVERGENCE`; the indirect `margin_used` route is
blind for **any** position held across the drift, because a leverage change never re-margins an open
one — measured isolated, inferred for cross, #142 and ADR-0044 §10). A
boot-time push is safe under every venue branch: a change on a held position cannot silently
re-margin it, a **mode switch** on one is always rejected, and a **decrease** only succeeds when the
locked collateral allows. **Effective leverage** is a convention-only readout with no venue
counterpart — the *realized* ratio (vs the set nominal `leverage`),
`notional / (isolated_collateral + uPnL)` for an isolated position (so adding isolated margin lowers
it — measured: a +20 USDC top-up drove it 5.0119 → 2.8260) and `notional / equity` for
cross/account, **`None` when that denominator is `≤ 0`**; the isolated denominator was a modelling
choice R3 flagged for confirmation and [#142](https://github.com/MarcosACH/tickwright/issues/142)
**confirmed** (ADR-0041 §4.1). See ADR-0040, ADR-0041, ADR-0038, ADR-0044.
_Avoid_: account leverage (it is per-symbol); **margin** as the name for this input (that word is
this glossary's [[Margin]] — the collateral a position ties up, *computed* in both modes, off the
nominal leverage on a cross position and off the ingested collateral **plus uPnL** on an isolated
one; this is its *setting*); topping up isolated collateral (`updateIsolatedMargin` — a deferred
extension point, ADR-0044 §8).

**Liquidation price**:
The per-[[Position]] price at which the venue would liquidate it — **nullable**, and the **one**
Tier-2 number not computed everywhere: **read-through on live** (the venue's `liquidationPx`,
stale-frozen, `None` when absent) because re-deriving it needs the maintenance-margin tier fixed
point, **computed on paper** from the canonical formula. Never enforced here. `None` is **routine,
not exceptional**: the venue reports no liquidation price when it would be **non-positive**, which is
reachable for a long once collateral is large relative to notional and *impossible* for a short —
measured at 12 of 17 cross longs. Paper mirrors that rule, reporting `None` on a computed
`liq_price ≤ 0` (ADR-0046 §6). See ADR-0040, ADR-0034, ADR-0046.
_Avoid_: stop-out, margin-call price; account liquidation price (there is none — it is per-position).

**Equity** & **Free margin**:
The [[Account]]'s reported collateral numbers: **`equity = cash + Σ unrealized_pnl`** — the Tier-1
cash line plus the Tier-2 valuation, true on both paths — and
`free_margin = equity − total_margin_used` (isolated buckets locked, excluded). The **cash line**
accrues from four signed inputs — [[Genesis collateral|genesis]], `+` realized PnL, `−` [[Fee|fees]]
(the fee term **subtracts**, a [[Fee]] being a cost magnitude: `> 0` debited, `< 0` a maker rebate
credited, ADR-0036, while realized PnL and [[Funding]] are already signed deltas and add),
`+` funding — with one standing exception on live: the reconciler's cash adjustment corrects that
line toward venue truth without accruing from anything the engine did (ADR-0034). So the four-input
sum is how cash **moves**, not a formula equity is defined by. A **negative** free margin is
**reported without consequence** (no reject, no liquidation, no alert) — the honest "underwater on
live" signal. On live the two are **cross-checked** against `marginSummary.accountValue` and
`crossMarginSummary.accountValue − crossMarginSummary.totalMarginUsed` respectively — never against
the venue's `withdrawable`, which is a *different quantity* (ADR-0046 §2). Both comparisons run over
**all** positions: the free-margin pair is cross-scoped on the venue's side, but the isolated term it
drops cancels in the difference, so — unlike the maintenance total above — our side is not narrowed
to match (ADR-0046 §2.1).
See ADR-0045, ADR-0040, ADR-0042, ADR-0046.
_Avoid_: balance (`cash` is one term of equity), buying power, **withdrawable** (not a synonym —
the venue's `withdrawable` deducts from `accountValue` **whichever is larger** of the account's
total initial margin — positions *and* exposure-increasing resting orders — or a 10 %-of-notional
withdrawal floor: `max(0, accountValue − max(initial_margin, 0.1 × totalNtlPos))`, a `max` and not a
sum, with the floor the term that usually binds. This surface models neither the order-margin
component nor the floor; ADR-0046 §2),
**position equity** (equity is account-grain; an isolated position's backing collateral is named
descriptively — ADR-0041 §4.1).

**Genesis collateral**:
The value the [[Account]]'s cash line opens at — the one number equity, free margin and effective
leverage are measured against. On **paper** it is operator-declared: a strictly positive
`PaperExchangeConfig` field with no default, **demanded by `AppConfig` whenever the paper exchange is
selected** (never required at field level, which would drag a paper number into a live run), because a
non-zero default would report against capital nobody chose. On **live** it is **ingested** inside the
**startup reconciliation barrier** — not at a later cadence reconcile, which would start strategies
with no account row at all — as `accountValue − Σ unrealized_pnl` (`accountValue` is equity and
already contains uPnL, so the subtraction is what stops it being double-counted). Paper's is written
a step earlier still, seeded by the startup check that would otherwise refuse the store (ADR-0043
§6). Persisted as its own column on both paths — beside the instant it was written — and
distinct from the cash line that accumulates away from it; on paper a config value disagreeing with
the stored one **fail-fasts** alongside the [[AccountSpec]] `account_id` check — a different genesis
is a different account history. Both raise `StoreAccountMismatch`, and so does a paper store that
holds order history with no ledger behind it (ADR-0043 §10). That store predates the ledger. It is
refused, never backfilled, because the fees and funding it never recorded cannot be rebuilt from
its orders. The genesis instant is also a gate: a [[Funding]] payment settled at or before it is
already inside the number and is dropped (ADR-0043 §5.2). On live that instant is the venue's own
`time` off the account read, so the gate compares venue time to venue time. Together with realized PnL, [[Fee|fees]] and [[Funding]] it closes
the cash line's write-set at four **accruing** inputs — three added and fees subtracted — while the
reconciler's synthetic cash adjustment (ADR-0034) corrects that line on live but accrues nothing to
it: deposits, withdrawals and transfers
are not modelled, and a real one on live surfaces as a benign Tier-1 divergence that heals and
alerts. See ADR-0042, ADR-0043, ADR-0040.
_Avoid_: starting balance, initial deposit (nothing is deposited — the account is declared, not
funded), seed capital.

## Relationships

- The **Engine** hosts one **EventBus**; swapping the bus backend (InMemory ↔ Kafka) changes
  durability and inspectability, never the number of processes.
- The **Engine** hosts exactly one live **Exchange** = **one venue per process** and **one Account
  per process**; scaling to N exchanges or N accounts is N processes ([[Venue adapter]]), not one
  engine routing across venues or accounts. An **Account** is owned by exactly one process
  (ADR-0038) — two engines on one account would each heal their ledger toward the other's flow.
- Concrete impls ([[Venue adapter]]s, bus/store backends, strategies) depend only on the `domain`
  Protocols; the [[Composition root]] is the one place that knows every concrete
  ([[Dependency direction]]).
- A **Position** belongs to one **Account** and one **Strategy** — or to the unattributed partition
  when the engine did not place the flow. A [[Flatten]] fill is split across all of them
  (ADR-0054). On a `NET` venue
  `Σ(Position size per symbol) = Account net size = venue szi` holds by construction
  (per-strategy attribution bridged to the reconciliation anchor, ADR-0034/0038).
- Each **Venue adapter** declares its **AccountSpec**; the **Engine** wires it in at startup, the
  same way it wires the instrument specs into the **PreTradeGuard** (ADR-0031, ADR-0038).
- The **PortfolioProjection** projects **Position**/**Account** state and implements the **Portfolio**
  seam, fed by the **ExecutionManager** on the fill-apply path — the accounting sibling of the
  **Cache** (order read-model).
- Both read-models are built and written by one **Checkpointer**, which the **Engine** constructs
  from the one **Store** it was given; the **ExecutionManager** takes that single collaborator
  rather than a store, a cache and a projection it would have to keep pointed at one another.
- The **Engine** is the only holder of the whole **Exchange**, because it is the only thing that
  hands the seam out: the **ExecutionManager** and the **Reconciler** are constructed against the
  [[Order anchor]], **LedgerReconciliation** against the [[Account anchor]]. One adapter satisfies
  all three — the split is about what a *caller* must know, never about what a venue must provide.

## Flagged ambiguities

- "worker" in the author's prior system meant a separate OS process per pipeline stage. Here
  the whole pipeline is one process; avoid "worker" for Tickwright components — use the
  component name (feed/strategy/exchange) or **Engine** for the host.
- "Portfolio" was used for both the accounting read-facade and the deferred portfolio-*risk*/exposure
  surface — resolved: [[Portfolio]] is the accounting read seam (this map); portfolio-risk enforcement
  stays the deferred RiskEngine concern (ADR-0017). The seam also returns the strategy's open
  orders. That is not accounting, but one seam keeps every strategy's constructor at three
  arguments.
- "collateral" carries three distinct senses and deliberately has **no term of its own**: the
  account's collateral *pool* (→ [[Account]], [[Equity]]), an isolated position's *locked* collateral
  (→ [[Margin]], [[Leverage]]), and the account's *opening cash line* (→ [[Genesis collateral]]).
  Each sense is owned by the term it belongs to — a fourth, generic definition would overlap all
  three and have to be kept in sync with each (ADR-0045). Always say which.
- "flatten" was used in ADR-0026 to mean mass-cancel resting orders. Traders use it to mean close
  the position. Resolved: [[Flatten]] closes positions, and [[Cancel all]] cancels resting orders.
