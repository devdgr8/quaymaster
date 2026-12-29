"""Turning many alerts into few incidents, and keeping the facts about each."""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from typing import Any

from .ds.unionfind import UnionFind
from .slo import SloTracker
from .telemetry import Telemetry
from .types import Metric


class Phase(StrEnum):
    INVESTIGATING = "investigating"
    WAITING = "waiting"  # an action is held until a person decides
    MITIGATING = "mitigating"  # an action is being applied or verified
    ESCALATED = "escalated"  # handed to a person, with the evidence
    RESOLVED = "resolved"


@dataclass(frozen=True, slots=True)
class Evidence:
    """A fact established by the system. Agents can cite these, but cannot write them."""

    id: str
    ts: float
    kind: str
    service: str
    text: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class Event:
    ts: float
    kind: str
    text: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass(slots=True)
class Incident:
    id: str
    opened_at: float
    onset: float
    origin: str  # "burn" (users are hurting) or "forecast" (they are about to)
    phase: Phase = Phase.INVESTIGATING
    services: set[str] = field(default_factory=set)
    journeys: dict[str, float] = field(default_factory=dict)  # journey -> worst burn rate seen
    evidence: list[Evidence] = field(default_factory=list)
    events: list[Event] = field(default_factory=list)
    ranking: list[dict[str, Any]] = field(default_factory=list)  # latest answer to "who did it?"
    summary: str = ""
    resolved_at: float | None = None
    calm_since: float | None = None
    look_at: float = 0.0  # when an agent should look at it (again)

    @property
    def is_open(self) -> bool:
        return self.phase is not Phase.RESOLVED

    @property
    def suspects(self) -> list[str]:
        return [str(r["service"]) for r in self.ranking]

    def cite(self, ts: float, kind: str, service: str, text: str, **data: Any) -> str:
        """Record a fact and return its id. The same fact keeps the same id."""
        for known in self.evidence:
            if (known.kind, known.service, known.text) == (kind, service, text):
                return known.id
        self.evidence.append(Evidence(f"E{len(self.evidence) + 1}", ts, kind, service, text, data))
        return self.evidence[-1].id

    def find(self, evidence_id: str) -> Evidence | None:
        return next((e for e in self.evidence if e.id == evidence_id), None)

    def log(self, ts: float, kind: str, text: str, **data: Any) -> None:
        self.events.append(Event(ts, kind, text, data))

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "phase": self.phase.value, "services": sorted(self.services)}

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> Incident:
        return cls(
            **{
                **raw,
                "phase": Phase(raw["phase"]),
                "services": set(raw["services"]),
                "evidence": [Evidence(**e) for e in raw["evidence"]],
                "events": [Event(**e) for e in raw["events"]],
            }
        )


class IncidentDesk:
    """Opens, updates and closes incidents.

    One fault makes many services look sick. Anomalous services that call each other are joined with
    a union-find, and each connected group is one incident, however many alerts it raised. Two
    unrelated faults stay two incidents, so they can be worked on at the same time.
    """

    def __init__(
        self,
        telemetry: Telemetry,
        slo: SloTracker,
        new_id: Callable[[], str],
        *,
        horizon: float = 900.0,
        calm_for: float = 30.0,
    ) -> None:
        self.t, self.slo = telemetry, slo
        self.new_id = new_id
        self.horizon = horizon  # how far ahead a resource running out is worth acting on
        self.calm_for = calm_for
        self.incidents: dict[str, Incident] = {}

    @property
    def open(self) -> list[Incident]:
        return [i for i in self.incidents.values() if i.is_open]

    def frozen(self, at: float) -> set[str]:
        """Services that were part of an open incident at that moment."""
        return {
            s
            for i in self.incidents.values()
            if i.opened_at <= at and (i.resolved_at is None or at < i.resolved_at)
            for s in i.services
        }

    def tick(self) -> tuple[list[Incident], list[Incident]]:
        """Returns (newly opened, newly resolved)."""
        if self.t.blind:
            return [], []
        opened = self._open_and_update()
        return opened, self._close()

    # ------------------------------------------------------------------ opening

    def _unwell(self) -> set[str]:
        unwell = {s.service for s in self.t.signals() if s.score > 0 and s.metric != Metric.LOAD}
        return unwell | {s for s in self.t.services if self.t.errors_seen_by_callers(s) > 0.02}

    def _groups(self, unwell: Iterable[str]) -> list[set[str]]:
        joined: UnionFind[str] = UnionFind()
        members = set(unwell)
        for service in sorted(members):  # a set has another order in every process
            joined.find(service)
        for caller, callee in self.t.edges:
            if caller in members and callee in members:
                joined.union(caller, callee)
        return [set(g) for g in joined.groups()]

    def _open_and_update(self) -> list[Incident]:
        now = self.t.now
        paging = self.slo.paging(now)
        filling = {
            s: left
            for s in sorted(self.t.services)
            if (left := self.t.seconds_until_full(s)) is not None and left < self.horizon
        }
        opened = []
        for group in self._groups(self._unwell() | set(paging) | set(filling)):
            hurting = {j: burn for j, burn in paging.items() if j in group}
            soon = {s: left for s, left in filling.items() if s in group}
            if not hurting and not soon:
                continue
            incident = next((i for i in self.open if i.services & group), None)
            if incident is None:
                incident = self._start(group, hurting, soon)
                opened.append(incident)
            self._note_impact(incident, group, hurting)
        return opened

    def _start(self, group: set[str], hurting: dict[str, float], soon: dict[str, float]) -> Incident:
        now = self.t.now
        starts = [s.onset for name in group for s in self.t.signals(name) if s.metric != Metric.LOAD]
        # A slow leak starts long before it hurts. For anything else, trouble that began much
        # earlier than the page is usually a different story.
        recent = [at for at in starts if now - at < 600] or [now]
        incident = Incident(
            id=self.new_id(), opened_at=now, onset=min(recent), origin="burn" if hurting else "forecast"
        )
        self.incidents[incident.id] = incident
        for service, left in soon.items():
            text = f"memory of {service} will be full in about {left / 60:.0f} min at the current rate"
            incident.cite(now, "forecast", service, text, seconds=round(left))
        what = (
            f"{' and '.join(sorted(hurting))} {'is' if len(hurting) == 1 else 'are'} failing users"
            if hurting
            else "early warning: something is about to run out"
        )
        incident.log(now, "opened", what)
        return incident

    def _note_impact(self, incident: Incident, group: set[str], hurting: dict[str, float]) -> None:
        incident.services |= group
        for journey, burn in hurting.items():
            if journey not in incident.journeys:
                bad = self.slo.bad_share(journey, self.slo.cfg.short, self.t.now)
                incident.cite(
                    self.t.now, "impact", journey, f"{journey}: {bad:.1%} of requests bad", bad=round(bad, 4)
                )
            incident.journeys[journey] = max(burn, incident.journeys.get(journey, 0.0))
        if hurting:
            incident.origin = "burn"

    # ------------------------------------------------------------------ closing

    def is_calm(self, incident: Incident, window: float = 60.0) -> bool:
        """Users are fine again, and nothing in the incident is still heading for its limit."""
        now = self.t.now
        if not all(self.slo.is_calm(j, window, now) for j in incident.journeys):
            return False
        if any(self.t.is_silent(s) for s in incident.services):
            return False
        return all((self.t.seconds_until_full(s) or math.inf) > self.horizon for s in incident.services)

    def _close(self) -> list[Incident]:
        now = self.t.now
        closed = []
        for incident in self.open:
            if incident.phase is Phase.MITIGATING or not self.is_calm(incident):
                incident.calm_since = None
                continue
            incident.calm_since = incident.calm_since or now
            if now - incident.calm_since >= self.calm_for:
                incident.phase = Phase.RESOLVED
                incident.resolved_at = now
                incident.log(now, "resolved", "users are fine again")
                closed.append(incident)
        return closed
