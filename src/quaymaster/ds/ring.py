"""Fixed-capacity time series: O(1) append, O(log n) range lookup, no allocation after start-up."""

from __future__ import annotations

from array import array


class RingSeries:
    """The last ``capacity`` (timestamp, value) pairs, oldest overwritten first.

    Two flat ``array('d')`` buffers cost 16 bytes a sample; a list of tuples costs about 100.
    Timestamps only move forward, so a window is found by binary search over the logical order.
    """

    __slots__ = ("_cap", "_n", "_ts", "_vals")

    def __init__(self, capacity: int) -> None:
        if capacity < 1:
            raise ValueError("capacity must be at least 1")
        self._cap = capacity
        self._ts = array("d", bytes(8 * capacity))
        self._vals = array("d", bytes(8 * capacity))
        self._n = 0  # samples ever written; the next slot is _n % _cap

    def __len__(self) -> int:
        return min(self._n, self._cap)

    def append(self, ts: float, value: float) -> bool:
        """Store a sample. Returns False for one older than the newest: it is dropped, not sorted in."""
        if self._n and ts < self._ts[(self._n - 1) % self._cap]:
            return False
        slot = self._n % self._cap
        self._ts[slot] = ts
        self._vals[slot] = value
        self._n += 1
        return True

    def last(self) -> tuple[float, float] | None:
        if not self._n:
            return None
        slot = (self._n - 1) % self._cap
        return self._ts[slot], self._vals[slot]

    def _first_at_or_after(self, ts: float) -> int:
        """Logical index (0 = oldest kept) of the first sample with timestamp >= ts."""
        size = len(self)
        start = self._n - size
        lo, hi = 0, size
        while lo < hi:
            mid = (lo + hi) // 2
            if self._ts[(start + mid) % self._cap] < ts:
                lo = mid + 1
            else:
                hi = mid
        return lo

    def values(self, since: float, until: float) -> list[float]:
        """Values with ``since <= timestamp < until``, oldest first."""
        lo, hi = self._first_at_or_after(since), self._first_at_or_after(until)
        if lo >= hi:
            return []
        start = self._n - len(self)
        a, b = (start + lo) % self._cap, (start + hi - 1) % self._cap + 1
        if a < b:
            return self._vals[a:b].tolist()
        return self._vals[a:].tolist() + self._vals[:b].tolist()

    def points(self, since: float, until: float) -> list[tuple[float, float]]:
        lo, hi = self._first_at_or_after(since), self._first_at_or_after(until)
        start = self._n - len(self)
        slots = [(start + i) % self._cap for i in range(lo, hi)]
        return [(self._ts[s], self._vals[s]) for s in slots]
