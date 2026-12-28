# EventBus dispatch is synchronous; backpressure is conflation at the feed, not queues in the bus

The `InMemoryBus` dispatches **synchronously and inline**: `publish` awaits each subscriber
handler in subscription order, with **no per-subscriber queue**. A slow handler throttles
whoever called `publish` (natural backpressure), and `InMemoryBus`'s total order stays a strict
superset of `KafkaBus`'s per-symbol order (ADR-0003) — so the "effectively exactly-once on the
happy path" claim of ADR-0002 holds and the two backends stay parity-locked (ADR-0001). Per-
subscriber `asyncio.Queue`s were rejected: they reintroduce a second concurrency/ordering model
inside the bus (interleaving, queue-full policy, non-determinism) — exactly what ADR-0001 forbids.

Because dispatch is synchronous, the bus itself never needs a flow-control policy. The **only**
async seam that does is the live feed's network ingress.

## Market-data conflation lives at feed ingress (upstream of `publish`)

`HyperliquidFeed` must keep draining its WebSocket (heartbeats/pong) even while a slow
strategy→execution chain is mid-`publish`, so a WS-read coroutine is decoupled from a publish
coroutine by a **bounded, latest-value-per-symbol** buffer. Under backpressure it **conflates** —
keeps the newest tick per symbol, drops stale — and every drop emits a named event
(`feed.lagged` / `tick.conflated`, ADR-0020) so a slow-consumer condition is observable, never
silent. This is sound because `MarketTick` is **last-value-wins**: strategies act on `on_tick`
and the paper exchange re-checks resting limits each tick (ADR-0012), so only the latest price
per symbol ever matters. The **`MarkTick`** valuation event (ADR-0039) joins it under the same rule
— also last-value-wins per symbol, so it conflates identically and only its latest value drives the
recomputed Tier-2 read.

**(Refined by [#175](https://github.com/MarcosACH/tickwright/issues/175) — the buffer key is
`(stream, symbol)`, not the symbol alone.** Every "per symbol" above was written when `MarketTick`
was the only market data there was, so the symbol *was* the whole key; with a second stream on the
buffer that wording reads as one slot both share, which would be wrong. "The same rule" means
last-value-wins **within each stream**: a mark is not a later version of a trade, so a BTC mark
landing on a queued BTC trade must not supersede it — the account would stop filling against a
stream that was still arriving — and a busy symbol's marks must not starve behind its trades.
Within its own stream a mark conflates exactly as a trade does, drop named. This narrows the key
and reopens nothing: the two scoping rules below, the soundness argument above, and `ReplayFeed`'s
no-conflation exemption are all untouched.**)**

Two load-bearing scoping rules:

1. **Conflation is market-data-only.** `Signal`, `ExecutionReport`, and `OrderEvent` are never
   conflated or dropped — losing one corrupts the saga.
2. **Conflation is upstream of `publish`.** It happens inside the feed, before the bus, so both
   backends see the same already-conflated stream. Bus-delivery parity (ADR-0001/0002) is
   untouched. `ReplayFeed` publishes **inline with no conflation** — replay must stay faithful and
   deterministic (it is the tracer and test substrate). An unbounded ingress channel (a common live
   default in event-driven engines) was rejected: unbounded memory under sustained overload with no
   slow-consumer signal.
3. **The live tick stream is lossy under backpressure — a stated strategy contract.** `MarketTick`
   is a *trade* tick (ADR-0027) and strategies may aggregate bars/volume from it; under conflation
   those aggregates are **best-effort on the live path** (a dropped trade is dropped volume).
   Strategies must never assume a complete trade stream; `tick.conflated` is the signal. Documented
   in `extending.md`. A volume-accumulating conflated tick (summing dropped `size`) is a possible
   later refinement, deliberately not v1.

## Reentrant `publish` drains to quiescence (a FIFO trampoline, not recursion)

A `publish` called from inside a handler appends to **one central FIFO**; the top-level call
drains the whole cascade to quiescence before returning, while a nested `publish` merely enqueues
and returns. Still fully synchronous and single-threaded — the feed's `await publish(tick)` still
returns only once the cascade settles, so the natural backpressure above is preserved. This buys
three things depth-first recursion does not:

- **Order-independence.** Every `MarketTick` subscriber (including the `PaperExchange` caching the
  tick) runs before any `Signal` that tick spawned is processed, so a MARKET order fills against
  the correct latest tick regardless of subscriber registration order.
- **Bounded stack.** Long `tick → signal → order → fill → signal` cascades iterate, they don't
  recurse.
- **Backend parity.** A FIFO breadth-first cascade mirrors `KafkaBus`'s poll-loop (each hop is a
  separate drain step), so `InMemoryBus` can never interleave in an order Kafka could not
  reproduce.

This does **not** contradict the "no internal queue" of the synchronous-dispatch decision above:
that rejected *per-subscriber concurrent* queues. This is one central synchronous FIFO drained
inline — no concurrency, no per-subscriber decoupling, backpressure intact. Different axis.

**(Amended by [#350](https://github.com/MarcosACH/tickwright/issues/350): `KafkaBus` holds a
handler's publish until that dispatch returns.** Before this, a publish from inside a handler
went to the topic at once, so a `Signal` was durable before the handler's own writes, such as the
strategy snapshot (ADR-0016). A crash in between refired the strategy on restart. Now a publish
made from the poll task is held in order. When the dispatch returns, the bus sends the held
records, then commits the offset. Three rules follow.

- A dispatch fault drops the held records. None reach the topic. This is the Kafka face of the
  in-memory FIFO clear on a fault (ADR-0024).
- A send that fails after the handler returned is a dispatch fault. The record that caused the
  dispatch stays uncommitted, so a restart redelivers it.
- A top-level publish still sends at once and drains to quiescence. Only reentrant publishes
  are held.

The held list is the in-memory FIFO with one difference: it is flushed per dispatch, not drained
to quiescence, because each hop of a Kafka cascade is its own record and its own drain step.**)**

**(Corrected by [#788](https://github.com/MarcosACH/tickwright/issues/788): a restart does not always
redeliver a record that faulted.** The second rule above holds only until the next commit. The bus
calls `commit()` with no offsets, and that covers everything consumed so far. If the bus keeps
serving and a later record succeeds, its commit also covers the faulted record.**)**
