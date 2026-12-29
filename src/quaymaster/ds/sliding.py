"""Quantiles over a moving window, for baselines that have to be cheap on every tick."""

from __future__ import annotations

from bisect import bisect_left, insort
from collections import deque


class SlidingQuantile:
    """Any quantile of the last ``size`` values.

    The textbook answer is two heaps with lazy deletion: O(log n), but it only gives one fixed
    quantile, and we need three (q1, median, q3). A sorted list gives all of them in O(1).
    Finding the slot is O(log n); inserting shifts memory, which is O(n) but is one memmove of at
    most a few kilobytes. bench/speed.py measures it: for our window sizes the list wins.
    """

    __slots__ = ("_order", "_size", "_sorted")

    def __init__(self, size: int) -> None:
        if size < 1:
            raise ValueError("size must be at least 1")
        self._size = size
        self._order: deque[float] = deque()
        self._sorted: list[float] = []

    def __len__(self) -> int:
        return len(self._sorted)

    def push(self, value: float) -> None:
        if len(self._order) == self._size:
            oldest = self._order.popleft()
            del self._sorted[bisect_left(self._sorted, oldest)]
        self._order.append(value)
        insort(self._sorted, value)

    def quantile(self, q: float) -> float:
        """Linear interpolation between the two nearest ranks, the same rule numpy uses."""
        if not self._sorted:
            raise ValueError("quantile of an empty window")
        position = q * (len(self._sorted) - 1)
        low = int(position)
        high = min(low + 1, len(self._sorted) - 1)
        return self._sorted[low] + (position - low) * (self._sorted[high] - self._sorted[low])

    def median(self) -> float:
        return self.quantile(0.5)

    def iqr(self) -> float:
        return self.quantile(0.75) - self.quantile(0.25)
