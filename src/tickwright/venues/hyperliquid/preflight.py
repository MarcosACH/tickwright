"""The boot guards: what must be true of the venue account before this process
places anything.

The account-mode gate runs first (ADR-0046 §3). Under a pooled mode every
account-grain number means something else, and nothing in the response says so.
The leverage push runs second (ADR-0044 §7), because its check assumes the margin
model that a pooled account breaks.

Both run before the barrier and before any order, and both fail **closed**. The
push's ``updateLeverage`` is the one signed write in the accounting surface. This
module keeps it apart from the order path, so a reader can audit it in full.
"""

from collections.abc import Awaitable, Callable, Mapping
from functools import partial
from typing import Any

from tickwright.domain import (
    AccountModeVerdict,
    Backoff,
    Clock,
    Deadline,
    InvariantViolation,
    LeverageBook,
    LeverageSpec,
    VenueAccountModeUnreadable,
    VenueAccountModeUnsupported,
    VenueLeverageMismatch,
    VenueLeveragePushFailed,
    VenueReadFailure,
)
from tickwright.observability import NamedEvent, named_event

from .account import held_leverage
from .reading import UNREADABLE, read

InfoRead = Callable[[dict[str, Any]], Awaitable[object]]
"""One unsigned ``POST /info`` query, as the adapter makes it."""

SignedSend = Callable[[dict[str, Any]], Awaitable[object]]
"""One signed ``POST /exchange`` action, as the adapter sends an order.

The order verbs use the same path. So the nonce floor, the mainnet/testnet domain
and the trading account are decided once, and this write cannot disagree with the
orders."""

_MODE_REQUEST = "userAbstraction"
"""The venue's name for the mode read, and the ``request`` a failed one is logged
under. One string, so the wire and the log cannot disagree."""

SUPPORTED_ACCOUNT_MODES = frozenset({"default", "disabled"})
"""The two ``userAbstraction`` literals that mean Manual/Standard (ADR-0046 §3).

An **allowlist**, so a literal the venue adds later refuses. Both entries are
needed. ``"default"`` is an account that never touched the setting. ``"disabled"``
is what the fix in ``_remediation`` produces.
"""


_RETRY_INITIAL_BACKOFF_SECONDS = 1.0
_RETRY_MAX_BACKOFF_SECONDS = 30.0
"""The same pacing values as ``StartupBarrier.run``. They are repeated here
because ``venues`` may not import ``engine`` (ADR-0032)."""


async def verify_account_mode(
    *, info: InfoRead, address: str, clock: Clock, deadline: Deadline
) -> None:
    """Refuse to start unless ``address`` is in a supported account mode.

    Returns on the two supported literals and raises on everything else. It never
    assumes standard on an error (ADR-0011 inv 1).

    An **unreadable** mode is retried with capped backoff until ``deadline`` is
    spent, then raises ``VenueAccountModeUnreadable``. The leverage push spends
    the same deadline after this.

    An **unrecognised literal** gets no retry and raises
    ``VenueAccountModeUnsupported`` at once. The venue answered, and asking again
    would only delay the fix the operator needs.
    """
    mode = await until_deadline(
        partial(_read_account_mode, info, address=address),
        on_exhausted=partial(_unreadable_mode, address=address),
        clock=clock,
        deadline=deadline,
    )
    if mode in SUPPORTED_ACCOUNT_MODES:
        return
    raise VenueAccountModeUnsupported(_remediation(mode, address=address))


async def reverify_account_mode(*, info: InfoRead, address: str) -> AccountModeVerdict:
    """The same question in flight, answered as a **verdict** (ADR-0046 §4).

    It lives beside the gate, so one module owns what the literals mean.

    It differs from the boot gate because in flight the local ledger is still
    correct:

    - It **returns** where the gate raises. A bad mode here costs a heal, not the
      process.
    - It has **no deadline and no retry**. The next cadence pass asks again.
    - An unreadable answer is its own verdict, ``UNREADABLE``. The caller still
      refuses the heal, because an unverified mode may have changed.

    The read goes through ``reading.read``, so a failure is logged with its cause
    and the body. Any other exception escapes and faults the run. A wider catch
    would make a bug look like a venue outage forever.
    """
    mode = await read(
        request=_MODE_REQUEST,
        query=_mode_query(address),
        send=info,
        normalize=_as_mode,
    )
    if isinstance(mode, VenueReadFailure):
        return AccountModeVerdict.UNREADABLE
    if mode in SUPPORTED_ACCOUNT_MODES:
        return AccountModeVerdict.VERIFIED
    return AccountModeVerdict.CHANGED


def _unreadable_mode(exc: BaseException, deadline: Deadline, *, address: str) -> InvariantViolation:
    """The gate's refusal when the budget went without an answer.

    Not the push's ``VenueLeveragePushFailed``. Nothing was written here, and the
    account mode is unchanged. We only failed to read it.
    """
    return VenueAccountModeUnreadable(
        f"could not read the abstraction mode of account {address} within "
        f"{deadline.budget_seconds}s ({exc}); refusing to start rather than "
        f"assume it is {_accepted()}"
    )


async def _read_account_mode(info: InfoRead, *, address: str) -> str:
    """The boot gate's ``userAbstraction`` read, as a mode literal.

    It raises on failure, because ``until_deadline`` retries on the exception.

    ``address`` is the **trading** account, not the signing key's own address.
    With an agent wallet the two differ.
    """
    return _as_mode(await info(_mode_query(address)))


def _mode_query(address: str) -> dict[str, Any]:
    """The one query both paths send, written once so they cannot drift apart."""
    return {"type": _MODE_REQUEST, "user": address}


def _as_mode(response: object) -> str:
    """The response body as a mode literal. The venue sends a bare JSON string.

    Anything else is a contract change and raises ``TypeError``, which is in
    ``reading.UNREADABLE``. It must not reach the allowlist. That refusal prints a
    fix for the mode, and the mode was never the problem (ADR-0046 §3).
    """
    if not isinstance(response, str):
        raise TypeError(f"non-string userAbstraction response {response!r}")
    return response


def _accepted() -> str:
    return " or ".join(repr(mode) for mode in sorted(SUPPORTED_ACCOUNT_MODES))


def _remediation(mode: object, *, address: str) -> str:
    """The refusal, written as instructions.

    Most sampled accounts are on a mode this refuses, so operators will often meet
    this message. The fix needs two **user-signed** actions. An agent wallet
    cannot perform them, so the engine cannot do it for the operator (ADR-0046).
    """
    return (
        f"account {address} is in abstraction mode {mode!r}; Tickwright supports "
        f"Manual/Standard only ({_accepted()}). Under a pooled mode the perps "
        "clearinghouse reports only the collateral posted into perps, so account "
        "equity and free margin read an order of magnitude low with nothing in the "
        "response indicating it. To fix, with the master wallet (both steps are "
        'user-signed; an agent wallet cannot): (1) userSetAbstraction("disabled"), '
        "then (2) usdClassTransfer the account's USDC from spot to perps."
    )


async def push_leverage(
    *,
    info: InfoRead,
    send: SignedSend,
    address: str,
    book: LeverageBook,
    asset_indices: Mapping[str, int],
    clock: Clock,
    deadline: Deadline,
) -> None:
    """Align the venue to config, once, at boot (ADR-0044 §7).

    It never runs again. An operator who lowers a leverage in the venue UI must
    not be silently reverted by a later push.

    It covers every symbol in ``book``, defaulted ones included (§3). A skipped
    symbol would keep the venue's old leverage while the model computes
    full-notional margin. That *understates* the risk.

    One ``clearinghouseState`` read serves the whole boot (§4). On a live first
    start the barrier makes the same query again moments later (ADR-0043 §6).
    That second request is accepted. The barrier re-drives its steps on a retry,
    so a response handed forward would be served again as if it were fresh.

    Every venue call is retried on the shared ``deadline`` (§6). When it runs out,
    or the venue refuses a write, this raises ``VenueLeveragePushFailed``. A held
    position that disagrees with config raises ``VenueLeverageMismatch``.
    """
    if not book.entries:
        # A run with nothing traded is legitimate, so there is nothing to align
        # and no reason to ask the venue.
        return
    held = await until_deadline(
        # Read *and* parsed inside the retry. A body outside the venue's contract
        # is transient by assumption at boot, the same as an unreachable venue.
        partial(_read_held_leverage, info, address=address),
        on_exhausted=partial(
            _push_failed, describing=f"read the positions held by account {address}"
        ),
        clock=clock,
        deadline=deadline,
    )
    # Every disagreement is found before the first write goes out. A boot that
    # raised partway through the book would leave the account half re-margined.
    _refuse_disagreements(book, held)
    for symbol in sorted(book.entries):
        spec = book.for_symbol(symbol)
        if symbol in held:
            # Held, and aligned because the refusal above passed. This is the only
            # place "already aligned" is knowable. A no-op ``updateLeverage``
            # answers with the same ``ok`` a real change does (§6, #142).
            named_event(
                NamedEvent.EXCHANGE_LEVERAGE_UNCHANGED,
                symbol=symbol,
                mode=spec.mode,
                leverage=spec.leverage,
            )
            continue
        action = {
            "type": "updateLeverage",
            "asset": asset_indices[symbol],
            "isCross": spec.mode == "cross",
            "leverage": spec.leverage,
        }
        await until_deadline(
            # The envelope is read *inside* the retry. An unreadable body is
            # retried. The venue's own refusal raises ``VenueLeveragePushFailed``,
            # which ``until_deadline`` does not catch, so it leaves at once.
            partial(_write_leverage, send, action, symbol=symbol, spec=spec),
            on_exhausted=partial(_push_failed, describing=f"align {symbol} to {_pair(spec)}"),
            clock=clock,
            deadline=deadline,
        )


async def until_deadline[T](
    call: Callable[[], Awaitable[T]],
    *,
    on_exhausted: Callable[[BaseException, Deadline], InvariantViolation],
    clock: Clock,
    deadline: Deadline,
) -> T:
    """Run one venue call, retrying transient failure until ``deadline``.

    Every boot-time venue call in ``Exchange.start()`` shares this rule and one
    budget (ADR-0044 §6). The funding socket's boot connect uses it too (#300).

    It retries an unreachable venue (``OSError``) and a body outside the contract
    (``UNREADABLE``). A refusal the venue stated is an ``InvariantViolation``.
    That is not caught, because asking again cannot change it.

    ``on_exhausted`` builds the error, because each caller sends the operator
    somewhere different. The deadline is checked **after** the failure, so a call
    that starts late still gets one attempt.
    """
    backoff = Backoff(initial=_RETRY_INITIAL_BACKOFF_SECONDS, maximum=_RETRY_MAX_BACKOFF_SECONDS)
    while True:
        try:
            return await call()
        except (OSError, *UNREADABLE) as exc:
            if deadline.spent(clock):
                raise on_exhausted(exc, deadline) from exc
            await backoff.sleep_on(clock)


def _push_failed(exc: BaseException, deadline: Deadline, *, describing: str) -> InvariantViolation:
    """The push's refusal when the budget went without a landed call.

    ``describing`` says what was being attempted, so an operator learns which
    symbol was left unaligned.
    """
    return VenueLeveragePushFailed(
        f"could not {describing} within the {deadline.budget_seconds}s startup "
        f"budget ({exc}); refusing to start rather than trade against a venue "
        "this process failed to align (ADR-0044 §6). The account is in neither "
        "the configured state nor a known one — check the venue is reachable, "
        "then restart."
    )


def _refuse_disagreements(book: LeverageBook, held: Mapping[str, LeverageSpec]) -> None:
    """Refuse the boot if the venue holds a position config disagrees with (§5).

    Only *held* symbols count. A flat symbol has no risk to re-margin, so config
    wins there. On a held one the write would move real collateral. The engine
    cannot tell a stale config from a deliberate de-risk in the venue UI.

    Every disagreement is collected before raising, so one restart reports them
    all. Both pairs are printed, because the fix may be on either side.
    """
    disagreeing = [
        f"{symbol} configured {_pair(book.for_symbol(symbol))}, venue holds {_pair(held[symbol])}"
        for symbol in sorted(book.entries)
        if symbol in held and held[symbol] != book.for_symbol(symbol)
    ]
    if not disagreeing:
        return
    raise VenueLeverageMismatch(
        "the venue holds positions whose margin settings disagree with config, refusing to "
        f"start (ADR-0044 §5): {'; '.join(disagreeing)}. Config wins at startup for a symbol "
        "the account is flat in, never for one already holding a position — writing to a held "
        "position would re-margin live risk. Either align the venue in its UI or change config "
        "to match what the venue holds, then restart."
    )


def _pair(spec: LeverageSpec) -> str:
    """One margin setting as the venue's UI shows it — ``cross 20x``."""
    return f"{spec.mode} {spec.leverage}x"


async def _write_leverage(
    send: SignedSend, action: dict[str, Any], *, symbol: str, spec: LeverageSpec
) -> None:
    """One signed ``updateLeverage``, refused if the venue refuses it (§6).

    The venue returns a rejection as a **value**, not an exception:
    ``{"status": "err", "response": "<plain string>"}`` in a 200-OK body. Only
    ``status == "ok"`` is success. A body that is not a legible envelope raises
    into the caller's retry.

    The venue's sentence is passed on **unclassified**. It is already the most
    useful thing to tell the operator.

    The sentence is read with ``get``, never subscripted. A ``KeyError`` is in
    ``UNREADABLE``, so an ``err`` with no ``response`` field would be retried. That
    would re-send a **signed write** for the whole boot budget, after the venue
    already said no.
    """
    response = await send(action)
    if not isinstance(response, Mapping):
        raise TypeError(f"non-mapping updateLeverage response {response!r}")
    if response["status"] == "ok":
        return
    raise VenueLeveragePushFailed(
        f"the venue refused to align {symbol} to {_pair(spec)}: "
        f"{response.get('response')!r} (ADR-0044 §6). Refusing to start rather than trade "
        "against an account this process failed to align — a leverage above the "
        "instrument's cap is config to lower, and the rest are the venue declining to "
        "re-margin a position it already holds."
    )


async def _read_held_leverage(info: InfoRead, *, address: str) -> dict[str, LeverageSpec]:
    """The one unsigned ``clearinghouseState`` read, as held margin settings.

    ``account`` does the parsing, because it owns every Hyperliquid field name for
    these quantities (ADR-0031)."""
    return held_leverage(await info({"type": "clearinghouseState", "user": address}))
