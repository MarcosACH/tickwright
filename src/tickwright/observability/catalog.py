"""The named-event catalog — the one importable, walkable list of every named
lifecycle event the engine may emit (ADR-0020).

Membership is the contract. ``named_event`` accepts only a ``NamedEvent`` (or a
string equal to one), so a typo or an undocumented name raises at the call site
rather than shipping a silent, un-asserted log record. The catalog is
deliberately *closed*: a change that adds a state-affecting path adds its name
here too. The catalog-walk test then forces a path and a test to exist for it.

Only names whose emitting path already ships live here; the ADR-0020 vocabulary
is the roadmap, this enum is what is wired today.
"""

from enum import StrEnum


class NamedEvent(StrEnum):
    """Every named lifecycle event with a shipping emit path (ADR-0020)."""

    # Signal handling → saga transitions (``ExecutionManager``).
    ORDER_PLACED = "order.placed"
    ORDER_SUBMITTED = "order.submitted"
    ORDER_LIVE = "order.live"
    ORDER_PARTIALLY_FILLED = "order.partially_filled"
    ORDER_FILLED = "order.filled"
    ORDER_DENIED = "order.denied"
    ORDER_REJECTED = "order.rejected"
    ORDER_FAILED = "order.failed"
    ORDER_CANCELLED = "order.cancelled"
    # The venue took an order whose saga says it never did: FAILED, REJECTED
    # or DENIED (#666). No saga moves, so this line is the only record that
    # the order may rest. The open-order pass cancels it if it still does
    # (ADR-0063).
    ORDER_PLACE_ANSWER_AFTER_TERMINAL = "order.place_answer_after_terminal"

    # Position changes (``PortfolioProjection``, ADR-0045 §2). A position change
    # is an *output* derived from a fill already on the bus, so it is
    # deliberately not a bus event — which makes this catalog the only place it
    # is observable from outside. A flip through zero emits ``closed`` then
    # ``opened``: the residual opens a fresh average-cost record.
    POSITION_OPENED = "position.opened"
    POSITION_CHANGED = "position.changed"
    POSITION_CLOSED = "position.closed"

    # The live account row created at the startup barrier from the venue's own
    # account read (``PortfolioProjection``, ADR-0042 §6/ADR-0043 §6). Named
    # because the derivation happens once and is never checked again: live
    # genesis is provenance only, so this record is the only account of where a
    # ledger's opening balance came from. Paper's genesis seed emits nothing —
    # its number is in the operator's own config, not read from anywhere.
    ACCOUNT_MATERIALISED = "account.materialised"

    # Live-feed ingress: a conflation drop under backpressure, and a
    # malformed-frame drop that is skipped instead of faulting the engine
    # (``HyperliquidFeed``, ADR-0023).
    FEED_LAGGED = "feed.lagged"
    FEED_FRAME_DROPPED = "feed.frame_dropped"
    # A mark outage (#717): a traded symbol had no new mark for longer than
    # ``mark_stale_after_seconds``. The engine checks the latest marks on a
    # cadence, so every feed gets it. It changes no order decision.
    FEED_MARK_STALE = "feed.mark_stale"
    # The outage ended. ``gap_seconds`` runs from the last mark before it to
    # the newest mark the check saw. A symbol that had no mark yet counts
    # from the engine's first check.
    FEED_MARK_RESUMED = "feed.mark_resumed"

    # A venue socket ended without a stop, and the session will reconnect
    # (``WsSession``, #672). ``subscription`` says which socket it was.
    VENUE_SOCKET_DROPPED = "venue.socket_dropped"
    # The session could not open and subscribe a new socket after a drop, and
    # will try again after its backoff (``WsSession``, #726). One record per
    # failed try.
    VENUE_RECONNECT_FAILED = "venue.reconnect_failed"
    # A new socket is subscribed after at least one failed try (#737).
    # ``down_seconds`` runs from the drop to the subscribe. A reconnect that
    # works on its first try logs nothing here, since every drop already logs.
    VENUE_RECONNECTED = "venue.reconnected"

    # Engine lifecycle (``Engine`` runner, ADR-0024).
    ENGINE_BARRIER_CLEARED = "engine.barrier_cleared"
    ENGINE_FEED_STARTED = "engine.feed_started"
    ENGINE_FAULTED = "engine.faulted"
    ENGINE_STOP_HOOK_FAILED = "engine.stop_hook_failed"
    # The last event of a normal run that stopped cleanly. It comes after the
    # teardown because only a finished teardown proves the stop was clean. A log
    # that ends without it ended in a crash, a kill or a fault (#605).
    ENGINE_STOPPED = "engine.stopped"

    # Operator exit runs (``Engine`` with an ``ExitJob``, ADR-0060).
    # ``exit.finished`` is the last event of every exit run that booted.
    # ``exit.refused`` is the only event of one the store check turned away.
    EXIT_REFUSED = "exit.refused"
    EXIT_NEW_STORE = "exit.new_store"
    EXIT_FINISHED = "exit.finished"
    EXIT_UNGUARDED = "exit.unguarded"
    CANCEL_ALL_ORDERS_REMAIN = "cancel_all.orders_remain"
    FLATTEN_DRY_ATTEMPT = "flatten.dry_attempt"
    FLATTEN_GAVE_UP = "flatten.gave_up"
    FLATTEN_RATE_LIMITED = "flatten.rate_limited"
    FLATTEN_PRICE_REFUSED = "flatten.price_refused"
    FLATTEN_VERDICT_WAIT = "flatten.verdict_wait"

    # Pre-trade kill switch (``PreTradeGuard``).
    GUARD_KILL_SWITCH_TRIPPED = "guard.kill_switch_tripped"
    GUARD_KILL_SWITCH_RESET = "guard.kill_switch_reset"
    # A boot that loads a tripped switch from the store. Without it, a halt set in
    # an earlier process stays silent until the first denied order (#639).
    GUARD_KILL_SWITCH_RESTORED = "guard.kill_switch_restored"

    # Strategy containment (``StrategyHost``).
    STRATEGY_ERROR = "strategy.error"
    STRATEGY_SNAPSHOT_INCOMPATIBLE = "strategy.snapshot_incompatible"
    # A strategy sent a cancel for another strategy's order. The
    # ``ExecutionManager`` ignores it, and this line is the only sign of the
    # strategy's bug (#740).
    STRATEGY_FOREIGN_CANCEL = "strategy.foreign_cancel"

    # Reconciliation verdicts (``Reconciler``).
    INFLIGHT_RECONCILED = "inflight.reconciled"
    RECONCILE_RECENCY_SKIPPED = "reconcile.recency_skipped"
    GHOST_RECONCILED = "ghost.reconciled"
    # A venue read that failed, healing nothing (ADR-0011 inv 1). ``scope`` says
    # how much it froze: ``cycle`` when the send died — the venue may be
    # unreachable, so nothing behind that order was read — or ``order`` when the
    # body arrived unreadable, where that order alone was skipped and the rest of
    # the pass reconciled normally (ADR-0049). Both carry the cloid, so the field
    # is the only thing telling an outage from a venue contract change.
    RECONCILE_FROZEN = "reconcile.frozen"
    # A cancel sent for an order that rests on the venue under a terminal saga
    # (ADR-0063). The saga stays terminal, so this line is the only record.
    RECONCILE_STRAY_CANCELLED = "reconcile.stray_cancelled"
    # An order resting on the venue that no saga of ours sent (ADR-0063). The
    # engine never acts on it, so this line is how an operator learns of it.
    # It logs at ``warning``, because only the operator can cancel it (#656).
    RECONCILE_EXTERNAL_ORDER = "reconcile.external_order"

    # One completed account-grain cycle (``LedgerReconciliation``, ADR-0034).
    # Emitted on every pass, agreeing or not: the cycle is the *only* evidence
    # the ledger was cross-checked against the venue at all, and a record that
    # appeared solely on disagreement could not tell a healthy book from a
    # cadence that stopped running.
    #
    # Carries what the pass *found* — ``tier_1``/``tier_2`` counts, as its two
    # order-grain siblings carry their ``resolution``. The heals and the alerts
    # have their own records below. ``unvalued`` is the third
    # outcome those counts would hide: a Tier-2 figure the ledger cannot compute.
    # Its mark is absent, or its ``InstrumentSpec`` is. It is dropped and not
    # reported (ADR-0041 §6). Without the count, a pass that never looked would
    # read like one that agreed.
    # ``suppressed`` is the fourth, and the other half of that pair: a figure
    # that *was* computed, cleared the band, and was withheld anyway because the
    # mark behind it was too old to band (ADR-0040 §6). The two range over
    # different sets — dropped before the band against withheld after it — which
    # is what lets an operator tell a book that was never valued from one whose
    # mark stream froze. Either count alone reads as the silence a healthy book
    # also produces.
    #
    # ``deferred`` and ``unpriced`` do the same for Tier-1 (#335). A finding
    # the pass held back is still inside ``tier_1``, so a pass that deferred
    # read like one that healed. ``deferred`` counts the findings a fill inside
    # the venue read held back, and the heals a write inside the mode check made
    # stale (#700). It clears on the next pass. ``unpriced`` counts
    # the size findings the venue posts no entry price for. It persists while
    # the venue does not price the symbol. Two counts and not one, because a
    # stuck symbol must not read like a busy one. A cash finding can also wait
    # for a size finding (#582). It is counted in ``unpriced`` when a size has no
    # price, and in ``deferred`` when the sizes are only unconfirmed.
    #
    # ``unconfirmed`` counts the Tier-1 findings the last pass did not see. Each
    # one heals on the next pass if the same gap is still there (#574).
    #
    # ``cleared`` counts the Tier-2 alerts dropped by the checks in the wait for
    # new marks (#682). It is 0 or every alert, because one check must clear
    # them all (#690).
    ACCOUNT_RECONCILED = "account.reconciled"
    # The same grain's failed read: the account anchor came back empty, so
    # nothing was inferred from it rather than reading an outage as a flat book
    # (ADR-0011 inv 1). Its own name beside the order grain's ``reconcile.frozen``
    # because the grain differs — this one froze a whole account cross-check, not
    # a cloid — and because the two never share a scope field.
    #
    # Covers **both** of the account read's callers, deliberately: the cadence,
    # where a freeze costs one pass, and the startup barrier's materialisation,
    # where it exhausts the startup budget and faults the process. One anchor
    # failing one way is one name — an operator telling an outage at boot from
    # an outage an hour in reads the ``scope`` field (``barrier``/``cadence``),
    # not a second vocabulary. That is the same call ``reconcile.frozen`` makes
    # one grain up: the catalog is closed and nothing routes on the difference,
    # but the cost differs by the whole run, so plenty reads it.
    ACCOUNT_RECONCILE_FROZEN = "account.reconcile_frozen"
    # One Tier-1 heal the cycle actually booked — the "why did it move" record
    # ADR-0034 requires of every correction, emitted once per heal rather than
    # once per pass because the pass's own record counts findings and a count
    # cannot answer what a moved ledger moved *between*.
    #
    # Carries both sides (``ledger``/``venue``) for ``Divergence``'s reason: a
    # delta alone tells a missed fill from a duplicated one in neither
    # direction. ``symbol`` is ``None`` on the cash correction, which is held at
    # the account grain (ADR-0041 §2), and ``field`` distinguishes the two.
    #
    # ``event_id`` is the key the synthetic was applied under, not a fresh id
    # for the record: it is what joins a healed partition in the store back to
    # the pass that booked it, and what identifies a redelivered heal as the one
    # that was deduped rather than a second correction.
    #
    # A finding the cycle could not heal emits nothing here — it stays a
    # Divergence on the pass's own count — because a record of a heal that never
    # landed is worse than the silence: it would close the audit question it
    # exists to answer with the wrong answer. What it was held back for is
    # counted on ``account.reconciled`` (``deferred``, ``unconfirmed``,
    # ``unpriced``) instead.
    ACCOUNT_HEALED = "account.healed"
    # The cash heal the cycle refused because the venue's account abstraction
    # mode could no longer be verified (ADR-0046 §4). The account grain's
    # cross-check has stopped; the position grain and the local ledger carry on.
    #
    # Deliberately **not** a ``*_DIVERGENCE``. Its two neighbours report a
    # number disagreeing with the venue; this one reports that the two numbers
    # can no longer be compared at all, which is a different thing to page on —
    # a divergence asks which side is wrong, this asks nobody anything until an
    # operator puts the account back.
    #
    # ``reason`` carries ``changed`` against ``unreadable``, the one distinction
    # the control flow does *not* make: both fail closed, because an unverified
    # mode is not evidence of an unchanged one. It exists for the operator, who
    # is sent to the venue UI by one and to the network by the other.
    #
    # The ``unreadable`` half arrives **beneath** an ``EXCHANGE_REQUEST_FAILED``
    # naming the ``userAbstraction`` read that failed, since a mode the adapter
    # could not read is a failed venue read like any other. Two records rather
    # than one because they answer different questions: that one says why the
    # venue could not be read and quotes the body, this one says what the engine
    # stopped doing about it. A ``changed`` mode has no such pair — the venue
    # answered, and the answer was a mode we refuse.
    ACCOUNT_MODE_UNVERIFIED = "account.mode_unverified"
    # A Tier-2 figure the cycle recomputed and the venue's own number disagreed
    # with by more than the band allows (ADR-0040 §6). **Alert-only, always**:
    # Tier-2 is recomputed from ``(position, mark)`` on every read and never
    # stored, so there is nothing here to heal — a stale mark is not a wrong
    # ledger, and a correction would be one applied to a number that will be
    # thrown away and derived again on the next read.
    #
    # Carries ``field``/``symbol``/``ledger``/``venue``, the shape
    # ``account.healed`` carries and for the same reason: a delta cannot tell a
    # mark the engine has not seen yet from a position it has mis-valued. It
    # deliberately does **not** carry the band it broke, because the band is
    # config an operator already has.
    #
    # ``marks`` names the mark behind each term of the figure and its age (#682).
    # ``rechecked`` is the number of checks made in the wait for new marks. Zero
    # means no new mark was checked (#690).
    VALUATION_DIVERGENCE = "valuation.divergence"
    # The venue's stored leverage or margin mode for a held symbol no longer
    # equal to the pair config asked for (ADR-0044 §10). Its neighbour above
    # reports a *computed* number drifting inside a tolerance; this reports a
    # discrete **operator setting**, so the comparison is an exact match and
    # there is no band — a pair has nothing to measure a tolerance in.
    #
    # **Alert-only, and specifically never a re-push.** An operator who lowers a
    # leverage in the venue UI to de-risk a live position is making a decision
    # about live risk with more context than a config file has; an engine that
    # re-imposed the boot-time value would undo that silently, and at the moment
    # it matters most. Config wins at startup, the venue wins in flight.
    #
    # Carries ``symbol`` plus **both** pairs, spelled out —
    # ``configured_mode``/``configured_leverage`` against
    # ``venue_mode``/``venue_leverage``. Configured rather than "ledger",
    # because the engine's side of this comparison is what an operator wrote and
    # not a figure the ledger accumulated, which is the one place this record's
    # vocabulary parts from its two neighbours'. Both sides ride it for the
    # reason they do: the operator who made the change is being told which of
    # the two settings the margin model keeps computing against.
    #
    # Plus one bit, ``declared``, which is the caveat on that word. The check
    # ranges over the venue's rows, so it reaches a symbol the resolved book
    # never named — a leftover position, or one opened by hand — where the
    # engine's side is the safe fallback rather than a choice. Still alerted,
    # because the fallback is what the margin model really computes that row
    # against once the Tier-1 heal books it in; but ``declared=false`` is
    # different advice, and an operator sent to reconcile a config that does not
    # mention the symbol is being sent to the wrong file.
    LEVERAGE_DIVERGENCE = "leverage.divergence"

    # A live-exchange request that yielded no usable answer, on either path and
    # for either reason (``HyperliquidExchange``): a send or read that failed in
    # **transport** — outcome unknown, no report emitted — or a 200-OK body the
    # adapter cannot **parse**, which is a failed read and never venue truth
    # (ADR-0011 inv 1). ``request`` names the venue request (``place``,
    # ``cancel``, ``userFills``, ``clearinghouseState``, …); ``cloid`` is
    # ``None`` where the request has no order, as on the account-grain read.
    # Nothing is reported either way — reconcile-by-cloid resolves an
    # in-flight order (ADR-0008 rule 2) and the account-grain cycle freezes.
    EXCHANGE_REQUEST_FAILED = "exchange.request_failed"
    # Live-exchange write path: the venue refused the whole action envelope (bad
    # nonce/signature, an action rate-limit) at HTTP 200 — distinct from a failed
    # transport and from a per-order REJECTED. No report; reconcile-by-cloid owns
    # the in-flight order (``HyperliquidExchange``, ADR-0008 rule 2). ``oid`` is
    # the order's venue id where it has one. A hand-placed order has no cloid,
    # so ``oid`` is the only thing that names it.
    EXCHANGE_ACTION_REJECTED = "exchange.action_rejected"
    # The venue judged one order and refused it (a per-order REJECTED). The
    # engine's ``order.rejected`` carries only the reason. This line adds the
    # price we sent and, for a MARKET, the trade and mark its bound used
    # (ADR-0030, ADR-0059). Without them the log cannot say why a price was
    # refused (#601). ``last_trade`` and ``mark`` are ``None`` for a LIMIT.
    EXCHANGE_ORDER_REJECTED = "exchange.order_rejected"
    # An IOC order that matched nothing. The saga ends CANCELLED, not REJECTED,
    # because nothing was refused (ADR-0007, #632). The fields are the ones
    # ``exchange.order_rejected`` has. A market order mostly matches nothing
    # when its bound was off, so the prices behind the bound say why.
    EXCHANGE_ORDER_UNMATCHED = "exchange.order_unmatched"
    # The open-orders read listed a spot order, and the adapter left it out.
    # The engine trades perps only, so cancel all does not pull it. Named so an
    # operator sees what stays resting (``HyperliquidExchange``, #470).
    EXCHANGE_SPOT_ORDER_SKIPPED = "exchange.spot_order_skipped"
    # The boot-time leverage push declining to write: the venue already holds a
    # position at the configured mode and leverage, so nothing was sent
    # (``preflight.push_leverage``, ADR-0044 §7). Carries ``symbol``/``mode``/
    # ``leverage`` — the grain an operator compares against config.
    #
    # Named from the **skip** branch and only from it, which is not where a
    # reader expects to find it. A no-op ``updateLeverage`` returns the identical
    # ``ok`` envelope a real change does (measured in #142), so the write path
    # cannot tell the two apart; the branch that declined to write is the one
    # place "already aligned" is knowable at all. There is deliberately no
    # counterpart naming a push that *did* land — the push runs once at boot and
    # never again, so the absence of this name over a symbol in the book is what
    # says the venue was moved.
    EXCHANGE_LEVERAGE_UNCHANGED = "exchange.leverage_unchanged"


# The field set each event carries, pinned beside its name (#338). The name
# alone let a field's presence or spelling vary per call site with no test going
# red. A field that is sometimes absent is declared and sent as ``None``: one
# shape per event, so an operator can key on it.
FIELDS: dict[NamedEvent, frozenset[str]] = {
    # Correlation ids (cloid, signal_id) ride the ambient context, so a saga
    # transition carries nothing of its own but a terminal's ``reason``.
    NamedEvent.ORDER_PLACED: frozenset(),
    NamedEvent.ORDER_SUBMITTED: frozenset(),
    NamedEvent.ORDER_LIVE: frozenset(),
    NamedEvent.ORDER_PARTIALLY_FILLED: frozenset(),
    NamedEvent.ORDER_FILLED: frozenset(),
    NamedEvent.ORDER_DENIED: frozenset({"reason"}),
    NamedEvent.ORDER_REJECTED: frozenset({"reason"}),
    NamedEvent.ORDER_FAILED: frozenset({"reason"}),
    NamedEvent.ORDER_CANCELLED: frozenset(),
    NamedEvent.ORDER_PLACE_ANSWER_AFTER_TERMINAL: frozenset({"saga_state", "venue_oid"}),
    # One shape for the fill path and the funding-accrual path alike.
    NamedEvent.POSITION_OPENED: frozenset({"strategy_id", "symbol", "size", "funding"}),
    NamedEvent.POSITION_CHANGED: frozenset({"strategy_id", "symbol", "size", "funding"}),
    NamedEvent.POSITION_CLOSED: frozenset({"strategy_id", "symbol", "size", "funding"}),
    NamedEvent.ACCOUNT_MATERIALISED: frozenset({"account_id", "genesis_collateral"}),
    NamedEvent.FEED_LAGGED: frozenset({"symbol", "event_id", "stream"}),
    NamedEvent.FEED_FRAME_DROPPED: frozenset({"frame", "row"}),
    NamedEvent.FEED_MARK_STALE: frozenset({"symbol", "last_mark_at", "age_seconds"}),
    NamedEvent.FEED_MARK_RESUMED: frozenset({"symbol", "gap_seconds"}),
    NamedEvent.VENUE_SOCKET_DROPPED: frozenset(
        {"subscription", "closed_by", "close_code", "close_reason"}
    ),
    NamedEvent.VENUE_RECONNECT_FAILED: frozenset({"subscription", "error", "down_seconds"}),
    NamedEvent.VENUE_RECONNECTED: frozenset({"subscription", "down_seconds"}),
    NamedEvent.ENGINE_BARRIER_CLEARED: frozenset(),
    NamedEvent.ENGINE_FEED_STARTED: frozenset(),
    NamedEvent.ENGINE_FAULTED: frozenset({"error"}),
    NamedEvent.ENGINE_STOP_HOOK_FAILED: frozenset({"hook", "error"}),
    NamedEvent.ENGINE_STOPPED: frozenset(),
    NamedEvent.EXIT_REFUSED: frozenset({"reason", "store", "holder"}),
    NamedEvent.EXIT_NEW_STORE: frozenset({"store", "warning"}),
    NamedEvent.EXIT_FINISHED: frozenset({"job", "outcome", "exit_code", "left"}),
    NamedEvent.EXIT_UNGUARDED: frozenset({"warning"}),
    NamedEvent.CANCEL_ALL_ORDERS_REMAIN: frozenset({"orders"}),
    NamedEvent.FLATTEN_DRY_ATTEMPT: frozenset({"symbol", "count", "reason"}),
    NamedEvent.FLATTEN_GAVE_UP: frozenset({"symbol", "size"}),
    NamedEvent.FLATTEN_RATE_LIMITED: frozenset({"symbol", "limit"}),
    NamedEvent.FLATTEN_PRICE_REFUSED: frozenset({"symbol"}),
    NamedEvent.FLATTEN_VERDICT_WAIT: frozenset({"symbol"}),
    NamedEvent.GUARD_KILL_SWITCH_TRIPPED: frozenset({"reason"}),
    NamedEvent.GUARD_KILL_SWITCH_RESET: frozenset(),
    NamedEvent.GUARD_KILL_SWITCH_RESTORED: frozenset({"reason", "tripped_at"}),
    NamedEvent.STRATEGY_ERROR: frozenset({"strategy_id", "event_id", "error"}),
    NamedEvent.STRATEGY_SNAPSHOT_INCOMPATIBLE: frozenset({"strategy_id", "error"}),
    NamedEvent.STRATEGY_FOREIGN_CANCEL: frozenset(
        {"strategy_id", "target_signal_id", "owner_strategy_id", "cloid"}
    ),
    NamedEvent.INFLIGHT_RECONCILED: frozenset({"resolution"}),
    NamedEvent.RECONCILE_RECENCY_SKIPPED: frozenset(),
    NamedEvent.GHOST_RECONCILED: frozenset({"resolution"}),
    NamedEvent.RECONCILE_FROZEN: frozenset({"scope"}),
    NamedEvent.RECONCILE_STRAY_CANCELLED: frozenset(
        {"saga_state", "venue_oid", "unbooked_trade_ids", "unbooked_quantity", "unbooked_fee"}
    ),
    NamedEvent.RECONCILE_EXTERNAL_ORDER: frozenset({"venue_oid"}),
    NamedEvent.ACCOUNT_RECONCILED: frozenset(
        {
            "tier_1",
            "tier_2",
            "unvalued",
            "suppressed",
            "deferred",
            "unconfirmed",
            "unpriced",
            "cleared",
        }
    ),
    NamedEvent.ACCOUNT_RECONCILE_FROZEN: frozenset({"scope"}),
    NamedEvent.ACCOUNT_HEALED: frozenset({"field", "symbol", "ledger", "venue", "event_id"}),
    NamedEvent.ACCOUNT_MODE_UNVERIFIED: frozenset({"reason"}),
    NamedEvent.VALUATION_DIVERGENCE: frozenset(
        {"field", "symbol", "ledger", "venue", "marks", "rechecked"}
    ),
    NamedEvent.LEVERAGE_DIVERGENCE: frozenset(
        {
            "symbol",
            "configured_mode",
            "configured_leverage",
            "declared",
            "venue_mode",
            "venue_leverage",
        }
    ),
    # ``cloid`` is ``None`` on the account-grain read, which has no order.
    NamedEvent.EXCHANGE_REQUEST_FAILED: frozenset({"request", "cloid", "error"}),
    NamedEvent.EXCHANGE_ACTION_REJECTED: frozenset({"request", "cloid", "oid", "reason"}),
    NamedEvent.EXCHANGE_ORDER_REJECTED: frozenset(
        {"cloid", "reason", "price", "last_trade", "mark"}
    ),
    NamedEvent.EXCHANGE_ORDER_UNMATCHED: frozenset(
        {"cloid", "reason", "price", "last_trade", "mark"}
    ),
    NamedEvent.EXCHANGE_SPOT_ORDER_SKIPPED: frozenset({"coin", "oid"}),
    NamedEvent.EXCHANGE_LEVERAGE_UNCHANGED: frozenset({"symbol", "mode", "leverage"}),
}


# The events logged at ``warning``. Every other event is ``info``. The level
# belongs to the event, not the call site, so one name always has one level.
# An event lands here when the engine keeps running but an operator must act.
#
# ``reconcile.stray_cancelled`` stays ``info``, even with unbooked fills. The
# engine cancels the order itself, and ledger reconciliation books the position.
#
# ``venue.socket_dropped`` is a warning even though the engine reconnects by
# itself. One drop needs nothing. A drop every minute does, and the operator
# can only see that pattern if each drop is visible (#672, ADR-0020).
#
# ``feed.mark_stale`` is a warning because the log is the only place a quiet
# feed shows (#717).
#
# ``venue.reconnect_failed`` is a warning for the same reason. The funding
# socket is quiet between hourly payments, so it has no stale mark to show an
# outage. Only this record says it cannot come back (#726).
#
# ``venue.reconnected`` stays ``info``. The socket came back by itself, so the
# operator has nothing to do (#737).
#
# ``strategy.foreign_cancel`` is a warning. Nothing moved, but the strategy has
# a bug its author must fix (#740).
WARNINGS: frozenset[NamedEvent] = frozenset(
    {
        NamedEvent.FEED_MARK_STALE,
        NamedEvent.GUARD_KILL_SWITCH_RESTORED,
        NamedEvent.RECONCILE_EXTERNAL_ORDER,
        NamedEvent.STRATEGY_FOREIGN_CANCEL,
        NamedEvent.VENUE_RECONNECT_FAILED,
        NamedEvent.VENUE_SOCKET_DROPPED,
    }
)
