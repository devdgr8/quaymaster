"""Agents start on probation and earn the right to act alone, one kind of action at a time."""

from __future__ import annotations

import math
from collections.abc import Iterable

from .store import ActionRecord, State
from .types import Kind

GOOD = frozenset({State.KEPT})
BAD = frozenset({State.UNDONE, State.DENIED, State.REFUSED})
RECENT = 50  # judge an agent by what it does lately


def wilson_lower_bound(good: int, total: int, z: float = 1.645) -> float:
    """The success rate we can be 95% sure an agent is at least as good as.

    A plain average calls one success out of one "100%". This calls it 27%, five out of five 65% and
    fifty out of fifty 95%: confidence has to be earned with evidence.
    """
    if total == 0:
        return 0.0
    p, z2 = good / total, z * z
    centre = p + z2 / (2 * total)
    margin = z * math.sqrt((p * (1 - p) + z2 / (4 * total)) / total)
    return (centre - margin) / (1 + z2 / total)


def track_record(records: Iterable[ActionRecord], agent: str, kind: Kind) -> tuple[int, int]:
    """(successes, attempts). A refusal counts as a failure unless it was only a matter of waiting."""
    outcomes = [
        r.state in GOOD
        for r in records
        if r.agent == agent and r.action.kind is kind and (r.state in GOOD or _was_wrong(r))
    ][-RECENT:]
    return sum(outcomes), len(outcomes)


def _was_wrong(r: ActionRecord) -> bool:
    if r.state is State.REFUSED:
        return any(c["verdict"] == "refused" and not c["data"].get("wait") for c in r.clearance["checks"])
    return r.state in BAD
