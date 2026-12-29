"""DDSketch (Masson et al., VLDB 2019): latency quantiles with a guaranteed relative error."""

from __future__ import annotations

import math
from collections.abc import Iterable


class DDSketch:
    """Counts values in buckets whose edges grow geometrically.

    Every value in a bucket is within ``accuracy`` of the bucket's midpoint, so any quantile is too:
    at 1%, a true p99 of 200 ms is reported between 198 and 202 ms.

    The property we need is that sketches **merge** by adding counts. Percentiles do not average
    (the mean of two pods' p99 is not the service's p99), so each pod sends a sketch and the sum is
    exact in the same sense as one sketch that saw every request.
    """

    __slots__ = ("_buckets", "_gamma", "_log_gamma", "_zeros", "accuracy", "count")

    def __init__(self, accuracy: float = 0.01) -> None:
        if not 0 < accuracy < 1:
            raise ValueError("accuracy must be between 0 and 1")
        self.accuracy = accuracy
        self._gamma = (1 + accuracy) / (1 - accuracy)
        self._log_gamma = math.log(self._gamma)
        self._buckets: dict[int, int] = {}
        self._zeros = 0
        self.count = 0

    def add(self, value: float, times: int = 1) -> None:
        if value < 0 or not math.isfinite(value):
            raise ValueError("DDSketch holds finite, non-negative values")
        self.count += times
        if value < 1e-9:
            self._zeros += times
            return
        key = math.ceil(math.log(value) / self._log_gamma)
        self._buckets[key] = self._buckets.get(key, 0) + times

    def extend(self, values: Iterable[float]) -> None:
        for value in values:
            self.add(value)

    def merge(self, other: DDSketch) -> None:
        if other.accuracy != self.accuracy:
            raise ValueError("cannot merge sketches with different accuracy")
        for key, times in other._buckets.items():
            self._buckets[key] = self._buckets.get(key, 0) + times
        self._zeros += other._zeros
        self.count += other.count

    def quantile(self, q: float) -> float:
        if not self.count:
            raise ValueError("quantile of an empty sketch")
        rank = q * (self.count - 1)
        seen = self._zeros
        if seen > rank:
            return 0.0
        for key in sorted(self._buckets):
            seen += self._buckets[key]
            if seen > rank:
                return float(2 * self._gamma**key / (self._gamma + 1))
        raise AssertionError("unreachable: counts always reach the rank")

    def __len__(self) -> int:
        """Buckets in use, which is what memory grows with."""
        return len(self._buckets)
