"""Rank services in a recorded incident given only 'before' and 'after' metric tables.

This is the entry point the RCAEval benchmark uses. It calls exactly the evidence function the live
engine uses, so the public number describes the code that ships. There is no dependency graph and
no change history in that dataset, so this measures the metric evidence alone.
"""

from __future__ import annotations

from collections.abc import Sequence

import numpy as np

from .evidence import rank_services, shifts

# Request volume falling or rising is a consequence of a fault elsewhere, not a cause.
IGNORED_METRICS = ("load", "workload")


def _owner(column: str, usable: bool) -> str | None:
    service, _, metric = column.partition("_")
    return service.replace("-db", "") if usable and metric not in IGNORED_METRICS else None


def rank_case(columns: Sequence[str], before: np.ndarray, after: np.ndarray) -> list[str]:
    usable = (np.ptp(before, axis=0) > 0) & (np.ptp(after, axis=0) > 0)
    owner = [_owner(c, bool(ok)) for c, ok in zip(columns, usable, strict=True)]
    return [service for service, _ in rank_services(owner, shifts(before, after).tolist())]
