# Observability is a first-class priority: structlog, ContextVar correlation, named events

Logging/observability is a **priority concern of this system**, not a cross-cutting afterthought.
A dedicated `observability/` module owns the correlation context and the named-event vocabulary,
and observability is part of the **behavior contract** — tests assert on named events, and
coverage of state-affecting paths is a requirement, not optional.

## Mechanics

- **structlog**, structured JSON output (human-formatted in dev, JSON for aggregation). Stdlib-
  grade performance is fine — latency is an explicit non-goal, so a Rust/MPSC
  dedicated-thread logger is out of scope.
- **`contextvars.ContextVar` correlation, auto-injected into every log line.** Two scopes: a
  **run id** (per process start) and a **per-operation correlation id** bound to the unit of
  work — the **`cloid`** while an order saga is in flight, the **`signal_id`** while a signal is
  processed, a **reconcile-cycle id** during reconciliation. Every line is traceable to the exact
  order/signal/cycle with no manual plumbing. This is the Python-native, finer-grained
  counterpart to coarse instance-id-in-filename correlation.
- **Named lifecycle events are first-class telemetry** — stable names emitted as structured
  records with an `event` field (not a separate pipeline). A documented catalog, e.g.:
  `signal.emitted`, `order.placed`, `order.submitted`, `order.live`, `order.partially_filled`,
  `order.filled`, `order.denied`, `order.rejected`, `order.failed`, `order.cancelled`,
  `saga.checkpoint`, `reconcile.started`, `reconcile.completed`, `reconcile.frozen` (connectivity
  guard), `reconcile.recency_skipped` (recent-order protection window), `inflight.reconciled`,
  `ghost.reconciled`, `fill.healed`, `feed.connected`, `feed.disconnected`,
  `guard.denied`, `strategy.snapshot`, `engine.faulted`, and — added by ADR-0045 §2 for the
  accounting surface — `position.opened`, `position.changed`, `position.closed`,
  `account.reconciled`, `account.materialised`. The first four are load-bearing rather than
  incidental: ADR-0045 §1 declines a
  position/account **bus** event on the grounds that this catalog already carries the telemetry, so
  they are what that decision rests on. (A flip through zero is one fill that emits
  `position.closed` then `position.opened` — the residual opens a fresh average-cost record, and
  telemetry hiding that would misreport the entry basis.)

  That list is the roadmap; the **shipped** catalog is the closed `observability.NamedEvent`
  enum, which grows one slice at a time (a name lands only with its emitting path and a
  catalog-walk test). Notable realized choices: the guard's pre-trade refusal ships as
  `order.denied` — one name for the `DENIED` terminal, shared with the other saga terminals —
  so the guard family currently ships only `guard.kill_switch_tripped`/`guard.kill_switch_reset`;
  `strategy.snapshot_incompatible` names the incompatible-restore path; the runner's
  startup-order proof ships as `engine.barrier_cleared`/`engine.feed_started` (the ADR-0024
  ordering, test-assertable) alongside the roadmap's `engine.faulted`;
  `account.materialised` ships with the barrier step that emits it
  ([#191](https://github.com/MarcosACH/tickwright/issues/191)), while its roadmap sibling
  `account.reconciled` waits for the ledger cadence.

**(The catalog pins fields too, since [#338](https://github.com/MarcosACH/tickwright/issues/338):**
the shipped catalog is the `NamedEvent` enum plus `observability.catalog.FIELDS`, one field set per
name. `named_event` refuses a call whose fields differ from the declared set, the same way it refuses
an uncataloged name. Before this, only the name was checked. A field's presence and spelling could
vary per call site, and `feed.lagged` and `engine.faulted` both drifted that way with no test going
red. Three rules follow. A field that is sometimes absent is declared and sent as `None`, so one
name has one shape and an operator can key on it. Every value is a scalar (`str`, `int`, `bool`,
`None`). An emitter converts a `Decimal` or an enum member before the call, so a figure reads the
same in every renderer. The catalog walk holds both. Correlation ids stay ambient and are not
declared, with one exception: a venue adapter sits below the seam and cannot know which scope its
caller bound, so `exchange.request_failed` and `exchange.action_rejected` carry the order's `cloid`
as a field of their own.**)**
**(Extended by [#470](https://github.com/MarcosACH/tickwright/issues/470):**
`exchange.action_rejected` also carries `oid`. A hand-placed order has no cloid, so its `cloid` is
`None` and its oid names it. `oid` is `None` where the order has no venue id yet.**)**
**(Extended by [#601](https://github.com/MarcosACH/tickwright/issues/601):**
`exchange.order_rejected` is a third adapter event that carries `cloid` as a field. It names a
per-order rejection with the price sent, and for a MARKET the trade and mark its bound used.**)**
**(Extended by [#632](https://github.com/MarcosACH/tickwright/issues/632):**
`exchange.order_unmatched` is a fourth. It has the same fields as `exchange.order_rejected`. It
names an IOC order that matched nothing, which now ends `CANCELLED` (ADR-0007). Without it, the log
would show only the cancel and not the prices behind it.**)**
**(Extended by [#639](https://github.com/MarcosACH/tickwright/issues/639):** the guard family
adds `guard.kill_switch_restored` (ADR-0026). The catalog also pins a level now. An event in
`observability.catalog.WARNINGS` logs at `warning`, and every other event logs at `info`. The level
belongs to the name, so one event never logs at two levels. An event goes in `WARNINGS` when the
engine keeps running but an operator must act. `guard.kill_switch_restored` is the first.**)**
**(Extended by [#656](https://github.com/MarcosACH/tickwright/issues/656):**
`reconcile.external_order` is the second event in `WARNINGS` (ADR-0063). The engine never cancels
an external order, so only an operator can act on it.**)**
**(Extended by [#672](https://github.com/MarcosACH/tickwright/issues/672):**
An event also goes in `WARNINGS` when the engine heals it by itself but a repeat needs an
operator. Each one must be visible, or nobody can see the pattern. `venue.socket_dropped` is the
third. One dropped socket needs nothing. A drop about once a minute means the socket is not kept
open.**)**
**(Extended by [#717](https://github.com/MarcosACH/tickwright/issues/717):**
`feed.mark_stale` is the fourth event in `WARNINGS`. The engine keeps running on old marks, but an
operator must find out why the feed went quiet. Its pair `feed.mark_resumed` is `info`, because
the feed came back by itself (ADR-0039).**)**
**(Extended by [#726](https://github.com/MarcosACH/tickwright/issues/726):**
`venue.reconnect_failed` is the fifth event in `WARNINGS`. It logs once per failed reconnect, with
`down_seconds` since the drop. A reconnect fails when the connect is refused, or when the venue
closes the new socket before the subscribe goes out (#674). A try that fails after a stop logs
nothing, because a shutdown is not an outage. The funding socket is quiet between hourly payments,
so it has no stale mark to show an outage. This record is the only sign that it cannot come
back.**)**
**(Extended by [#737](https://github.com/MarcosACH/tickwright/issues/737):**
`venue.reconnected` pairs with `venue.reconnect_failed`, as `feed.mark_resumed` pairs with
`feed.mark_stale`. It is `info`, because the socket came back by itself. It logs once, when a new
socket is subscribed after at least one failed try. `down_seconds` runs from the drop to that
subscribe, so the operator can read how long the outage lasted. A reconnect that works on its
first try logs nothing new. Testnet drops every socket after about 11 minutes (#686), and that
drop already logs `venue.socket_dropped`.**)**
**(Extended by [#740](https://github.com/MarcosACH/tickwright/issues/740):**
`strategy.foreign_cancel` is the sixth event in `WARNINGS`. A strategy sent a cancel for another
strategy's order. The `ExecutionManager` ignores it, so nothing moves. But the strategy has a bug,
and this line is the only sign of it. It logs for a finished order too.**)**

## Coverage requirement

Every saga transition, every reconcile decision (including a failed-read freeze and the `scope`
saying how much of the pass it froze, ADR-0049), every guard denial, every fill (venue or healed),
and every component state change emits a named event with the correlation id bound. The named-event
catalog is documented and is a test-assertable contract — a state-affecting path with no named
event is a defect.
