"""Trackers for how long something has been absent, one run per key.

One absent reading can come from a venue that is behind, so absence must be
continuous here. One present reading clears the run.

The startup pass does not use a tracker for an order the venue never acked. One
read with no record and no fills resolves it ``FAILED`` (ADR-0011).

"Absent" is the caller's to define. It can be a venue record missing from a read,
or a body that could not be parsed (ADR-0049).

* ``ConsecutiveMisses`` counts readings. It budgets in-flight retries, where a
  poll is the unit (ADR-0011 inv 7).
* ``GraceWindow`` measures clock time. It covers ghosts (ADR-0011 inv 3) and
  unreadable bodies. Their callers poll at different paces, so a count would mean
  a different wait for each.

Both live in memory only, so a restart starts every run again.
"""

from collections.abc import Collection


class ConsecutiveMisses:
    """Counts consecutive absent readings per key, up to ``limit``."""

    def __init__(self, *, limit: int) -> None:
        self._limit = limit
        self._misses: dict[str, int] = {}

    def record_present(self, key: str) -> None:
        """End the run for ``key``."""
        self._misses.pop(key, None)

    def record_absent(self, key: str) -> bool:
        """Count one absent reading. ``True`` on the ``limit``-th in a row, which also
        clears the run. An early miss proves nothing, because the send may still be
        on its way (ADR-0008 rule 2)."""
        misses = self._misses.get(key, 0) + 1
        if misses < self._limit:
            self._misses[key] = misses
            return False
        self._misses.pop(key, None)
        return True


class GraceWindow:
    """Measures how long each key has been continuously absent, up to ``span_ns``.

    The first absent reading only starts the clock. So with a span above zero, one
    reading can never fire.
    """

    def __init__(self, *, span_ns: int) -> None:
        self._span_ns = span_ns
        self._first_absent_ns: dict[str, int] = {}

    def record_present(self, key: str) -> None:
        """End the run for ``key``."""
        self._first_absent_ns.pop(key, None)

    def retain(self, keys: Collection[str]) -> None:
        """End the run of every key not in ``keys``, as if each read present."""
        for key in self._first_absent_ns.keys() - set(keys):
            del self._first_absent_ns[key]

    def record_absent(self, key: str, *, now_ns: int) -> bool:
        """Record absence at ``now_ns``. ``True`` once the span has passed since the
        run's first absent reading, which also clears the run."""
        first_absent_ns = self._first_absent_ns.setdefault(key, now_ns)
        if now_ns - first_absent_ns >= self._span_ns:
            self._first_absent_ns.pop(key)
            return True
        return False
