"""How far has a metric moved, and how much should that count?

One idea, used by both the live engine and the public benchmark:

    shift    = (median(now) - median(before)) / max(spread(before), 5% of median(before))
    evidence = sum over the service's metrics of log(1 + shift), counting only upward moves

Why each piece is there:

* Median against median asks "did the level move and stay moved?". Scoring the single most extreme
  sample instead (as BARO does) lets one blip on a healthy service outrank a real, sustained fault.
* The spread is the interquartile range, so outliers in the baseline cannot hide a fault.
* The 5% floor is practical significance. A metric that is normally flat has a spread near zero, and
  without the floor a meaningless wobble on it would score in the thousands.
* The logarithm stops one huge ratio (latency 2 ms -> 2 s) from drowning out a service on which
  three separate metrics moved.
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Sequence

import numpy as np

RELATIVE_FLOOR = 0.05
IQR_TO_SIGMA = 1.349  # the IQR of a normal distribution, in standard deviations


def shift(
    before_median: float,
    before_iqr: float,
    now_median: float,
    *,
    absolute_floor: float = 1e-9,
    relative_floor: float = RELATIVE_FLOOR,
) -> float:
    """Signed movement in baseline spreads. Zero means "no different from before"."""
    scale = max(before_iqr / IQR_TO_SIGMA, relative_floor * abs(before_median), absolute_floor)
    return (now_median - before_median) / scale


def shifts(before: np.ndarray, after: np.ndarray, relative_floor: float = RELATIVE_FLOOR) -> np.ndarray:
    """:func:`shift` for every column of two (rows x metrics) tables at once."""
    q1, median, q3 = np.percentile(before, [25, 50, 75], axis=0)
    scale = np.maximum((q3 - q1) / IQR_TO_SIGMA, np.maximum(relative_floor * np.abs(median), 1e-9))
    moved: np.ndarray = (np.median(after, axis=0) - median) / scale
    return moved


def combine(values: Iterable[float]) -> float:
    """Total evidence from one service's metric shifts. Downward moves are effects, not causes."""
    return sum(math.log1p(v) for v in values if v > 0)


def rank_services(owner: Sequence[str | None], movement: Sequence[float]) -> list[tuple[str, float]]:
    """Services by total evidence, strongest first. ``owner[i]`` is None to ignore metric ``i``."""
    per_service: dict[str, list[float]] = {}
    for service, value in zip(owner, movement, strict=True):
        if service is not None:
            per_service.setdefault(service, []).append(float(value))
    scored = [(service, combine(values)) for service, values in per_service.items()]
    return sorted(scored, key=lambda pair: (-pair[1], pair[0]))
