"""Live funding ingest: the venue's own payments, not transformed (ADR-0037).

Paper **computes** funding off the `Clock`, and live **ingests** it here. Both put
the same keyed `FundingAccrual` on the bus.

`amount` is `usdc` verbatim, sign included. Never normalise, `abs()`, or flip it.
A later reconcile must be a direct field compare (ADR-0037 §Sign).
"""

import json
from collections.abc import Iterable, Mapping
from decimal import Decimal
from typing import Any, NoReturn

from tickwright.domain import (
    Clock,
    Deadline,
    EventBus,
    FundingAccrual,
    VenueFactUnsupported,
    VenueSubscriptionUnreachable,
)

from .config import HyperliquidConfig
from .preflight import until_deadline
from .reading import UNREADABLE, figure, refuse_non_usdc, rendered
from .session import WsSession
from .transport import Connect, WsConnection

_NS_PER_MS = 1_000_000


def accruals(
    fundings: Iterable[Mapping[str, Any]],
    *,
    account_id: str,
    ts_init_ns: int,
) -> tuple[FundingAccrual, ...]:
    """The venue's reported payments as keyed accruals, in venue-time order.

    `boundary_ts_ns` and `ts_event` are both the venue's own `time`, the instant
    the payment settled (ADR-0005).

    **The sort by venue time prevents lost money.** The venue documents no order
    within a batch, and the ledger's watermark only moves forward. Fed `t3, t1, t2`
    it would apply `t3` and then drop `t1` and `t2` as already applied. A later
    snapshot could not bring them back (ADR-0043 §5.2). The sort is stable, so
    payments that share a boundary keep the venue's order.

    **One unreadable record refuses the whole batch**, with the body quoted. It
    raises `VenueFactUnsupported`, which faults the run.
    """
    batch = list(fundings)
    try:
        ordered = sorted(batch, key=lambda record: int(record["time"]))
        return tuple(
            FundingAccrual(
                ts_event=int(record["time"]) * _NS_PER_MS,
                ts_init=ts_init_ns,
                account_id=account_id,
                symbol=record["coin"],
                boundary_ts_ns=int(record["time"]) * _NS_PER_MS,
                amount=_payment_settled_in_usdc(record),
            )
            for record in ordered
        )
    except UNREADABLE as exc:
        # `VenueFactUnsupported` is outside `UNREADABLE` (ADR-0048), so a record
        # settled in another token passes through with its own sharper refusal.
        _refuse_delivery(batch, f"carries a payment this process cannot read ({exc!r})", cause=exc)


def _payment_settled_in_usdc(record: Mapping[str, Any]) -> Decimal:
    """One payment's amount, refusing a payment denominated in anything else.

    A funding record has no `feeToken`. The amount field itself is *named* `usdc`,
    so a payment in another token arrives with no `usdc` key.

    Never default it to `0`. A zero looks like a boundary that owed nothing, so
    the account would under-count real money with no trace. The refusal names the
    keys the record *did* carry.
    """
    if "usdc" not in record:
        refuse_non_usdc(
            reported=(
                f"funding payment on {record.get('coin')!r} reports no 'usdc' amount "
                f"(keys: {sorted(record)})"
            ),
            row="funding",
        )
    return figure(record["usdc"])


class FundingIngest:
    """The `userFundings` subscription, for as long as the exchange lives.

    `stop()` ends the run by closing the socket the reader is blocked on.

    A reconnect resubscribes, and the venue sends the snapshot again. So payments
    missed while the socket was down arrive again, and the ledger's watermark drops
    the ones already applied (ADR-0043 §5.2).
    """

    def __init__(
        self,
        *,
        config: HyperliquidConfig,
        bus: EventBus,
        clock: Clock,
        account_id: str,
        address: str,
        connect: Connect,
    ) -> None:
        self._bus = bus
        self._clock = clock
        self._account_id = account_id
        self._address = address
        self._session = WsSession(
            name="userFundings",
            config=config,
            clock=clock,
            connect=connect,
            subscribe=self._subscribe,
            consume=self._read_frames,
        )

    async def start(self, *, deadline: Deadline) -> None:
        """Open and subscribe the funding socket now, and return.

        A refused connect is retried on the boot's shared `deadline` (ADR-0044 §6).
        When that runs out it faults the boot as `VenueSubscriptionUnreachable`.
        Inside `run()` the same refusal would be retried forever behind a `RUNNING`
        engine (#300). The open socket is handed to `run()`.
        """
        await until_deadline(
            self._session.start,
            on_exhausted=self._unreachable,
            clock=self._clock,
            deadline=deadline,
        )

    def _unreachable(self, exc: BaseException, deadline: Deadline) -> VenueSubscriptionUnreachable:
        """The refusal when the budget went without a socket: names the
        subscription and the address, since that is what an operator checks."""
        return VenueSubscriptionUnreachable(
            f"could not open the userFundings subscription for {self._address} "
            f"within the {deadline.budget_seconds}s startup budget ({exc}); "
            "refusing to start rather than run with no funding stream (#300). "
            "Check the venue websocket is reachable, then restart."
        )

    async def run(self) -> None:
        await self._session.run()

    async def stop(self) -> None:
        await self._session.stop()

    async def _subscribe(self, connection: WsConnection) -> None:
        """Subscribe to `userFundings` for the *trading* account.

        That is the signing key's own address only when the key is not an agent
        wallet acting for a master account.
        """
        message = {
            "method": "subscribe",
            "subscription": {"type": "userFundings", "user": self._address},
        }
        await connection.send(json.dumps(message))

    async def _read_frames(self, connection: WsConnection) -> None:
        """Publish every payment the venue delivers, batch by batch.

        **No `ConflatingIngress` here, on purpose.** Every payment is a separate
        movement of cash, and dropping one loses money. A slow subscriber must hold
        the socket back instead. The stream is hourly, so it can.
        """
        async for frame in connection:
            for accrual in self._parse(frame):
                await self._bus.publish(accrual)

    def _parse(self, frame: str) -> tuple[FundingAccrual, ...]:
        """One frame's payments, or a refusal if the frame cannot be read.

        A frame on another channel is *ignored*. The venue's `subscriptionResponse`
        and `pong` ride this socket all the time.

        Everything else that is not a batch of payments **refuses**. The feed drops
        such a frame, because another tick follows. Here it is an *unknown number of
        payments*, and returning `()` would book that as zero.

        The refusal is permanent, not a freeze. A websocket message arrives whole or
        not at all (RFC 6455 §5.4). So an unreadable one is a contract change, and a
        re-read cannot fix it (ADR-0048 §1).

        `isSnapshot` is ignored, because the ledger decides which payments are new.
        Its watermark drops the ones already folded. Its genesis instant drops the
        ones settled before the ledger opened, which on a first boot is the whole
        snapshot (#349, ADR-0043 §5.2).
        """
        try:
            message = json.loads(frame)
        except json.JSONDecodeError as exc:
            _refuse_delivery(frame, "is not JSON", cause=exc)
        if not isinstance(message, dict):
            _refuse_delivery(message, "is JSON but not an object, so it names no channel")
        if message.get("channel") != "userFundings":
            return ()
        data = message.get("data")
        if not isinstance(data, dict) or not isinstance(data.get("fundings"), list):
            _refuse_delivery(message, "carries no 'fundings' list")
        return accruals(
            data["fundings"],
            account_id=self._account_id,
            ts_init_ns=self._clock.timestamp_ns(),
        )


def _refuse_delivery(delivered: object, why: str, *, cause: Exception | None = None) -> NoReturn:
    """Refuse a delivery off the funding socket, quoting what actually arrived.

    Used for a frame that is not a batch of payments, and for a record in a batch
    that is not a payment. An operator acts on both the same way. The message names
    the channel, because the run holds more than one socket open.

    `cause` is the exception the parse stopped on, if there was one. It names the
    field the venue stopped sending.

    It raises `VenueFactUnsupported`, because the condition is known permanent at
    the first read (ADR-0048 §1).
    """
    raise VenueFactUnsupported(
        f"funding delivery on 'userFundings' {why}: {rendered(delivered)}. Every "
        "message on this channel is cash, and a body this process cannot read is "
        "an unknown number of payments rather than none — banking it as zero "
        "would under-count real money with nothing recording that it had. A "
        "websocket message arrives whole or not at all (RFC 6455 §5.4), so "
        "retrying cannot change what this frame says."
    ) from cause
