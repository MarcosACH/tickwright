# Tickwright invariants (review-blocking)

The cross-cutting behavioral invariants that reviews and refactors must not regress. Each is
decided in an ADR — **the ADR is the source of truth**; this file is the checklist-shaped
index. If an entry here disagrees with its ADR, the ADR wins: fix this file.

Consumed by `/code-review` (any regression is BLOCKING) and `/tdd` (a refactor must not break one). Do not copy this list into skills or issues — link it.

1. **Saga idempotency.** Delivery is at-least-once; replaying a delivered event must not
   double-place or double-cancel an order. Consumers are idempotent by construction.
   (ADR-0002, ADR-0025)
2. **Crash-safe recovery.** The `PENDING` intent is written ahead of the send; recovery is
   snapshot-plus-reconcile and a saga checkpoint replayed after restart converges to the same
   terminal state. (ADR-0008, ADR-0009)
3. **Reconciliation freezes on connectivity failure.** A failed venue read returns a
   `VenueReadFailure`, never a view and never `[]`; nothing heals on one — no order is ghosted
   or removed. An outage must never read as "all orders vanished." *At the account grain the same guard is
   `fetch_account_state() -> VenueAccountState | None`, and `None` means no venue truth to
   compare against, never a flat book: nothing heals. A response the adapter cannot **parse**
   is a failed read too, not an empty account — including one that parses *cleanly* into a
   figure the engine cannot stand behind. `Decimal("nan")`/`Decimal("Infinity")` are valid
   constructions, and a figure re-typed as a JSON number lost digits and scale to `float` in
   `json.loads` before any parse of ours saw it, so neither announces
   itself; every boundary that reads a reported figure passes it through one guard and turns
   the refusal into its own layer's failed read (a dropped frame on a feed, a named
   `VenueReadFailure` on a venue read). `domain.exact_figure` holds the universal half — a
   figure must be a number — and each venue owns what its own figures may be *encoded* as,
   Hyperliquid's being `venues/hyperliquid/reading.py` (`figure`, plus the `UNREADABLE`
   vocabulary every grain of that venue catches). Paper's `None` is its permanent answer,
   because it holds no account state at all, so a cadence mistakenly pointed at it freezes
   rather than healing a restored ledger to flat. At the **startup barrier** the same `None`
   costs more than a frozen cycle: the live-only account materialisation retries inside the one
   startup budget and then **faults** the process, because clearing the barrier with no account
   row is the state that step exists to prevent — freeze-don't-guess applied to the cash line,
   and what keeps ADR-0041 §6's "`cash` is never `None`" true rather than merely intended.
   Both freezes at that grain are **recorded under one name**, `account.reconcile_frozen`
   (#193): the costlier one was the silent one until then, leaving an operator with
   `engine.faulted` naming nothing while the cheaper freeze a step later was fully named.
   One name, but a `scope` field of `barrier` or `cadence` — the difference is the whole
   run against one pass, and a reader should not have to reconstruct which from whatever
   else happened to be logged nearby.*
   **The boundary of this invariant is permanence.** A failed read and a retry is the answer
   for a read that *may* succeed later — a dead transport, an unreadable body — with the
   per-cloid span below as how that retrying finds out whether waiting helps. A venue fact this
   engine cannot represent (a fill fee, or a funding payment, settled in a token other than
   USDC) is already stored at the venue and reads back identically forever, so it is durable at
   the *first* read and the span has nothing to discover: answering it that way spends the whole
   span re-reading it and then faults naming only the cloid, where the refusal itself can name
   the offending fact.
   **Permanence is the membership test, not "a fact was understood"** — so a *delivery* off a
   money channel that could not be read at all qualifies too, and there the **transport**
   supplies the permanence rather than the immutability of a stored row: a websocket message
   arrives whole or not at all (RFC 6455 §5.4), so what reaches a parser is always exactly what
   the venue chose to send and an unreadable one is a contract change, known at the first read.
   That is a `userFundings` frame whose body is not a batch of payments, and a record inside a
   well-formed batch that is not a payment — one condition at two depths, both refusing rather
   than returning nothing, because on a channel where every message is cash "no payments" and
   "an unknown number of payments" are not the same answer. A frame naming another channel is
   still ignored; a subscription's consumer is not a `read`, so freezing is not among its
   outcomes.
   Those refuse as `VenueFactUnsupported`, deliberately outside the
   `UNREADABLE` vocabulary every transient guard catches, and **fault** the engine. One venue
   read, three outcomes, mapped once per venue (`venues/hyperliquid/reading.py`). What a read
   is covered by is **whether something above it retries** — a barrier step freezes because the
   barrier re-drives it, while a read with no retry above it (`universe.py`, the ADR-0046 mode
   gate) owns its own refusal and raises.
   **How much one failed read costs is the second half**, and why the failure has more than one
   member: a failed **send** stops the pass (no body arrived, so the venue may be unreachable and
   every order behind it would pay a 30s request timeout to learn the same), while an unreadable
   **body** — from a venue that is up and answering — skips only its own order and the pass
   reconciles the rest. `_drive` may never again let one order's failure stop the orders behind
   it on a venue that answered. A third member, `RATE_LIMITED_IP`, is a send the venue refused
   with HTTP 429. It stops the pass like a failed send, because every other read would be
   refused too (ADR-0056). The durable case is caught by a per-cloid **span of continuous
   unreadability** (`unreadable_grace_seconds`), escalating to `VenueReadUnresolvable`, which
   **faults** rather than inventing a terminal state for an order whose body was never read; it
   restarts on any readable read, so blips can never accumulate into a fault. The span is
   wall-clock and **never a read count**: its three drivers poll 5s, 30s and the startup
   barrier's backoff apart, so a count buys a different amount of waiting under each — and at
   boot would silently overrule `startup_reconciliation_timeout_seconds`. The pass verdict stays
   `False` on either failure, so a startup pass that could not prove an order never clears the
   barrier (inv 5). (ADR-0011, ADR-0034, ADR-0037 §2, ADR-0043 §6, ADR-0048, ADR-0049,
   ADR-0056)
4. **Rejections are explicit events.** A placed-but-rejected order surfaces as its taxonomy
   terminal (`DENIED` / `REJECTED` / `FAILED`), propagated as an event — never a silent
   `return None`. (ADR-0010)
5. **Per-symbol ordering end-to-end.** Events are keyed by symbol, except `Wake`, which is keyed by
   strategy. One symbol's causal chain
   stays on a single ordered timeline, and a mismatched routing key must not silently drop or
   misdirect events. Cross-symbol ordering is never relied upon. (ADR-0003, ADR-0023, ADR-0062)
6. **Deterministic paper exchange.** Fills and rejections are reproducible from the same input
   sequence and clock; all time flows through the injected `Clock`. (ADR-0012, ADR-0005)
7. **Account exclusivity.** One process trades exactly one account, and an account is owned by
   exactly one process — the cloid ownership boundary protects the order saga but has no analogue
   on a position, so two engines on one account each heal their ledger toward the other's flow.
   *Enforced from the ledger's own recovery step — the `Store` binds its ledger to the account's
   whole opening declaration (`account_id`, plus the genesis collateral a paper ledger was opened
   at) and fail-fasts when the adapter or config reports another, one error naming every field that
   disagrees; the same error also refuses a paper store holding order history but no ledger, which
   cannot be backfilled. The check runs before any other recovery work. Concurrent ownership is
   undetectable in-process either way and stays a deployment rule.*
   (ADR-0038, ADR-0042, ADR-0043, ADR-0031, ADR-0034)
8. **The live account's abstraction mode is Manual/Standard.** Every account-grain number this
   engine reconciles against assumes the venue's perps account snapshot *is* the account; under a
   pooled mode it is only the collateral posted into perps, so equity and free margin read an order
   of magnitude low with no field indicating it. Verified at **boot** (an allowlist of `default` /
   `disabled`; anything else, or an unreadable mode, refuses to start) and re-verified **before any
   Tier-1 account-cash heal** — where a mode that is changed **or unverifiable** (a failed read, an
   unrecognised literal) refuses the heal and freezes the account-grain reconcile, because healing
   would write a sub-ledger's value into the durable cash line. *The guard fails closed at both
   points: an unverified mode is never read as an unchanged one. Live-only; paper has no venue and
   no mode.*
   (ADR-0046, ADR-0034, ADR-0040, ADR-0042, ADR-0043)
9. **Symbol ownership is disjoint.** At most one strategy may declare a symbol — `(strategy,
   symbol)` disjoint per account, which with one account per process reads as disjoint
   process-wide. Not a preference but a consequence of `NET` netting: a one-way venue merges two
   same-symbol strategies into a single real position, so their per-strategy books would stay
   arithmetically consistent while describing an isolation the venue does not provide, and it is
   this rule that collapses per-strategy attribution to *exact*. Same-symbol isolation is a
   separate account, and therefore a separate process. *Enforced at two gates that must not come
   to disagree about what an overlap is: `AppConfig` refuses a **configured** overlap at load —
   before `build_engine` opens a store, resolves the leverage book or constructs a live signing
   exchange — and `StrategyHost.register` refuses a **registered** one, which is the only gate a
   strategy built without a config meets. Both fold the one `domain` value, `SymbolOwnership`,
   which holds the symbol→owner index, the collision sort and the refusal wording; the exception
   type is all they may differ in, pydantic needing a `ValueError` where the registry raises
   `InvariantViolation`. Each names every offender in one pass. The same two-gate placement holds
   for the other two cross-strategy identity rules — a duplicate `strategy_id` (ADR-0018) and the
   reserved `__unattributed__` id (ADR-0043 §2) — earliest where the value exists, last before it
   keys a ledger row. Unconditional in v1, both shipped adapters being `NET`; a `HEDGE` adapter is
   the documented extension point that would relax it, and Hyperliquid's positions are `oneWay`.*
   (ADR-0034, ADR-0038, ADR-0018, ADR-0043)
10. **Config wins at boot; the venue wins in flight.** Per-symbol leverage and margin mode are
   pushed to the venue **once**, at startup, behind the mode gate of 8 and ahead of the barrier —
   and never again, so an operator who de-risks a position in the venue UI is not silently
   reverted by a later re-push. Scope is every strategy-traded symbol, the defaulted ones
   included: skipping an unconfigured symbol leaves the venue levered while the model computes
   full-notional margin, *understating* risk. *One account read splits the book three ways —
   aligned skips (the only place "already aligned" is knowable, since a no-op write returns the
   identical `ok` envelope), flat is written blind, and a **held** position config disagrees with
   refuses to start, naming every disagreeing symbol and both pairs at once. The refusal is
   collected across the whole book before the first write, so a boot that refuses never leaves the
   account half re-margined. Every field the read splits on is checked and none coerced: a
   re-typed one must not become a disagreement the venue never stated, and must never read as flat
   — flat is the branch that writes. Live-only; paper validates the same bound and writes
   nothing.*
   (ADR-0044, ADR-0046, ADR-0040, ADR-0031)
11. **No terminal "gone" resolution on a single read — in any phase, boot included.** An order is
   ghost-resolved only after **continuous absence across the grace window** plus the fill-history
   cross-check. The window is not a property of the cadence that happens to be running: the
   startup mass rebuild puts an absent resting order to the same `GhostGate` the open-order cycle
   does, so there is one place a "gone" verdict may be reached and one clock behind it. *Boot is
   where this matters most and where the engine has least to work with. A restart moments after a
   placement ack can read a venue whose record has not reached the read node, and the
   recent-order protection window that exists for exactly that race is structurally unavailable
   there — `Cache.rebuild()` clears event recency, so every recovered saga reads `None` and the
   pre-filter has nothing to protect with. Grace is boot's only guard, which is the reason it may
   not be skipped there rather than a detail of the rebuild. Boot therefore **arms** the window
   and reports the pass successful: a read that succeeded has proved what the barrier asks of it,
   and deferring a verdict is not failing to prove one — freezing instead would spend the whole
   window and then fault startup over one absent order. The window runs from the boot instant, so
   a boot re-driven across it ghosts on the startup pass itself and a returning record resets it.
   The cost of getting this wrong is asymmetric: a genuinely resting order resolved `REJECTED` is
   abandoned with real exposure behind it, against a slower first ghost. Unchanged, and a
   different resolution: a `PENDING`/`SUBMITTED` saga the venue positively has no record of
   resolves `FAILED`.* (ADR-0011 inv 3, ADR-0010)
   A read taken while the order's place call is still open is not positive proof. It never
   counts toward that `FAILED` verdict. (ADR-0011 Resolutions, #640)
   A record seen in that window is still adopted. A place answer that then finds the saga past
   `LIVE` moves no state. It records the oid and the ack time, on a `FILLED` or `CANCELLED` saga
   too. A `FAILED`, `REJECTED` or `DENIED` saga keeps no oid. It logs the answer as
   `order.place_answer_after_terminal`. (ADR-0007, ADR-0026, #666)
12. **A venue read or cancel goes by the oid once the saga holds one.** A cloid is derived from
   the signal id, and the venue remembers every cloid ever placed on the account. A fresh store
   restarts the seq at 1, so a second life places the same cloid again, and a read by cloid can
   answer with either order. The oid names exactly one. Before the ack there is no oid, so the
   read goes by cloid, and the adapter must refuse a record the venue placed before the saga's
   own creation time, less the skew allowance. Its fills are never read. A record adopted from
   an earlier life moves money the venue never moved, and the real fill then faults the engine.
   The stray check may read a saga with no oid by an oid the open-order list named
   (`OrderRef.listed_oid`). The saga does not hold that oid, so the same refusal applies.
   (ADR-0011 inv 2, #354, #652)
13. **A closed set the engine branches on has a coverage test over its hand-written list.** A
   member nobody answers for fails silently, and that has happened once (#194). The rule is
   written once, in `tests/_support/closed_sets.py`: the list must cover the set exactly, both
   ways, and the failure names the side. It reads a Protocol, an `Enum` or a `Literal`. The
   instances today:
   - The observability catalog, walked by `tests/observability/test_catalog_walk.py`, with its
     field sets checked in `tests/observability/test_catalog.py`.
   - `DivergenceField`, walked from `tests/engine/test_reconcile_findings.py`: one producer per
     member, and the member found among what the pass measured.
   - The seam Protocols, claimed member by member through `tests/_support/seam_claims.py`, and
     the `Store` seam through `tests/adapters/store/test_store_contract.py`.
   - The adapters `AppConfig` can select, each of which must answer every shared gate its seam
     owes. `tests/_support/seam_answers.py` reads the answers. `tests/app/test_seam_answers.py`
     holds the map (#303).
   - The bus and store backends `AppConfig` can select, `BUS_BACKENDS` and `STORE_BACKENDS`,
     checked against the `Literal` in the same file.
   A new closed vocabulary the engine reads by member gets the same treatment. Prefer a producer
   per member over a name per member. A name is not a proof. (#194, #303)
14. **A terminal saga's resting order is cancelled, and no terminal saga is ever reopened.** The
   next open-order pass that reads the venue cancels it by oid. It confirms first, with a read by
   the saga's own ref. A saga with no oid is read once per oid listed under its cloid instead,
   and each listed order is judged on its own read. Two listed orders that both pass the age
   check are both cancelled. The list alone never triggers a cancel. Its fills are logged and
   never booked. A `DENIED` saga never sent, so an order under its cloid is external, and the
   engine never acts on an external order. (ADR-0063, #642, #652)
