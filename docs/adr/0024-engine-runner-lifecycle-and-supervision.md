# Engine runner: ordered startup barrier, crash-only supervision, origin-based error containment

ADR-0014 fixed the *component* contract (`READY→RUNNING→STOPPED`+`FAULTED`, `start`/`stop`,
crash-only, two error classes). This ADR fixes the `Engine` **host** that wires and sequences
those components.

## Startup is an ordered sequence gated on a reconciliation barrier

`Engine.start()`:

1. Bind the `run_id` correlation, init observability, open the `Store`, build the `Cache`.
   **(Placed by [#605](https://github.com/MarcosACH/tickwright/issues/605):** the bind is the first
   line of `run()`. It comes before the store lock (ADR-0052), so a run that faults or is refused
   before boot still logs its run id.**)**
2. **Recover**: rebuild the `Cache` from the `Store` (write-through projection, ADR-0009).
   **(Extended by ADR-0043 §6/§10:** the accounting ledger recovers here too, and it goes **first**
   — `Engine._start_sequence` calls `PortfolioProjection.recover()`, which checks the store's
   account binding, seeds the **paper** account row when the store has none, and then restores the
   ledger rows, *before* this `Cache` rebuild and before any other recovery work. The order is
   load-bearing twice over: the check can **refuse** the store outright (`StoreAccountMismatch`,
   ADR-0042 §3/ADR-0043 §8), which must happen before the engine has done work it would have to
   unwind; and its existence question — does `orders` hold rows with no account row? — is answered
   by a narrow `has_orders()` precisely so it need not run the mass read this step performs. The
   seed sits here rather than at step 5 because paper's opening value is *declared* config the
   check already holds, so it needs no venue read and cannot fail on connectivity; live's is
   ingested, which is why its twin waits for the barrier.**)**
3. Start the `EventBus` (InMemory: no-op; Kafka: connect consumers/producers).
4. Connect the `Exchange` + `ExecutionManager` (WS/HTTP; subscribe to `Signal`/`ExecutionReport`).
   **(Corrected by [#563](https://github.com/MarcosACH/tickwright/issues/563):** `Signal` now
   subscribes before step 3. Step 5 says why. So the rule below that nothing touches the venue
   before the account-mode gate passes has one exception. An old cancel can go out first
   (ADR-0046 §3).**)** **(Corrected by
   [#565](https://github.com/MarcosACH/tickwright/issues/565):** `ExecutionReport`,
   `FundingAccrual` and `MarkTick` now subscribe before step 3 too. Step 5 says why.**)**
   **(Extended by ADR-0044 §7:** the *connect* half this step has always named now exists —
   `Exchange.start()`, declared on the Protocol (the `start()` ADR-0014 already assigns the
   component). It is the connect half **only**: this step awaits it inline and it must return so the
   barrier can run at step 5, so an adapter's long-lived loop belongs to `Exchange.run()`, which the
   TaskGroup below supervises ([#226](https://github.com/MarcosACH/tickwright/issues/226)).
   On **paper** it validates the configured leverage against `InstrumentSpec.max_leverage`
   and writes nothing; on **live** it validates, reads `clearinghouseState` once, and pushes the
   per-symbol leverage map to the venue via `updateLeverage` — the complete map the composition
   root resolved from the sparse `AppConfig.leverage` and the strategy-declared symbols
   (ADR-0044 §2), so the adapter needs no knowledge of strategies — skipping symbols already
   aligned, writing blind where no position is held, and raising **`VenueLeverageMismatch`** where
   config disagrees with a symbol that *does* hold one. That refusal is the venue twin of step 2's
   `StoreAccountMismatch`, and the order of the two is load-bearing: the local, cheap store check
   refuses first, the networked venue check second, **both before** the step 5 barrier — so neither
   can let an order out. Placing the push here rather than after the barrier also means the barrier's
   own `clearinghouseState` read observes an already-aligned venue, so the first reconcile cycle
   cannot manufacture a spurious divergence.**)**
   **(Extended again by ADR-0046 §3:** on **live** this step now *opens* with an unsigned
   `userAbstraction` read gating everything above — the account's abstraction mode must be
   Manual/Standard (an allowlist of `default` / `disabled`), and anything else raises
   **`VenueAccountModeUnsupported`**, a third `InvariantViolation` beside `StoreAccountMismatch` and
   `VenueLeverageMismatch`. It is ordered **before** the leverage push and nothing else touches the
   venue until it passes: a pooled mode makes `clearinghouseState` a perps *sub-ledger* rather than
   the account, so every margin number the push and the barrier reason from would be off by an order
   of magnitude, and reporting a leverage mismatch computed against it would be noise on top of an
   error. It is a no-op on **paper** — the mode is a live-only venue concept.**)**
   **(Extended a third time by [#300](https://github.com/MarcosACH/tickwright/issues/300):** on
   **live** this step ends by *opening* the `userFundings` socket, behind the leverage push,
   through `FundingIngest.start()` and `WsSession.start()`. Before this the first connect happened
   inside `Exchange.run()`, where a refusal is paced and retried. A venue that refused the socket
   therefore left the engine `RUNNING` and ingesting no funding, with nothing raised. Now the
   connect is a third spender of the deadline the two guards above share, under the same rule
   (ADR-0044 §6). A refusal that outlives the budget raises **`VenueSubscriptionUnreachable`**
   and faults the boot. The socket sits subscribed and unread across the barrier on purpose. Step
   7's reason for keeping the feed's connect late does not reach a payment, and the module map
   says why: `docs/module-maps/trade-economics-accounting-surface.md`, the #300 block. It is a
   no-op on **paper**, which has no socket.**)**
5. **Startup-reconciliation barrier** — the ADR-0011 mass-rebuild. A **hard gate**: nothing places
   until it succeeds. **(Extended by ADR-0043 §6:** on **live** the barrier also performs a single
   unsigned `clearinghouseState` read to **materialise the account row** when the ledger has none —
   otherwise a live first run would start strategies with no account row at all, against ADR-0041
   §6's promise that `cash` is Tier-1 and never `None`. It is a no-op on **paper**: the row already
   exists by the time the barrier runs, seeded three steps earlier by step 2's check — paper's
   opening value is declared config, so that write needs no venue read and no gate. A *full* ledger
   reconcile inside the barrier was rejected; positions, Tier-1 heals and the ADR-0040 §6
   divergence alerts stay on the cadence.**)** **(Sharpened by
   [#191](https://github.com/MarcosACH/tickwright/issues/191), which landed it:** the
   materialisation is ordered **before** the mass-rebuild, not merely inside the same step. The
   rebuild emits synthetic fills; every fill's write carries the account row (ADR-0043 §9 — every
   mutation moves cash), so a rebuild that ran first would *create* the live row itself at the zero
   `Account.open` resolves a `None` genesis to, and the materialisation behind it would decline to
   overwrite a row that now exists — leaving that zero standing for the life of the ledger with
   nothing to refuse it, since #188's genesis comparison is paper-only. The live row must be
   materialised, never fallen into. The gate is therefore an **ordered** sequence of proofs rather
   than one call, and the runner composes it: a `StartupBarrier` holds the shared retry policy
   below, the step order lives in the runner's own sequence, and an attempt stops at the first step
   that froze.**)** **(Changed by [#565](https://github.com/MarcosACH/tickwright/issues/565):**
   a ledger write now refuses an account row that is not open (`Checkpointer`). A rebuild that ran
   first would fault the run, not keep a zero. The step order is still required.**)**
   **(Extended by [#563](https://github.com/MarcosACH/tickwright/issues/563):**
   the gate now covers a Kafka backlog. On restart, Kafka delivers old records from an earlier
   life. Delivery must run during the barrier, because the reconcile waits for its own reports to
   be delivered. So an old `Signal` can reach the saga before the barrier clears.
   - The saga subscribes to `Signal` **before** step 3, not at step 4. Kafka commits a record that
     meets no handler, so a `Signal` polled before the subscribe was lost with no trace.
   - `ExecutionManager` denies every `PlaceSignal` until the runner calls `barrier_has_cleared()`
     right after this step. The denial writes a durable `DENIED` row (ADR-0010), so a later life
     dedups against it and never places it.
   - Holding the `Signal` and placing it after the barrier was rejected. Its offset is committed
     once the handler returns, so a crash before the barrier clears would lose it.
   - Cancels still pass, from the moment the bus starts. So a cancel can go out before step 4's
     account-mode gate answers. A cancel only lowers exposure, and its marker is durable before
     the send (ADR-0026). ADR-0046 §3 carries the matching correction.
   - The denial's `OrderEvent` is published before strategies subscribe at step 6. The strategy
     misses it, like any other startup event.
   - The in-memory bus has no backlog, so nothing changes on that path. `ExecutionReport`,
     `FundingAccrual` and `MarkTick` can still meet no handler in the same gap. That is
     [#565](https://github.com/MarcosACH/tickwright/issues/565).**)** **(Extended by
   [#565](https://github.com/MarcosACH/tickwright/issues/565):** the other three handlers a
   Kafka backlog can reach now subscribe before step 3 as well.
   - `ExecutionReport`, `FundingAccrual` and `MarkTick` subscribe with `Signal`. Before, an old
     fill, payment or mark polled in the gap was committed and lost.
   - Fill and funding handlers wait until the barrier's first step has the account row open.
     Applied earlier, the ledger write would refuse the old record and fault the boot. Without
     that refusal, the record would open the live row at zero, and the barrier would keep it.
   - The wait holds the record unread. Kafka commits a record only after its handler returns,
     so a crash while waiting loses nothing. Records behind it wait too, so per-symbol order
     holds.
   - On a restart the row is already open, so step 5's first step opens the gate at once. Only
     a live first start waits for a venue read.
   - `MarkTick` does not wait. It moves no money and reaches no store.
   - New rule: nothing may publish and drain on the bus between step 3 and the account step.
     The drain would wait on a handler that waits on the barrier, and the boot would hang.
     Nothing does today. Step 4's `Exchange.start()` publishes nothing on either adapter.
   - Waiting for the whole barrier was rejected. The reconcile step publishes its own reports and
     waits for them, so that wait would never end.
   - The wait holds the Kafka poll loop. It can last two startup timeouts: step 4's
     `Exchange.start()` and the account step. Kafka drops a consumer that does not poll within
     its poll limit, and the commit after the wait then fails. So `build_bus` sets the poll
     limit to 300s plus two startup timeouts. The 300s is aiokafka's default, kept as room for
     a venue request that ends past its deadline.
   - A ceiling on the startup timeout was rejected. A safe ceiling depends on venue retry and
     request timeouts, and it would break quietly when those change.**)**
6. Start the `Strategy` instances (`on_start`: restore snapshot; seq high-water from the saga
   store, ADR-0016; then **pull current open-order state from the `Cache` read-model** by direct
   method call, ADR-0004 — the barrier's reconciliation `OrderEvent`s (step 5) were published
   before strategies subscribed and are gone on `InMemoryBus`, so the contract is
   **pull-then-subscribe: never rely on having seen startup events** — documented in
   `extending.md`).

   **(Amended by [#233](https://github.com/MarcosACH/tickwright/issues/233): the seq high-water
   is folded from the `Cache`, not from a second store read.** Step 2 is the one mass read of the
   saga history. This step reads `Cache.all_orders()`, the projection step 2 filled, so a boot
   deserializes every saga once. See ADR-0016's amendment for why the two reads agree.**)**

   **(Extended by ADR-0055:** the fold also reads the per-strategy seq record from the store. It
   is one row per strategy, so it does not repeat the mass read. The `Cache` does not hold it.
   Decided in [#415](https://github.com/MarcosACH/tickwright/issues/415).**)**

   **(Corrected by [#417](https://github.com/MarcosACH/tickwright/issues/417), a strategy does not
   pull open orders:** the `Cache` lives in `engine`, and a strategy may import only `domain`. No
   `domain` Protocol exposes open orders. So a stateful strategy tracks its own open orders from
   `on_order_event` and keeps them in its snapshot. After a restart, that set can be stale.
   `extending.md` says this to strategy authors.**)**

   **(Amended by [#728](https://github.com/MarcosACH/tickwright/issues/728): step 2 loads only
   working orders.** Step 2 no longer reads the saga history, so this step cannot fold over the
   `Cache`. It reads the seq columns from the store instead, without building any saga. See
   ADR-0016's #728 amendment.**)**

   **(Amended by [#734](https://github.com/MarcosACH/tickwright/issues/734): it reads only the seq
   records.** Each order write raises them, so the read no longer grows with the order history.
   See ADR-0016's #734 amendment.**)**
7. Start the `MarketFeed` **last** — the first tick is only possible after the barrier clears, so
   no order can be placed before reconciliation completes (ADR-0011 inv 5).

**(Amended by [#227](https://github.com/MarcosACH/tickwright/issues/227): step 7 is now two
calls, not one.** `MarketFeed` took the `start()`/`run()`/`stop()` triple `Exchange` was given in
[#226](https://github.com/MarcosACH/tickwright/issues/226), so the runner `await`s `feed.start()`
inline and *then* task-creates `feed.run()` in the `TaskGroup`. Before this, `start()` **was** the
loop, and the two adjacent `create_task` lines did the same thing under different names one seam
apart. The consequence was not cosmetic: a first connect the venue refused folded into an infinite
backoff **inside** the supervised task, so there was no instant at which the runner could fail a
boot on an unreachable feed — the engine reached `RUNNING` with a feed that had never connected, and
nothing said so, while `Exchange.start()` had refused at step 4 since ADR-0046. The inline `await`
is that instant; a raise there aborts the group like any other boot refusal.

The connect stays **at step 7 rather than moving up beside `Exchange.start()`** at step 4. Nothing
is read off the socket until `run()`, so connecting earlier would leave it buffering across the
entire barrier and the first thing `run()` read would be stale by however long reconciliation took.
The ordering this step exists to state — the feed is last, no tick before the barrier — is
therefore unchanged; it is now enforced across two calls instead of one. An adapter with nothing to
reach returns at once from `start()` and that is a legitimate implementation, not an omission:
`ReplayFeed` has no venue, exactly as `HyperliquidExchange` has no loop to supervise in `run()`.**)**

**(Corrected by [#192](https://github.com/MarcosACH/tickwright/issues/192):** the comparison with
`HyperliquidExchange` above is retired. Its `run()` now ingests the venue's funding payments for the
whole run (ADR-0037). The rule about `ReplayFeed.start()` stands.**)**

**(Amended by [#604](https://github.com/MarcosACH/tickwright/issues/604): a stop during boot
starts nothing, and the feed connect is no longer inline.** A signal sets the stop request at any
point in the boot. Boot does not check it between steps 2 and 6, so those steps still finish. Once
the barrier clears, a run told to stop skips the strategies, the cadences, the venue loop and the
feed. It then takes the clean ending and exits 0.

That run calls `stopped_during_boot()` instead of `barrier_has_cleared()`, so orders stay closed.
Its strategies never start, but a Kafka bus can still deliver an old `PlaceSignal` during the
teardown. The saga denies it as it would before the barrier. The `DENIED` row is durable, so a
later life never places it either. Its reason names the stop, so an operator can tell it from a
boot backlog. Placing it would send an order after the operator asked to stop, and `Exchange.stop()`
leaves `place` answerable through the drain.

The runner now runs `feed.start()` as a task in the `TaskGroup`, beside the stop watcher. Awaited
inline, a slow connect blocked the watcher, and strategy wake-ups kept firing after the signal.
The teardown's `feed.stop` entry cancels a connect still in flight before it releases the feed. A
refused connect still faults the boot, because a task that raises aborts the group as an inline
`await` did.

A stop during a venue outage still waits for `Exchange.start()` and the barrier. Cancelling them
could leave a Kafka drain waiting on a handler that waits for the account row.

The handlers exist only once `run()` reaches them, so the image runs `tini` as PID 1. Before this,
the engine was PID 1, and the kernel drops a signal sent to a PID 1 with no handler. Docker then
waited out the grace period and killed the engine with exit 137. With `tini`, a `SIGTERM` in that
window ends the process with exit 143. That is outside the 0, 1, 2 contract and is accepted,
because nothing has started by then. A `SIGUSR1` in that window ends the process with exit 138 and
trips nothing.**)**

**(Amended by [#615](https://github.com/MarcosACH/tickwright/issues/615): a kill switch signal
during boot is held, not lost.** The `tickwright` command now starts in `tickwright/__main__.py`.
That module blocks `SIGUSR1` and `SIGUSR2` before it imports the engine. A signal sent while the
engine imports and builds waits in the kernel. `run()` reads it when it installs the handlers. The
store lock is held by then, so a trip is written before `recover()` and before any order. If both
signals wait, the trip wins. The kernel keeps no order between them, and a wrong trip loses no
money. A run that exits before that point, such as a boot refusal or a held lock, cannot write the
trip. It prints a stderr line saying the kill switch is not tripped. The engine writes the trip
before it discards the waiting signal. So a failed write leaves the signal waiting, and the run
faults with exit 1 and prints the same line. A lost `SIGUSR2` is not
reported, because the switch stays as it was. The window that is left is interpreter startup,
about 30 ms on a laptop. A `SIGUSR1` there still ends the process with exit 138. `SIGTERM` and
`SIGINT` are not blocked, so the #604 behavior for them stands. `app/__main__.py` became
`app/cli.py`, with no `__main__` block. So `python -m tickwright.app` no longer starts an engine,
and every start goes through the block.**)**

**Barrier-failure policy: bounded retry, then fail-fast.** The barrier retries the mass-rebuild
with backoff up to `startup_reconciliation_timeout`. A transient boot-time venue blip resolves and
we proceed; a sustained outage trips the timeout → `FAULTED` → the process exits non-zero → the
external supervisor backoff-restarts (re-entering recovery). This composes ADR-0011's
freeze-don't-guess with ADR-0014's crash-only, avoiding both a hung half-alive engine and a tight
crash-loop. (Live-path only; the barrier cannot fail on the paper exchange.)
**(Extended by ADR-0043 §6:** this policy covers the account-materialisation read as well as the
mass-rebuild — same backoff, same `startup_reconciliation_timeout` budget, same `FAULTED` exit when
it expires — rather than the read getting a policy of its own. Clearing the barrier with no account
row is **not** an available outcome: that is the state the step exists to prevent, so a
`clearinghouseState` that will not answer must fault the process, never be read as an empty
ledger — the freeze-don't-guess rule above, applied to the account line.**)**
**(Extended again by ADR-0044 §6:** step 4's leverage push runs under this same policy and the same
`startup_reconciliation_timeout` budget — bounded retry with backoff, then `FAULTED` — rather than
minting a second timeout, for the same reason ADR-0043 gave: it is boot-window venue I/O facing the
same transient-blip reality. A venue **no-change** error counts as success, a rate-limit rejection is
retried, anything else consumes the budget and faults. Clearing startup with a venue we failed to
align is not an available outcome. Note this is *retry* policy only — a **mismatch** on a held
position is not retryable and refuses immediately (§5 there).**)**
**(Extended a third time by ADR-0046 §3:** step 4's abstraction-mode gate joins the same policy —
bounded retry with backoff inside the same `startup_reconciliation_timeout` budget, then `FAULTED`,
for the same reason the two above give. **"Assume standard on error" is not an available outcome**:
an unreadable mode is the freeze-don't-guess rule applied to a precondition, and clearing startup
without knowing what `clearinghouseState` *means* is exactly the state the gate exists to prevent.
As with ADR-0044, this is *retry* policy only — an **unsupported** mode is not retryable and refuses
immediately.**)**

**Who enforces the budget at step 4.** The three extensions above put step 4's venue work under
`startup_reconciliation_timeout` rather than minting a second timeout, and that is the decision — but
the budget is enforced by the **adapter**, not the runner. The runner applies its timeout to the
barrier at step 5; nothing wraps the `Exchange.start()` call at step 4, and `EngineConfig` does not
reach the adapter, so an adapter cannot read the number it is told to retry inside. Two consequences
the slice that first makes step 4 a real network call must handle: `start()` **must not hang** (a
boot wedged there is unbounded, and the task watching SIGINT is not created until the start sequence
returns, so SIGKILL is the only escape — the opposite of the bounded teardown below), and the
composition root must **hand the adapter the budget** to size its own timeouts with. Bounding the
start sequence in the runner is the alternative and was not taken here: `bus.start()` at step 3 has
the same exposure, so the fix belongs to the whole sequence rather than to this one call.

**(Amended by [#614](https://github.com/MarcosACH/tickwright/issues/614): a stop ends the boot.**
This replaces two #604 rules. Boot steps 2 to 6 no longer finish after a stop. A stop during a venue
outage no longer waits for `Exchange.start()` and the barrier. A boot can wait on a dark venue for a
whole startup budget per step. Docker sends `SIGKILL` 30 s after `SIGTERM`, so the stop cannot wait
that long.

- `run()` races steps 2 to 5 against the stop request. A stop that comes first cancels the boot.
  So a `SIGTERM` no longer needs `SIGKILL` to end a boot wedged at step 4.
- A cancelled boot is like a crash at that point, which every boot step already survives. The next
  boot recovers from it. A fault in the boot still faults the run, even beside a stop.
- Step 6 is the one place boot decides on a stop. It reads the request once, after the race. A boot
  that was cancelled lands there too, with the barrier never cleared. Nothing in step 6 awaits, so
  no stop can land halfway through it.
- Step 6 runs inside the `TaskGroup` and starts the long-lived tasks itself. So one branch on the
  stop gates the order gate, the strategies, the cadences, the venue loop, the feed and the exit
  job. A new start step goes behind that branch, with no check of its own.
- A fault in step 6 now reaches `run()` wrapped in an `ExceptionGroup`, like a task fault.
  `engine.faulted` and the exit code still name the fault itself (ADR-0048, #338). `Engine.fault`
  keeps the group, as it does for every fault raised inside the group.
- A run told to stop never reaches `RUNNING`. It goes from `READY` to `STOPPED`.
- The Kafka drain no longer hangs on a handler that waits for the account row. The teardown skips
  the drain when this boot never opened the row. The shutdown section below says why that is safe.

`start()` must still not hang when no stop comes. The step-4 budget rule above stands.**)**

## Shutdown reverses the sequence and leaves resting orders alone

`Engine.stop()`, bounded by `shutdown_timeout` so teardown cannot hang: stop the feed (cut the
source) → let the drain-to-quiescence FIFO (ADR-0023) go idle, with a bounded post-stop delay for
trailing `ExecutionReport`s → stop strategies (`on_stop` takes a **final `snapshot()`**, ADR-0016)
→ stop the `Exchange`/`ExecutionManager` (disconnect; Kafka flush/commit) → stop the bus, close the
store → exit **0**.

**(Extended by [#186](https://github.com/MarcosACH/tickwright/issues/186):** the `Exchange` stop is
**not** where the sentence above puts it. `exchange.stop` sits in `_teardown_steps` behind
`feed.stop` (ADR-0044 §7) and behind `reconcile.stop`, ahead of the drain — not after the strategies
stop. Both ends of that slot are load-bearing, and they pull in opposite directions. What the slot
ends is a loop the venue runs — ADR-0037's paper funding generator, since
[#226](https://github.com/MarcosACH/tickwright/issues/226) supervised as `Exchange.run()` and so
cancelled by the runner rather than owned by the adapter — and it must precede the **drain**: a loop
still alive during the drain keeps publishing into it and keeps raising
its high-water mark, so the cascade the drain is waiting on never quiesces and the bound is spent on
a shutdown that is generating its own work. But the reconcile cadences **read** the adapter
(`fetch_order`), and they run until `reconcile.stop` cancels them, so releasing the venue ahead of
that would leave a live cycle querying an adapter this very sequence had just torn down — a
self-inflicted freeze (ADR-0011 inv 1) in the one window where nothing can act on it. Silence the
readers, then release what they were reading. Everything else in the sentence stands: the drain still
precedes the final strategy snapshots (ADR-0016), and the bus and the store still close last.

Ahead of the drain does **not** mean after the last caller, and the ordering cannot make it so. The
drain dispatches the cascade it waits on, and `host.stop` — one step behind it — only snapshots; it
never unsubscribes. So an in-flight tick can still reach a strategy after the venue is released, and
its `Signal` still reaches the `ExecutionManager` and its `place`. On the in-memory bus this is
unreachable (`publish` drained the cascade before the feed was cut); on Kafka, where dispatch runs in
the poll loop, it is not. Moving the release behind the drain to close it would re-open the loop
window above, which is the worse of the two — so this one is answered at the **seam** instead:
`Exchange.stop()` must leave `place`/`cancel` answerable, refusing cleanly rather than hanging, until
the drain behind it is done. A step order cannot express "released, but still answering"; a contract
can.

The membership is **one ordered tuple** walked by both teardown paths, so the graceful and faulted
paths cannot disagree about it — they differ in failure *policy* only. That one-membership rule has a
cost every seam in it must carry, not just the venue: the faulted pass re-walks **from the top**, so a
graceful step that raises drives every step ahead of the break a second time. No entry may treat a
second call as an error. The five that cross a seam are each specified idempotent there —
`MarketFeed.stop()`, `Exchange.stop()`, `EventBus.drain()`, `EventBus.close()` and `Store.close()`;
the remaining two are the engine's own (`_stop_cadences`, `StrategyHost.stop`) and answer for it at
the membership. **Two entries are both**: `feed.stop` and — since
[#226](https://github.com/MarcosACH/tickwright/issues/226) — `exchange.stop` each wrap a seam call
*and* the cancellation of a task this runner supervises, so each inherits the property from both
halves, and neither costs the membership an entry. An adapter's supervised half is not a separate
teardown seam; it is the same seam's other end.**)**

**(Corrected by [#277](https://github.com/MarcosACH/tickwright/issues/277):** the two entries now
end their supervised half the same way. `feed.stop` used to cancel the feed's task and not wait for
it, on the reading that `MarketFeed.stop()` was a cooperative signal the loop returned on. That
reading held for the live feed and never for `ReplayFeed`, whose `stop()` arms nothing. So a third
adapter that published once more after `stop()` returned could reach `bus.drain` and keep raising
its high-water mark, with the Protocol promising nothing against it. Both entries now go through one
helper, `Engine._stop_supervised`: release the seam, cancel its `run()`, wait it out. The wait is
what proves the loop ended before the drain starts. It adds no second bound. The whole graceful
teardown is already under `shutdown_timeout`, and the faulted pass bounds each step. The clause is
one lifecycle contract over both seams, executable in `tests/_support/lifecycle_contract.py` and
driven by all four shipped adapters: once cancelled, `run()` ends within a bound and nothing more
reaches the bus once it has ended. Whether a `run()` returns on the `stop()` alone stays the
adapter's own. The live feed does, the replay one does not, and the runner no longer depends on
which.**)**

- `SUBMITTED` orders in flight on the wire are **not** awaited — they stay `SUBMITTED`,
  checkpointed; restart reconciliation heals them (ADR-0008 residual risk).
- A graceful stop **does not cancel resting `LIVE` orders.** Snapshot-plus-reconcile re-adopts them
  by `cloid` on restart, so crash and graceful stop **converge on one recovery path**. Cancelling on
  stop would fork the two paths and push failure-prone network calls into teardown. Flatten-on-exit
  is a risk/operator policy, not engine mechanics (deferred to the strategy/kill-switch surface).
  **(Consumed by ADR-0044 §4:** this is what makes an own resting order the *ordinary* actor in the
  step-4 leverage read→write race — the order is live on the venue for the whole of the next boot's
  step 4 and can fill mid-window, so "the feed starts last" bounds new **sends**, never **fills**.
  A future flatten-on-exit or cancel-on-stop policy would shrink that race; nothing else depends on
  it, and ADR-0044 accepts the race regardless.**)**

**(Extended by [#605](https://github.com/MarcosACH/tickwright/issues/605):** a normal run that
finishes the graceful teardown logs `engine.stopped` as its last event. The event comes after the
teardown because only a finished teardown proves the stop was clean. A teardown that breaks or hangs
logs `engine.faulted` instead. A log that holds neither ended in a crash or a kill. An exit run
logs no `engine.stopped`, because `exit.finished` is its last event (ADR-0060).**)**

**(Amended by [#604](https://github.com/MarcosACH/tickwright/issues/604): an exit job ends before
the feed.** `exit_job.stop` is now the first teardown entry, ahead of `feed.stop`. A replay flatten
waits for the feed to end before it closes anything. With the feed stopped first, the job read the
stop as the end of the file and sent a close after the stop. A job still inside the feed connect
could also finish it during `feed.stop` and start a loop that no entry cancelled, so the run never
ended. The job still ends ahead of `exchange.stop`, so the venue it reads stays up until it is
done.**)**

**(Amended by [#614](https://github.com/MarcosACH/tickwright/issues/614): the drain is skipped when
the account row never opened.** Fill and funding handlers wait for the account row, and only this
boot's barrier opens it. A row left by an earlier run does not count. When a stop ends the boot
before that, those handlers never return. The drain would then wait out `shutdown_timeout`, and the
run would fault. So the `bus.drain` entry does nothing in that case, on both teardown paths. This
loses nothing. Kafka commits a record only after its handler returns, so the next boot handles it
once.**)**

## Supervision is `asyncio.TaskGroup`; two error classes map to two mechanisms

`asyncio.run(engine.run())`; `run()` performs the startup above, then supervises the long-running
component tasks (feed read loop, reconciliation loops, Kafka drains) under an **`asyncio.TaskGroup`**
(Python 3.13, ADR-0021). The first task to raise an **invariant violation** causes the TaskGroup to
cancel its siblings; best-effort stop hooks run (each failure recorded as
`engine.stop_hook_failed`, never swallowed silently); the engine goes `FAULTED`; the process exits
**non-zero**. A hand-rolled `gather` + supervisor was rejected — it re-implements exactly this with
room for a missed-propagation bug.

> **Shipped state (as of the #49 runner).** The TaskGroup supervises the feed read loop, the
> barrier-gated startup, and the **continuous reconciliation loops**: `reconcile_inflight` and
> `reconcile_open_orders` run as `run_cadence` tasks paced by their `ReconcileConfig` intervals
> off `Clock.sleep_until` — the virtual-time waiter that keeps replay deterministic (ADR-0033).
> The reverse shutdown cancels them right after the feed stops, before the bus drains. Kafka
> drains land with the Kafka bus (#20).
>
> **Extended by [#226](https://github.com/MarcosACH/tickwright/issues/226): the venue's own
> long-lived half joins them, as `Exchange.run()`.** The containment rule below is stated in terms
> of *handler origin*, and that is only half of what decides it: a raw handler's exception reaches
> this TaskGroup because the **publisher** is a supervised task. ADR-0037's paper funding generator
> was the one publisher that was not — `PaperExchange.start()` spawned it with a bare `create_task`
> — so a ledger write the store refused killed it alone, leaving the engine `RUNNING`, accruing
> nothing for the life of the process, and exiting on whatever the operator eventually asked for.
> Enrolling it needed a seam member, because step 4's `Exchange.start()` is awaited inline and must
> return so the barrier can run at step 5; `run()` is that member, task-created here beside the feed
> (ADR-0044 §7). An adapter with no loop — `HyperliquidExchange` — returns immediately and its task
> completes, which nothing downstream distinguishes from a loop that is merely idle.
>
> **(No adapter is loopless any more, since
> [#192](https://github.com/MarcosACH/tickwright/issues/192):** `HyperliquidExchange.run()` now
> holds the `userFundings` subscription open for the life of the run, so **both** adapters
> implement the member with a long-lived loop and the example above is retired as an example, not
> as a rule — a `run()` that returns immediately is still legal and still indistinguishable from an
> idle loop. What the enrolment buys live is the same fault channel it bought paper, against a
> different failure: paper's is a ledger write the store refuses, live's is a payment the engine
> cannot represent (a funding record carrying no `usdc`, ADR-0037 §2). Unsupervised, that would
> kill the subscription alone and leave the engine `RUNNING` with the funding line frozen at
> whatever it last read.**)**
>
> **One consequence, accepted:** the generator's resume instant moves from step 4 to TaskGroup-open,
> i.e. **behind the barrier**. Under a virtual clock this is unobservable. Under a live one,
> boundaries that elapse *during* the barrier are skipped rather than settled — the same guarantee
> the feed has, and arguably the more correct reading, since nothing may act on a venue this engine
> has not finished aligning.

- **OS signals.** `SIGINT`/`SIGTERM` (via `loop.add_signal_handler`) set a stop event → the graceful
  shutdown above → exit **0**. `SIGKILL` is uncatchable → crash-only recovery on next boot,
  deliberately indistinguishable from any other crash.
- **Exit-code contract** (what the external supervisor keys on): **0 = graceful, non-zero =
  `FAULTED` → restart.**
  **(Extended in [#441](https://github.com/MarcosACH/tickwright/issues/441):** an exit run
  (`tickwright cancel-all` or `tickwright flatten`, ADR-0052) has its own codes. 0 means done, 1
  means stopped partway, and 2 means it never booted, so nothing at the venue moved. SIGINT and
  SIGTERM give 1 there. No supervisor should restart an exit run. See ADR-0060.**)**
  **(Amended on 2026-10-21, while planning the testnet soak:** an engine run that refuses at
  boot exits 2. The refusals are a config that does not validate, a store bound to another
  account, and an account mode the engine does not support. Each one comes before any order, so
  nothing at the venue moved. A restart with the same config and the same store refuses again.
  So a supervisor or an alert can tell a refusal from a fault. 1 still means `FAULTED`. 0 still
  means a graceful stop. This matches what 2 already means for an exit run (ADR-0060). **A store
  another engine holds is not on this list.** An engine run still faults with 1 there, so its
  supervisor retries. After a crash, the old engine's lock can outlive it for a moment. A Postgres
  advisory lock lasts until Postgres sees the dead connection. A retry then succeeds, and exit 2
  would page instead. An exit run keeps its 2 for a held lock (ADR-0060). **An account mode the
  engine could not read in time is not on the list either.** That is a network problem, and a
  retry can fix it, so it stays 1. Only a mode the venue reported and the engine refuses exits 2.
  The refusals that exit 2 share one marker class, so the runner maps them in one place.**)**
  **(Amended by ADR-0061:** a strategy entry that cannot load is one more boot refusal, so it
  exits 2. The CLI maps it itself, because it is raised while the engine is built, before
  `Engine.run`.**)**

**The two ADR-0014 error classes are drawn by handler origin, not by exception type.** The Engine
wraps **third-party** handlers (`Strategy.on_tick`/`on_order_event`, `MarketFeed` parse callbacks) in
a containment adapter when it subscribes them: catch `Exception` (except `InvariantViolation` and
`BaseException`), log with the correlation id, emit a named event (`strategy.error`/`handler.error`),
and **continue** — one bad tick or a third-party strategy bug must not fault the engine.
**Engine-internal** handlers (`ExecutionManager` saga, reconciler, store writes) are subscribed
**raw**: any exception propagates to the TaskGroup and faults. An explicit `InvariantViolation` type
(illegal saga transition, failed checkpoint, broken guard contract) **pierces even the containment
net** and always faults. The bus stays a pure transport — containment is a property of *how the
Engine subscribes* third-party components. A type-based-only scheme (run everything raw, catch only a
designated `RecoverableError`) was rejected: it inverts the default for untrusted strategy code, so an
unexpected `KeyError` in a third-party strategy would fault the whole engine.
**(Amended by [#657](https://github.com/MarcosACH/tickwright/issues/657): `on_wake` is contained
too.** ADR-0062 added `on_wake` as a third strategy callback. The host wraps it in the same net as
`on_tick` and `on_order_event`. An error in it emits `strategy.error`, and `InvariantViolation`
still pierces.**)**
