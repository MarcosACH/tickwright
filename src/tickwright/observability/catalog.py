"""The catalog of every named event the engine may emit (ADR-0020).

``named_event`` raises on a name that is not here. A change that adds a
state-affecting path adds its name here too, and the catalog-walk test then
requires a test that emits it. Add a name only together with the code that emits it.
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

    # Position changes (``PortfolioProjection``, ADR-0045 §2). They are not bus
    # events, so the log is the only place to see them from outside. A flip
    # through zero emits ``closed``, then ``opened``.
    POSITION_OPENED = "position.opened"
    POSITION_CHANGED = "position.changed"
    POSITION_CLOSED = "position.closed"

    # A live ledger's opening balance, read once from the venue at the startup
    # barrier (``PortfolioProjection``, ADR-0042 §6). Nothing checks that number
    # again, so this line is the record of where it came from. Paper emits
    # nothing here, because its number is in the operator's config.
    ACCOUNT_MATERIALISED = "account.materialised"

    # Drops at the live feed (``HyperliquidFeed``, ADR-0023). ``lagged`` means the
    # engine was slow and a newer event replaced a waiting one. ``frame_dropped``
    # means the feed could not read a frame and skipped it.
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
    # how much it froze (ADR-0049). ``cycle`` means nothing after it was read: the
    # send failed, the venue refused it for the IP limit, or the open-order list
    # was unreadable. ``order`` means one order's body was unreadable and only
    # that order was skipped. A read for one order carries its cloid.
    RECONCILE_FROZEN = "reconcile.frozen"
    # A cancel sent for an order that rests on the venue under a terminal saga
    # (ADR-0063). The saga stays terminal, so this line is the only record.
    RECONCILE_STRAY_CANCELLED = "reconcile.stray_cancelled"
    # An order resting on the venue that no saga of ours sent (ADR-0063). The
    # engine never acts on it, so this line is how an operator learns of it.
    # It logs at ``warning``, because only the operator can cancel it (#656).
    RECONCILE_EXTERNAL_ORDER = "reconcile.external_order"

    # One completed check of the ledger against the venue account
    # (``LedgerReconciliation``, ADR-0034). It logs even when both sides agree.
    # If these lines stop, the check has stopped. Every field is a count:
    #
    # - ``tier_1``: gaps in stored state, held-back ones included. These heal.
    # - ``tier_2``: gaps in computed figures, small ones included. These never
    #   heal, and only a gap past the band can alert.
    # - ``unvalued``: Tier-2 figures not compared, because the symbol has no mark
    #   or no ``InstrumentSpec`` (ADR-0041 §6).
    # - ``suppressed``: Tier-2 gaps not alerted, because the mark was too old
    #   (ADR-0040 §6). A count above 0 on pass after pass means the marks are not
    #   fresh.
    # - ``deferred``: Tier-1 findings held back because a fill landed during the
    #   venue read, or a ledger write landed during the mode check (#700). A cash
    #   finding that waits for unconfirmed sizes counts here too (#582). It clears
    #   on a later pass.
    # - ``unconfirmed``: Tier-1 findings the last pass did not see. Each heals on
    #   the next pass if the same gap is still there (#574).
    # - ``unpriced``: size findings with no entry price from the venue, and a cash
    #   finding that waits for one. It stays until the venue prices the symbol.
    # - ``cleared``: Tier-2 alerts dropped after a check on new marks (#682). It is
    #   0 or every alert, because one check must clear them all (#690).
    ACCOUNT_RECONCILED = "account.reconciled"
    # The venue account read failed, so nothing was compared or healed (ADR-0011
    # inv 1). ``scope=cadence`` costs one pass. ``scope=barrier`` is a failed read
    # at boot, which is retried until the startup budget runs out and the engine
    # faults.
    ACCOUNT_RECONCILE_FROZEN = "account.reconcile_frozen"
    # One Tier-1 heal that was booked (ADR-0034). ``ledger`` and ``venue`` are the
    # two sides before the heal. ``symbol`` is ``None`` for a cash heal.
    # ``event_id`` is the key the heal was applied under. It says which pass made
    # the heal. The store does not keep it, so this line is the only record of the
    # heal. A finding that was not healed logs nothing here. It is counted on
    # ``account.reconciled``.
    ACCOUNT_HEALED = "account.healed"
    # A cash heal was refused, because the venue's account abstraction mode is not
    # verified (ADR-0046 §4). Cash is no longer corrected. Position heals go on.
    #
    # ``reason=changed``: the venue answered with a mode we do not support. Put
    # the mode back in the venue UI.
    # ``reason=unreadable``: the read failed. The ``exchange.request_failed`` line
    # just before it says why.
    ACCOUNT_MODE_UNVERIFIED = "account.mode_unverified"
    # A computed figure differs from the venue's by more than the band allows
    # (ADR-0040 §6). It only alerts. Tier-2 figures are never stored, so there is
    # nothing to heal. ``marks`` names the mark behind each term and its age
    # (#682). ``rechecked`` is how many checks ran in the wait for new marks. Zero
    # means no new mark was checked (#690).
    VALUATION_DIVERGENCE = "valuation.divergence"
    # The venue's leverage or margin mode for a held symbol is not the configured
    # pair (ADR-0044 §10). It only alerts and never pushes the config again. An
    # operator may have lowered the leverage in the venue UI to cut risk. The
    # margin model keeps using the ``configured_*`` pair.
    #
    # ``declared=false`` means no config names this symbol, as with a position
    # opened by hand. The ``configured_*`` pair is then the default, so there is
    # no config entry to fix.
    LEVERAGE_DIVERGENCE = "leverage.divergence"

    # A live request got no usable answer (``HyperliquidExchange``). Either the
    # transport failed and the outcome is unknown, or the body could not be
    # parsed. Neither is venue truth (ADR-0011 inv 1), so no order status is
    # reported. Reconcile resolves an in-flight order later (ADR-0008 rule 2). A
    # placement whose send failed also publishes an ``OrderRefusedReport``, which
    # moves no saga (ADR-0056).
    # ``request`` names the venue request, such as ``place`` or ``userFills``.
    # ``cloid`` is ``None`` when the request has no order.
    EXCHANGE_REQUEST_FAILED = "exchange.request_failed"
    # The venue refused a whole action at HTTP 200, for a bad nonce, a bad
    # signature or a rate limit (``HyperliquidExchange``). It judged no order, so
    # no order status is reported and reconcile resolves the order (ADR-0008 rule
    # 2). A refused placement also publishes an ``OrderRefusedReport``, which moves
    # no saga (ADR-0056).
    # ``oid`` is the order's venue id where it has one. A hand-placed order has no
    # cloid, so ``oid`` is the only thing that names it.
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
    # At boot, a held position already had the configured mode and leverage, so
    # nothing was sent (``push_leverage``, ADR-0044 §7). A flat symbol logs
    # nothing. Its pair is always sent, and the venue's answer does not say
    # whether that changed anything (#142).
    EXCHANGE_LEVERAGE_UNCHANGED = "exchange.leverage_unchanged"


# The exact fields each event carries (#338). A field with no value is sent as
# ``None`` and never left out, so an operator can rely on one shape per event.
FIELDS: dict[NamedEvent, frozenset[str]] = {
    # The ambient context adds the cloid and signal_id to these, so they are not
    # listed.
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


# The events logged at ``warning``. Every other event is ``info`` (ADR-0020).
# An event goes here when the engine keeps running but an operator must act.
#
# ``venue.socket_dropped`` is here although the engine reconnects by itself. One
# drop needs nothing, but a drop every minute does (#672).
#
# ``reconcile.stray_cancelled`` stays ``info``, even with unbooked fills. The
# engine cancels the order itself, and ledger reconciliation books the position.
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
