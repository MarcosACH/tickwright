"""Domain error taxonomy.

An ``InvariantViolation`` is the fail-fast class (ADR-0014): an illegal saga
transition or a broken engine assumption. It is never logged and skipped as a
handler error. It always faults the engine.
"""


class InvariantViolation(Exception):
    """A load-bearing engine invariant was broken (fail-fast, ADR-0014)."""


class OpenOrdersReadBeforeStart(InvariantViolation):
    """A strategy read its open orders before the strategies started (ADR-0041 §3).

    In the constructor the order ``Cache`` is still empty, because the engine
    rebuilds it later. A read there would report no orders while orders rest at
    the venue. After the rebuild and before the startup barrier, the ``Cache``
    holds state the venue has not proven. The read opens at the top of
    ``start()``, so ``restore()`` is the first place it works."""


class StartupReconciliationTimeout(InvariantViolation):
    """The startup barrier could not reconcile against the venue in time
    (ADR-0024). The engine goes ``FAULTED`` and exits non-zero rather than trade
    on unverified state (ADR-0011)."""


class BootRefusal(InvariantViolation):
    """The engine refused to start, and a restart with the same config and store
    refuses again (ADR-0024). The run exits 2, so a supervisor stops retrying.

    Each refusal comes before any order, so nothing at the venue moved. A cause
    a retry can fix, such as a held lock or a slow read, must not inherit it.
    """


class StoreAccountMismatch(BootRefusal):
    """The durable ledger and the venue's ``AccountSpec`` disagree about the
    account this engine is trading (ADR-0042 §3, ADR-0043 §10).

    Raised from the **first** startup step, before the order cache is rebuilt.
    It covers two conditions that can never both hold:

    - The recorded fields disagree with what the adapter declares. The message
      names every one of them.
    - A paper store has order history and no ledger (ADR-0043 §8). It cannot be
      backfilled, because old events carry no fee and no funding. A rebuilt
      ledger would record zero for money that was really charged.

    The operator's remedy is the same for both: use a fresh store, or restore the
    declared values.
    """


class StoreLockHeld(InvariantViolation):
    """Another process holds this store's lock, so this engine must not touch it
    (ADR-0052). The message is the holder's detail, which says how to end it.
    Under a supervisor the engine is restarted, so it retries until the holder
    is gone."""


class StoreNeverUsed(InvariantViolation):
    """No engine has used this store, so an exit run must not boot on it
    (ADR-0052). It is almost always the wrong directory. The message is the
    store's name, so the operator can see where the run looked."""


class VenueFactUnsupported(InvariantViolation):
    """The venue said something this engine cannot act on, and it will say the
    same thing forever (ADR-0048). Two conditions qualify:

    - A fact the engine understands and cannot represent: a fill fee or a funding
      payment settled in a token other than USDC (ADR-0029).
    - A **delivery** on a money channel that could not be read at all. A websocket
      message arrives whole or not at all, so this is a contract change and not a
      cut-off message.

    The test is that **no retry can ever succeed**. That is why this is not in the
    venue's ``UNREADABLE`` vocabulary, where a second read may work. It faults the
    engine at the first read, and the message names the fact. Only an operator
    can resolve it.
    """


class VenueReadUnresolvable(InvariantViolation):
    """A venue body stayed unreadable for its whole time budget, so no later pass
    is expected to resolve it (ADR-0049). The body is one order's, or the
    account's open-order list.

    Here nothing could be read. In ``VenueFactUnsupported`` the engine knows at
    the first read that no retry can help. **This one is inferred by waiting.** A
    single unreadable body may be cut off, so it is skipped and read again.

    The engine faults rather than resolve the order. ``FAILED`` or ``REJECTED``
    would be a guess about an order that may still be live and filling. The
    message names the cloid when there is one. The ``EXCHANGE_REQUEST_FAILED``
    logs behind it quote each body.
    """


class VenueAccountModeUnsupported(BootRefusal):
    """The venue reported an account mode outside Manual/Standard (ADR-0046 §3).
    A mode that could not be read is ``VenueAccountModeUnreadable``.

    In a pooled mode the perps account holds only part of the money. Equity and
    free margin then read an order of magnitude low, and nothing in the response
    says so. No account number can be trusted, so nothing may run.
    """


class VenueAccountModeUnreadable(InvariantViolation):
    """The engine could not read the venue account's mode within the startup
    budget (ADR-0046 §3), so it refuses to start rather than guess the mode.

    Not a ``BootRefusal``. A dark venue is a network problem, and a restart can
    fix it, so the run exits 1 and its supervisor retries (ADR-0024).
    """


class VenueLeverageMismatch(InvariantViolation):
    """The venue holds a position at a leverage or margin mode the configured
    ``LeverageSpec`` disagrees with (ADR-0044 §5).

    At boot the engine pushes config to the venue for every flat symbol. It never
    does that to a *held* position, because the write would move real collateral.
    The operator may have lowered the leverage in the venue UI to cut risk. The
    engine cannot tell that from an old config, so it refuses to guess.

    The message names every disagreeing symbol, with the config pair and the
    venue pair, because either side may be the wrong one.
    """


class VenueLeveragePushFailed(InvariantViolation):
    """The boot-time leverage push did not complete (ADR-0044 §6). Either a call
    kept failing until the startup budget ran out, or the venue refused the
    write. A refusal is never retried, and the message quotes it.

    The venue may hold a leverage the config does not describe, so the engine
    must not start. This is not ``VenueLeverageMismatch``, where the venue
    reported a held position at another setting.
    """


class LeverageOutOfBounds(InvariantViolation):
    """A configured ``LeverageSpec`` does not satisfy its instrument's bound
    (ADR-0044 §9): ``1 ≤ leverage ≤ spec.max_leverage``, or the symbol carries
    no ``InstrumentSpec`` to bound it at all.

    Raised from ``Exchange.start()`` on live and on paper, because the adapter
    owns the specs. The message names every offending symbol. It reports the two
    conditions as separate clauses, because the remedies differ. A leverage out
    of bounds is the operator's to lower. A missing spec is a gap in the
    exchange's instruments.
    """


class VenueSubscriptionUnreachable(InvariantViolation):
    """A venue subscription the boot has to open kept refusing until the
    startup budget ran out (ADR-0024 step 4, #300).

    The boot opens this socket itself. Inside the run loop a refused connect is
    retried forever. The engine would then reach ``RUNNING`` without a stream it
    needs, and nothing would say so. Nothing was written when this is raised.
    """
