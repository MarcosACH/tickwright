"""``KafkaBus``: the ``EventBus`` over one keyed topic (ADR-0023, ADR-0028).

It has the same contract as ``InMemoryBus``: at-least-once delivery, ordered per
``event.partition_key`` only. Delivery follows one order for each record:

1. Run every matching handler. An event a handler publishes is held, not sent.
2. Send the held events.
3. Commit the offset.

So a handler's own durable writes land before anything it published is in the
topic. A crash before step 3 redelivers the record instead of losing it.
"""

import asyncio
from collections.abc import Callable
from typing import Protocol

from aiokafka import AIOKafkaConsumer, AIOKafkaProducer

from tickwright.domain import Event
from tickwright.domain.protocols import Handler

from .drain_ledger import DrainLedger
from .serde import decode_event, encode_event
from .subscriptions import Subscriptions


class _RecordCoordinates(Protocol):
    """Where a record landed: aiokafka's ``RecordMetadata`` / consumed-message slice."""

    @property
    def partition(self) -> int: ...
    @property
    def offset(self) -> int: ...


class _ProducerLike(Protocol):
    """The slice of the aiokafka producer surface the bus stands on."""

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def send_and_wait(self, topic: str, value: bytes, key: bytes) -> _RecordCoordinates: ...


class _ConsumedRecord(_RecordCoordinates, Protocol):
    """The slice of one consumed message the bus reads."""

    @property
    def value(self) -> bytes: ...


class _ConsumerLike(Protocol):
    """The slice of the aiokafka consumer surface the bus stands on."""

    async def start(self) -> None: ...
    async def stop(self) -> None: ...
    async def getone(self) -> _ConsumedRecord: ...
    async def commit(self) -> None: ...


class KafkaBus:
    """An ``EventBus`` whose transport is one keyed, durable Kafka topic."""

    def __init__(
        self,
        *,
        bootstrap_servers: str,
        topic: str,
        group_id: str,
        max_poll_interval_seconds: float = 300.0,
        producer_factory: Callable[..., _ProducerLike] | None = None,
        consumer_factory: Callable[..., _ConsumerLike] | None = None,
    ) -> None:
        self._bootstrap_servers = bootstrap_servers
        self._topic = topic
        self._group_id = group_id
        # How long a handler may hold the poll loop before Kafka drops this
        # consumer from its group. The default is aiokafka's own.
        self._max_poll_interval_seconds = max_poll_interval_seconds
        # Looked up here, not bound as defaults, so a test can patch the client
        # of a bus the composition root built.
        self._producer_factory = producer_factory or AIOKafkaProducer
        self._consumer_factory = consumer_factory or AIOKafkaConsumer
        self._producer: _ProducerLike | None = None
        self._consumer: _ConsumerLike | None = None
        self._poll_task: asyncio.Task[None] | None = None
        self._subscriptions = Subscriptions()
        # What ``drain`` waits on. This process is the only producer (ADR-0001), so
        # once its records are done, the topic is idle.
        self._ledger = DrainLedger()
        self._dispatch_fault: BaseException | None = None
        # What the handlers of the current record published, not yet sent.
        self._held: list[Event] = []

    def subscribe[E: Event](self, event_type: type[E], handler: Handler[E]) -> None:
        self._subscriptions.subscribe(event_type, handler)

    async def start(self) -> None:
        """Connect the producer and consumer, then start the poll loop."""
        self._producer = self._producer_factory(bootstrap_servers=self._bootstrap_servers)
        await self._producer.start()
        self._consumer = self._consumer_factory(
            self._topic,
            bootstrap_servers=self._bootstrap_servers,
            group_id=self._group_id,
            enable_auto_commit=False,
            auto_offset_reset="earliest",
            max_poll_interval_ms=round(self._max_poll_interval_seconds * 1000),
        )
        await self._consumer.start()
        self._poll_task = asyncio.create_task(self._poll(self._consumer))

    async def publish(self, event: Event) -> None:
        if self._producer is None:
            raise RuntimeError("KafkaBus.publish before start()")
        # A publish from inside a handler runs in the poll task. Sent at once, a
        # crash could leave a Signal in the topic from a strategy whose snapshot
        # does not remember it. That strategy would fire twice (ADR-0016).
        if asyncio.current_task() is self._poll_task:
            self._held.append(event)
            return
        await self._send(event)
        # As in memory, a top-level publish returns only after its whole cascade
        # was delivered (ADR-0023). A handler's exception is raised here.
        await self.drain()

    async def _send(self, event: Event) -> None:
        assert self._producer is not None
        placed = await self._producer.send_and_wait(
            self._topic, value=encode_event(event), key=event.partition_key.encode()
        )
        self._ledger.record_produced(placed.partition, placed.offset)

    async def drain(self) -> None:
        """Wait until every record this process produced was handled or dropped.

        That includes what handlers publish during the wait. A fault is re-raised
        only once the topic is idle, so the next publish starts clean.
        """
        while True:
            if not self._ledger.in_flight():
                self._reraise_dispatch_fault()
                return
            await self._ledger.wait_for_progress()

    def _reraise_dispatch_fault(self) -> None:
        """Raise the stored fault once, then forget it, so the bus keeps working.

        Handlers run in the poll loop, so their exception cannot reach the publish
        that caused it by itself (ADR-0024)."""
        if self._dispatch_fault is not None:
            fault, self._dispatch_fault = self._dispatch_fault, None
            raise fault

    async def _flush_held(self) -> None:
        for event in self._held:
            await self._send(event)
        self._held.clear()

    async def close(self) -> None:
        """Stop consuming, then flush and disconnect."""
        if self._poll_task is not None:
            self._poll_task.cancel()
            try:
                await self._poll_task
            except asyncio.CancelledError:
                pass
            self._poll_task = None
            # The cancel may have landed mid-dispatch, before the commit. A later
            # start() redelivers that record and its handler publishes again, so a
            # copy kept here would land twice.
            self._held.clear()
        if self._consumer is not None:
            await self._consumer.stop()
            self._consumer = None
        if self._producer is not None:
            await self._producer.stop()
            self._producer = None

    async def _poll(self, consumer: _ConsumerLike) -> None:
        """Deliver one record at a time, and commit only after its handlers ran.

        A handler that raises, a payload that does not decode or a failed send is
        a fault. The bus stores it for ``drain`` to raise. Until then it drops
        every record, as ``InMemoryBus`` clears its FIFO.

        A faulted or dropped record is not committed, only counted as done so
        ``drain`` can end. A restart redelivers it only if no later record was
        committed first. ``commit()`` covers everything consumed so far.
        """
        while True:
            record = await consumer.getone()
            if self._dispatch_fault is not None:
                self._ledger.record_committed(record.partition, record.offset)
                continue
            try:
                event = decode_event(record.value)
                await self._subscriptions.dispatch(event)
                await self._flush_held()
            except asyncio.CancelledError:
                raise
            except BaseException as exc:
                # Never let it kill the poll loop. What the handlers published is
                # dropped with the record (ADR-0023).
                self._dispatch_fault = exc
                self._held.clear()
                self._ledger.record_committed(record.partition, record.offset)
                continue
            await consumer.commit()
            self._ledger.record_committed(record.partition, record.offset)
