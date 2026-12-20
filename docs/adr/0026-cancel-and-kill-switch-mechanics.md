# Cancel and kill-switch: CancelSignal by signal_id, a cancel_requested marker, a halt-only kill-switch

This ADR fixes the two control-plane mechanics ADR-0007 and ADR-0017 left open: how a cancel is
expressed and resolved, and how the kill-switch behaves.

## A cancel is a `CancelSignal` that targets the original `signal_id`

`Signal` is a typed hierarchy (ADR-0025): `PlaceSignal` (side, qty, price, order type, TIF,
`post_only`, per ADR-0012) and `CancelSignal`. A `CancelSignal` carries its **own** seq'd
`signal_id` — a cancel is itself a fresh, replayable intent — plus **`target_signal_id`**, the
original order it cancels. The strategy references orders by the `signal_id` **it** emitted; the
`ExecutionManager` re-derives the target `cloid` (the same deterministic derivation, ADR-0006) and
issues `exchange.cancel(cloid)`. Carrying `target_cloid` directly was rejected: it leaks the engine's
`cloid` derivation into every strategy author's code. Idempotency falls out of ADR-0025 — a re-emitted
`CancelSignal` has the same `signal_id` and dedupes; cancelling an already-terminal order is a no-op.
**(Amended by #354 — the call is `exchange.cancel(OrderRef.of(order))`:** the ref carries the
cloid, the symbol, and the oid once the venue acked one. A cloid can name more than one venue
order across lives of the account, so the adapter cancels by oid when it has one. The strategy
contract above is unchanged. [#354]**)**

**(Extended by ADR-0055:** a third signal type, `CancelAllSignal`, cancels every open order of the
strategy on one symbol with a lower seq. Each order takes the marker below with the cancel all's
`signal_id`. An order already marked with a lower seq takes the new marker and is sent again, so a
cancel that never reached the venue can be retried. The seam call becomes `exchange.cancel(refs)`,
a list, and a single cancel sends a list of one. Decided in
[#415](https://github.com/MarcosACH/tickwright/issues/415).**)**

**(Amended by [#741](https://github.com/MarcosACH/tickwright/issues/741) — a cancel takes its
symbol from its target:** the strategy calls `cancel(target_signal_id=...)` and passes no symbol.
The bus orders events per symbol only. A cancel on another symbol could reach the engine before
its place on Kafka. The engine would then know no order to cancel, and the order would rest. We
chose this over refusing a mismatched cancel in the `ExecutionManager`. That check cannot fire when
the cancel arrives first, so it cannot close the race. `CancelSignal` keeps its `symbol` field,
because the symbol is the bus key and part of the cancel's own `signal_id`. A malformed target
raises `ValueError` in the emitter and uses no seq.**)**

## In-flight cancels resolve via a `cancel_requested` marker, not a `CANCELLING` state

ADR-0007 models cancel as `LIVE → CANCELLED` with **no `CANCELLING` state**. But a cancelled order
vanishes from venue open-orders, which is indistinguishable from a **ghost** (→ `REJECTED`,
ADR-0011) unless we record intent — and collapsing `CANCELLED` into `REJECTED` violates ADR-0010.

So on a `CancelSignal` the `ExecutionManager` durably checkpoints the cancel intent — the cancel's
**own `signal_id`** plus a **`cancel_requested`** flag+timestamp on the `LIVE` saga record — *then*
calls `exchange.cancel(cloid)`. Persisting the cancel's `signal_id` matters beyond dedup: cancel
seqs participate in the ADR-0016 seq high-water-mark, so a restart can never re-issue a consumed id. This is a marker, **not** an FSM state:
the order stays `LIVE` and can still fill (the cancel/fill race is real). Resolution:

- **Happy path** — venue cancel-ack (`OrderStatusReport` cancelled) → `LIVE → CANCELLED`.
- **Lost-ack / crash path** — reconciliation finds the order gone and cross-checks fill history
  (ADR-0011 inv 2/4): fills found → `FILLED`/`PARTIALLY_FILLED` (cancel lost the race); no new fills
  **and `cancel_requested`** → `CANCELLED` (our cancel landed, ack lost); no new fills **and not
  `cancel_requested`** → the ghost resolution of ADR-0010: `REJECTED` from `LIVE`, `CANCELLED`
  (fills preserved) from `PARTIALLY_FILLED`.

`FILLED` is terminal and wins the race; a late cancel-ack on a terminal saga is an idempotent no-op
(ADR-0025); a cancel on an already-terminal/unknown order yields a benign venue "not found" report the
saga ignores. The retry-budget-below-grace timing invariant (ADR-0011 inv 7) still applies. Not
tracking intent (treat every vanished order as `REJECTED`-ghost) was rejected — it mislabels every
ack-lost cancel as a venue rejection. The marker is what makes "no `CANCELLING` state" correct rather
than lossy. Order **modification** is likewise out of v1: the amend path is a `CancelSignal` + a
fresh `PlaceSignal`; a native modify (`PENDING_UPDATE`) is an additive extension.

**(Amended by [#666](https://github.com/MarcosACH/tickwright/issues/666) — a late place answer
adds its oid to a terminal saga:** a late status still never moves a terminal saga. A place
answer is the one exception to the no-op. When it finds the saga `FILLED` or `CANCELLED`, it
records the oid and, if none is held, the ack time, and the saga is checkpointed. These are
metadata, like the `cancel_requested` marker, and the state never changes. A fill or a venue
cancel reached the saga before the answer. The venue order is over then, so the answer is not a
stray. `FAILED`, `REJECTED` and `DENIED` are the exception. There the engine holds that the venue
never took the order. So the saga stays untouched and the answer is logged (ADR-0063).**)**

## The kill-switch is global and halt-only, tripped manually

The `PreTradeGuard` kill-switch (ADR-0017) is **halt-only**: tripped, the guard returns `DENIED`
(ADR-0010, never sent) for every new `PlaceSignal`; **resting `LIVE` orders are left untouched**. This
keeps it a pre-trade gate and preserves the "engine never auto-cancels" symmetry of ADR-0024.
Flatten (mass-cancel) is a louder, riskier operator action that already has a clean home on the
`CancelSignal` path, so it stays **separate and deferred**, not welded to a boolean. Scope is
**global** for v1 (one flag halts all new orders); per-strategy kill (halt one misbehaving strategy
under multi-strategy, ADR-0018) is a cheap additive extension — the guard already runs per-signal and
knows `strategy_id` — but ships deferred.

**(Renamed.** The action called "Flatten (mass-cancel)" above is now called cancel all in
`CONTEXT.md`. Flatten now means closing positions to zero. That action sends orders, so the
`CancelSignal` reasoning above does not cover it. This ADR never decided flatten (see #408). Both
actions stay separate from the kill switch.**)**

**(Narrowed by ADR-0052:** operator cancel all is a one-shot run that also cancels orders placed by
hand at the venue. A `CancelSignal` names an order by the `signal_id` a strategy minted, and a
hand-placed order has none. So the `CancelSignal` path covers a strategy's own orders only.
Decided in [#410](https://github.com/MarcosACH/tickwright/issues/410).**)**

**(Narrowed by ADR-0053:** a flatten order skips the kill switch, because it can only shrink a
position. Every strategy order is still denied while tripped, reduce-only included. Flatten trips
the kill switch before it sends anything and never resets it. That trip still comes from an
operator command, so the switch stays tripped manually only. Decided in
[#411](https://github.com/MarcosACH/tickwright/issues/411).**)**

**Tripped manually only.** `trip_kill_switch(reason)` / `reset_kill_switch()` are callable
programmatically (tests) and wired by the runner to `SIGUSR1` (trip) / `SIGUSR2` (reset), alongside
the `SIGINT`/`SIGTERM` handlers of ADR-0024 — a dependency-free operator interface, no HTTP admin surface in v1. Each
trip/reset emits a named event (`guard.kill_switch_tripped` / `guard.kill_switch_reset`, ADR-0020)
with the reason. **Automatic circuit-breaker tripping** (on consecutive `FAILED`s, a reconcile freeze,
a rejection storm) is deferred: those encode a *risk policy*, and a reference core exposes the
kill-switch mechanism, not an opinionated trip policy that ADR-0017 already fenced off as
not-a-RiskEngine.

**(Extended by [#639](https://github.com/MarcosACH/tickwright/issues/639):** a guard that loads a
tripped switch from the store emits `guard.kill_switch_restored` at `warning`. It carries the
stored `reason` and `tripped_at`, the trip time in UTC. Before this, a halt from an earlier process
said nothing in the new one. A soak engine denied every order for 9 hours before anyone saw it.**)**

**The kill-switch is durable (sticky).** Its state is persisted to the `Store` and restored during
recovery **before the feed starts** (ADR-0024), and it is cleared **only** by an explicit
`reset_kill_switch()`. This is fail-safe: an operator who halts trading because something is wrong
must not have the engine silently resume trading after a crash/restart. A tripped engine comes back
tripped — the startup-reconciliation barrier already gates trading, and the durable flag ensures a
halt outlives the process that set it. A runtime-only flag (cleared on restart) was rejected: it
turns any crash into an involuntary un-halt.
