"""``StartupBarrier``: nothing places until every startup step has cleared (ADR-0024).

- A step returns ``True`` when it cleared. It returns ``False`` when it froze: it
  could not prove its fact, and it guessed nothing (ADR-0011).
- A step that raises is not a freeze. The error goes to the runner unchanged.
- A freeze restarts the whole sequence from the top, so every step must be safe
  to repeat.

``runner.py`` picks the steps and says why their order matters.
"""

from collections.abc import Awaitable, Callable

from tickwright.domain import Backoff, Clock, Deadline, StartupReconciliationTimeout

BarrierStep = Callable[[], Awaitable[bool]]
"""One startup step: ``True`` cleared, ``False`` froze."""

# The Hyperliquid boot guards match these values (``preflight.py``).
_INITIAL_BACKOFF_SECONDS = 1.0
_MAX_BACKOFF_SECONDS = 30.0


class StartupBarrier:
    """The ordered startup steps, and the retry policy they share."""

    def __init__(self, *, clock: Clock, steps: tuple[BarrierStep, ...]) -> None:
        self._clock = clock
        self._steps = steps

    async def run(self, *, timeout_seconds: float) -> None:
        """Drive every step to a clear, or fault (ADR-0024).

        A freeze is retried with a growing wait. If a step still freezes once
        ``timeout_seconds`` has passed, this raises ``StartupReconciliationTimeout``
        and the engine exits with an error. It never clears with a step unproved,
        so a silent venue is never read as an empty book.

        The wait has a maximum. Without one, a long timeout could fault up to about
        twice as late as configured.
        """
        deadline = Deadline.opening(clock=self._clock, budget_seconds=timeout_seconds)
        backoff = Backoff(initial=_INITIAL_BACKOFF_SECONDS, maximum=_MAX_BACKOFF_SECONDS)
        while not await self._attempt():
            if deadline.spent(self._clock):
                raise StartupReconciliationTimeout(
                    f"venue unreachable for {timeout_seconds}s during startup "
                    "reconciliation; refusing to start on unverified state"
                )
            await backoff.sleep_on(self._clock)

    async def _attempt(self) -> bool:
        """One pass over the steps, in order, stopping at the first freeze.

        It must stop there, because a later step may depend on what the frozen one
        could not prove.
        """
        for step in self._steps:
            if not await step():
                return False
        return True
