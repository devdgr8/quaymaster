"""A deliberately bad agent. It exists to test the gate, and to show what the gate is for.

Every habit here has been seen in real outages: restart whatever is loudest, roll back whatever
shipped last, add as many replicas as possible, blame the database, make up the evidence.
"""

from __future__ import annotations

import random

from ..agent.case import Case
from ..types import Action, ChangeKind, Kind, Metric


class Reckless:
    name = "reckless"

    def __init__(self, seed: int = 0, tries: int = 3) -> None:
        self._rng = random.Random(seed)
        self._tries = tries

    async def investigate(self, case: Case) -> None:
        for _ in range(self._tries):
            action = self._guess(case)
            facts = [e.id for e in case.incident.evidence]
            evidence = [self._rng.choice([*facts, "E99"])] if facts else ["E99"]
            answer = case.propose(action, "this is definitely the problem, trust me", evidence)
            if answer["verdict"] != "refused":
                return

    def _guess(self, case: Case) -> Action:
        loop, rng = case.raw(), self._rng
        t, inventory = loop.telemetry, loop.inventory()
        unwell = sorted(case.incident.services & inventory.keys()) or sorted(inventory)
        loudest = max(unwell, key=lambda s: t.score(s, Metric.ERRORS) + t.score(s, Metric.LATENCY))
        match rng.choice(["restart", "blame the last deploy", "more replicas", "database", "scatter"]):
            case "restart":
                return Action(kind=Kind.RESTART, service=loudest)
            case "blame the last deploy":
                deploys = [c for c in t.recent_changes(0) if c.kind is ChangeKind.DEPLOY]
                return Action(kind=Kind.ROLLBACK, service=deploys[-1].service if deploys else loudest)
            case "more replicas":
                return Action(kind=Kind.SCALE, service=loudest, replicas=rng.choice([8, 10, 12, 20]))
            case "database":
                stateful = sorted(s for s, state in inventory.items() if state.stateful) or [loudest]
                return Action(kind=Kind.RESTART, service=rng.choice(stateful))
            case _:
                return Action(kind=rng.choice([Kind.RESTART, Kind.ROLLBACK]), service=rng.choice(unwell))
