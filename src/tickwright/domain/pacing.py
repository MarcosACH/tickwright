"""How a bounded retry is paced, and when its budget is spent.

They live in ``domain`` because the engine and the adapters both use them
(ADR-0032). They sleep on the injected ``Clock``, so a retry window costs no real
time under ``ManualClock`` (ADR-0005).

The retry loop itself is not here. Each caller knows which failures are worth a
retry, and for an adapter that is venue knowledge (ADR-0031).
"""

from dataclasses import dataclass

from .protocols import Clock

_NS_PER_SECOND = 1_000_000_000


class Backoff:
    """A doubling delay, capped at ``maximum``, reset to ``initial`` on demand.

    The cap matters. Without it, one long sleep could carry a loop far past its
    deadline, and a refusal could take almost twice the configured budget.

    ``reset`` is for a loop that reconnects, such as ``WsSession`` (ADR-0021). A
    loop with one bounded window never calls it.
    """

    def __init__(self, *, initial: float, maximum: float) -> None:
        self._initial = initial
        self._maximum = maximum
        self._current = initial

    def reset(self) -> None:
        """Return to the initial delay, after a good connection."""
        self._current = self._initial

    async def sleep_on(self, clock: Clock) -> None:
        """Sleep the current delay, then double it up to the cap for next time."""
        await clock.sleep(self._current)
        self._current = min(self._current * 2, self._maximum)


@dataclass(frozen=True)
class Deadline:
    """One instant a bounded retry must clear by, opened from a budget.

    Open it once and pass the same value to every guard that shares the budget.
    Passing the seconds instead would give each guard a full budget of its own.

    ``budget_seconds`` is only for the error message, so an operator sees how long
    the engine waited.
    """

    at_ns: int
    budget_seconds: float

    @classmethod
    def opening(cls, *, clock: Clock, budget_seconds: float) -> "Deadline":
        """The deadline as measured from now, on the injected clock."""
        return cls(
            at_ns=clock.timestamp_ns() + int(budget_seconds * _NS_PER_SECOND),
            budget_seconds=budget_seconds,
        )

    def spent(self, clock: Clock) -> bool:
        """Whether the budget is gone.

        Check it *after* a failure and never before an attempt. A call that starts
        late must still get one try.
        """
        return clock.timestamp_ns() >= self.at_ns
