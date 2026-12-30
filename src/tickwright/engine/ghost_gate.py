"""``GhostGate`` decides when an absent resting order is a ghost (ADR-0011 inv 3).

* ``PROTECTED``: the order's last saga event is newer than the protection window.
  The venue's open-order list may not show the order yet, so the grace clock does
  not run.
* ``WAITING``: absent, but not yet for the whole grace window.
* ``GHOST``: continuously absent for the whole grace window. Resolve it.

The gate only decides. The caller passes the times in and acts on the verdict.
"""

from enum import Enum

from .absence import GraceWindow


class GhostVerdict(Enum):
    """The gate's ruling on one absent, non-terminal resting order."""

    PROTECTED = "protected"
    WAITING = "waiting"
    GHOST = "ghost"


class GhostGate:
    """The protection window, then the grace window, per cloid."""

    def __init__(self, *, grace_span_ns: int, protection_span_ns: int) -> None:
        self._grace = GraceWindow(span_ns=grace_span_ns)
        self._protection_span_ns = protection_span_ns

    def record_present(self, cloid: str) -> None:
        """Reset the grace clock: the venue has a record of ``cloid``, or it finished."""
        self._grace.record_present(cloid)

    def evaluate(self, cloid: str, *, now_ns: int, last_event_ns: int | None) -> GhostVerdict:
        """Rule on ``cloid`` after an absent reading at ``now_ns``.

        ``last_event_ns`` is the time of the order's last saga event this session.
        ``None`` means a saga recovered from the store. It gets no protection, so
        the grace window is its only guard.

        Protection resets a grace clock that already runs. So a new event, such as
        a cancel request, starts the wait again.
        """
        if last_event_ns is not None and now_ns - last_event_ns < self._protection_span_ns:
            self._grace.record_present(cloid)
            return GhostVerdict.PROTECTED
        if self._grace.record_absent(cloid, now_ns=now_ns):
            return GhostVerdict.GHOST
        return GhostVerdict.WAITING
