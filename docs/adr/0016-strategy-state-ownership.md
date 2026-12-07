# Strategy state: engine-persisted into the shared store; seq recovered from the saga store

The `Strategy` owns its state *content* via `snapshot() -> bytes` / `restore(bytes)`. The
**engine persists** those bytes into the **same durable store** as the order saga — there is no
separate `StateStore` Protocol (that would be a second persistence seam pushing durability onto
strategy authors, exactly what a reference engine should handle for them). This mirrors
the established `save`/`load` + engine-persists model.

## Seq-safety is independent of snapshot freshness

On the live path a crashed strategy **cannot replay ticks** (the market moved on), so it resumes
from current ticks. If the `signal_id` seq were restored only from a possibly-stale strategy
snapshot, the strategy would re-emit an already-used seq for a *new* intent and the
`ExecutionManager` would drop it as a duplicate. Therefore the **seq high-water-mark is recovered
from the saga store**, not the snapshot: the Manager checkpoints every order keyed by
`signal_id` (ADR-0008) **and every cancel intent keyed by its own `signal_id`** (ADR-0026 —
cancels consume seqs too; omitting them would let a restart reuse a consumed id), so the store
knows the highest seq ever consumed per strategy, and restart sets
`next_seq = max(persisted seq) + 1`. `seq` is **one per-strategy monotonic counter across all
symbols** (the `{symbol}` in the id is routing, not a second counter scope), so the HWM is a
single max over the strategy's records. This makes seq-safety robust even if the strategy
snapshot is stale.

**(Amended by [#233](https://github.com/MarcosACH/tickwright/issues/233): the read goes through
the `Cache`.** The high-water is still the saga store's, not the snapshot's. What changed is where
the bytes are read. The boot already deserializes every saga once, in `cache.rebuild()` (ADR-0024
step 2). The `StrategyHost` used to read `Store.all_orders()` a second time at step 6, which paid
the same mass read twice on the recovery path. It now folds over `Cache.all_orders()`, the
projection that rebuild filled. The startup reconciliation between the two steps only transitions
sagas the cache already holds and never touches `signal_id` or `cancel_signal_id`, so the fold sees
the same records the store read would.**)**

**(Extended by ADR-0055:** a cancel all writes its seq to a per-strategy seq record in the store
before it marks anything. It does this even when it marks nothing. The write only raises the
record, so an older cancel all that arrives late never lowers it. The high-water fold takes the
max of that record and the saga seqs, so the seq of a handled cancel all is never reused. A cancel
all sent but not handled before a crash is not covered, the same as a place. A single cancel that
marks nothing still leaves no trace, and a restart can reuse its seq. That is safe, because it
names one fixed target. Decided in [#415](https://github.com/MarcosACH/tickwright/issues/415).**)**

**(Amended by [#442](https://github.com/MarcosACH/tickwright/issues/442): the seq is recorded
when it is sent, not when it is handled.** On Kafka, a signal can sit in the topic at a crash with
no saga behind it. The restart then handed its seq out again, and the manager dropped the new
signal as a duplicate. Now `SignalEmitter` writes the seq record before it publishes any signal:
place, cancel and cancel all. So the high-water covers every seq a strategy sent, handled or not.
A single cancel that marks nothing is covered too. The emitter takes a `record_seq` callable, not
the `Store`, so `domain` still depends on no adapter. A failed write raises before the publish,
so no signal goes out without its record. The engine builds each strategy's emitter with
`Engine.emitter_for`, and the strategy takes its `strategy_id` from it. The emitter writes through
the `Checkpointer`, the same path as the manager, so the `Cache` stays equal to the store. No
strategy passes a `record_seq` of its own.**)**

**(Amended by [#728](https://github.com/MarcosACH/tickwright/issues/728): the fold reads the store
again, but builds no saga.** The `Cache` now holds only working orders, so it cannot answer for the
finished ones. The whole fold is one store read, `Store.seq_high_water()`. It takes the highest seq
per strategy over the `signal_id` and `cancel_signal_id` columns, then the higher of that and the
seq record. No `Order` is built, so the second mass read that #233 removed does not come back. The
`StrategyHost` and the exit job ask the store directly. The `Cache` holds no seqs, so the
`Checkpointer` writes a seq record straight to the store. The #442 amendment above says the emitter
writes through the `Checkpointer` so the `Cache` stays equal to the store. The path is the same,
but there is no `Cache` copy left to keep equal. `Cache.all_orders()` and `Cache.seq_high_water()`
are gone. `Store.seq_records()` and `Store.all_orders()` left the `Store` seam too, because the
engine reads neither.**)**

**(Amended by [#734](https://github.com/MarcosACH/tickwright/issues/734): the high-water reads
the seq records alone.** The #728 read still scanned every stored order on each boot. At 200,000
orders it took 422 ms and peaked at 35 MB. Now each order write raises the seq record in the same
transaction, to the order's place and cancel seqs. So the record is never below any stored order,
whatever path wrote it. That keeps the safety net the scan gave, at write time instead of at boot.
A store written before v0.5.0 can hold orders above its records (#442). The SQL stores backfill
those once, on first use, and mark it done in `store_upgrades` (ADR-0043 §8). The `Store` contract
does not change: the high-water is still the higher of the record and every order's seqs. A new
backend may meet it the same way. `Order.consumed_seq` holds the rule for which seqs an order
consumed. The store write and the backfill both use it. A malformed id now fails where the `Order`
is built, with `InvariantViolation`. Before, it failed inside the store write as a bare `ValueError`,
which a strategy's containment net would log as a strategy bug (ADR-0014, ADR-0024).**)**

## Cadence

The engine snapshots strategy state on a configurable trigger (periodic + on `stop`, optionally
per `OrderEvent`), defaulting to periodic + on-stop. Because seq-safety comes from the saga
store, cadence only bounds how much *other* strategy state (indicators, counters) is
reconstructed after a crash; `extending.md` tells authors to keep state minimal and
reconstructible.

**(Amended by [#348](https://github.com/MarcosACH/tickwright/issues/348): the cadence is
per change, not periodic.** The `StrategyHost` saves a strategy's `snapshot()` after every
`on_tick` and `on_order_event` whose bytes differ from the last save, and again on `stop()`. There
is no timer and no config. A periodic cadence left a window: a single-shot strategy that fired and
was killed before the next tick fired again on restart and doubled the position. Cost is one
`snapshot()` call per callback and a store write only when the state moved, so a strategy whose
state moves on every tick pays one write per tick. That is the price of durability for that
strategy, and `extending.md` still tells authors to keep state small.

The snapshot write and the saga checkpoint are two writes, so one callback is still a crash
window. Which way it fails depends on the bus. On the in-memory bus a `Signal` published inside
`on_tick` waits in the FIFO until the callback returns, and the host writes the snapshot before
the drain reaches it. A crash between the two leaves a strategy that remembers firing and no
order: no trade, never a double. On Kafka the `Signal` is in the topic before the host writes, so
the same crash refires on restart. Closing that needs the snapshot in the same store transaction
as the `PENDING` checkpoint, which crosses the host and execution seam. Tracked as
[#350](https://github.com/MarcosACH/tickwright/issues/350).

A `snapshot()` that raises is not contained. ADR-0024 draws containment by handler origin, and
`snapshot()` is strategy code, but a snapshot the host cannot take is a failed checkpoint, which
ADR-0024 lists as an invariant class. Containing it would let the strategy trade on with nothing
durable, which is the double above waiting for the next crash. So the host probes `snapshot()` once
at `start()`, before any tick reaches the strategy, and a raise there or at any later save faults
the engine as an `InvariantViolation` naming the strategy.**)**

**(Amended by [#350](https://github.com/MarcosACH/tickwright/issues/350): the crash window
above closes the same way on both buses.** The snapshot is on disk before the `Signal` it records
is durable anywhere. On the in-memory bus that was already true. On Kafka the bus now holds a
publish made inside a handler until that dispatch returns, and only then sends it (ADR-0023). So
a crash anywhere inside one callback leaves either a strategy that remembers firing and no order,
or a strategy that never fired. Never a Signal with no memory behind it. The snapshot and the
`PENDING` checkpoint stay two writes. They no longer need to be one transaction, because the
order between them is now fixed by the bus, not by luck.**)**

**(Amended by [#657](https://github.com/MarcosACH/tickwright/issues/657): `on_wake` is a save
point too.** ADR-0062 added `on_wake` as a third strategy callback. The host saves the snapshot
after it the same way it does after `on_tick` and `on_order_event`. The write still happens only
when the bytes changed.**)**

## Restore failure is not an invariant violation

An unreadable/incompatible snapshot (the strategy's code changed shape between runs) must not
fault the engine: on `restore()` failure the strategy **starts fresh**, with a warning and a
named event (`strategy.snapshot_incompatible`, ADR-0020). Seq-safety is unaffected — it comes
from the saga store, never the snapshot. `extending.md` recommends a version tag inside the
snapshot bytes.
