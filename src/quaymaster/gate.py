"""The gate. Every action passes through here, whoever proposes it.

Three properties make it worth trusting, and each has a test:

* It is ordinary code. No model is consulted, so no prompt can talk it round.
* It believes nothing in the proposal. Claims are checked against telemetry and the platform.
* Verdicts combine with max(). A check can make the outcome stricter and never looser, so adding a
  check, or having one crash, can only ever make the system safer.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from .incidents import Incident
from .policy import Policy
from .rca.engine import own_scores
from .rca.evidence import combine
from .store import ActionRecord, State
from .telemetry import Telemetry
from .types import Check, Clearance, Inventory, Kind, Metric, Proposal, ServiceState, Verdict

CLEARED, HELD, REFUSED = Verdict.CLEARED, Verdict.HELD, Verdict.REFUSED
NEVER_RAN = frozenset({State.REFUSED, State.HELD, State.DENIED, State.EXPIRED, State.STALE})


@dataclass(frozen=True, slots=True)
class Situation:
    """Everything the gate may look at. All of it comes from the system, none from the proposal."""

    now: float
    telemetry: Telemetry
    inventory: Inventory
    incident: Incident
    policy: Policy
    others: Sequence[ActionRecord]  # every other action on record
    agent: str
    trust: float  # what this agent has earned for this kind of action, 0..1

    def reach(self, service: str) -> set[str]:
        """The user journeys that pass through a service."""
        entries = {n for n, s in self.inventory.items() if s.entry_share > 0}
        return ({service} | self.telemetry.graph.upstream(service)) & entries

    def failing(self, service: str) -> float:
        """Share of a service's requests that already fail."""
        if self.telemetry.is_silent(service):
            return 1.0
        own = self.telemetry.value(service, Metric.ERRORS) or 0.0
        return max(own, self.telemetry.errors_seen_by_callers(service))

    def own_trouble(self, service: str) -> float:
        """Evidence against the service itself, with everything it inherits already subtracted."""
        scores = own_scores(self.telemetry, service).values()
        return combine(v for v in scores if v >= self.telemetry.cfg.leave)


Data = dict[str, object]
Rule = Callable[[Proposal, ServiceState, Situation], tuple[Verdict, str] | tuple[Verdict, str, Data]]


def visibility(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    age = s.now - s.telemetry.now
    if s.telemetry.blind or age > 4 * s.telemetry.cfg.interval:
        return REFUSED, "monitoring is not reporting, so nobody could tell whether this helped"
    return CLEARED, "monitoring is live"


def scope(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    name, kind = target.name, p.action.kind
    if target.external:
        return REFUSED, f"{name} is run by someone else"
    if name in s.policy.hands_off:
        return REFUSED, f"policy says {name} is never touched"
    if target.stateful:
        return HELD, f"{name} holds data, so a person decides"
    if target.protected:
        return HELD, f"the owners of {name} want a person to decide"
    if kind in s.policy.always_ask:
        return HELD, f"policy wants a person to decide every {kind}"
    near = s.telemetry.graph
    involved = s.incident.services
    neighbours = {n for m in involved if m in near for n in (*near.callees[m], *near.callers[m])}
    if name not in involved | neighbours:
        return REFUSED, f"{name} has nothing to do with this incident"
    return CLEARED, f"{name} is part of this incident"


def citations(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    if not p.evidence:
        return REFUSED, "no evidence was cited"
    made_up = [e for e in p.evidence if s.incident.find(e) is None]
    if made_up:
        return REFUSED, f"{', '.join(made_up[:5])} does not exist in this incident"
    graph = s.telemetry.graph
    near = {target.name, *graph.callees.get(target.name, ()), *graph.callers.get(target.name, ())}
    cited = {found.service for e in p.evidence if (found := s.incident.find(e))}
    if not cited & near:
        return HELD, f"the evidence is about {', '.join(sorted(cited))}, not {target.name}"
    return CLEARED, f"{len(p.evidence)} facts cited, all on record"


def grounds(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    """Is this the kind of trouble this kind of action can fix? Judged from telemetry alone."""
    a, t, name = p.action, s.telemetry, target.name
    trouble = s.own_trouble(name) > 0
    match a.kind:
        case Kind.ROLLBACK:
            if len(target.revisions) < 2:
                return REFUSED, f"{name} has no earlier revision to go back to"
            if back := t.rolled_back(name):
                return HELD, f"{name} was rolled back {s.now - back.ts:.0f}s ago; going further is a guess"
            current = target.revisions[0]
            since = s.incident.onset - current.created
            if not -60 <= since <= s.policy.release_lookback:
                return HELD, f"{name} was not released shortly before the trouble began"
            if not trouble:
                return HELD, f"{name} was released recently but shows no trouble of its own"
            return CLEARED, f"{current.id} went out {max(0, since):.0f}s before the trouble and misbehaves"
        case Kind.RESTART:
            if t.is_silent(name):
                return CLEARED, f"{name} has stopped responding"
            memory = t.value(name, Metric.MEM) or 0.0
            if memory >= 0.8 or t.seconds_until_full(name) is not None:
                return CLEARED, f"{name} is running out of memory ({memory:.0%})"
            return HELD, f"{name} is up and has memory to spare; a restart would be a guess"
        case Kind.SCALE if (a.replicas or 0) >= target.replicas:
            cpu = t.value(name, Metric.CPU) or 0.0
            if cpu < s.policy.busy_at:
                return HELD, f"{name} uses {cpu:.0%} of its CPU; more replicas would not help"
            return CLEARED, f"{name} is busy ({cpu:.0%} of its CPU)"
        case Kind.SCALE:
            grew = [
                c
                for c in t.recent_changes(s.incident.onset - s.policy.release_lookback, name)
                if c.kind == "scale" and c.was.isdigit() and int(c.was) < target.replicas and not c.action
            ]
            if not grew or (a.replicas or 0) < int(grew[-1].was):
                return HELD, f"{name} was not scaled up recently, so scaling down is a guess"
            return CLEARED, f"{name} was scaled up from {grew[-1].was} shortly before the trouble"
        case Kind.SET_FLAG:
            if a.flag not in target.flags:
                return REFUSED, f"{name} has no flag called {a.flag}"
            if target.flags[a.flag] is a.enabled:
                return REFUSED, f"{a.flag} is already {'on' if a.enabled else 'off'}"
            flipped = any(c.flag == a.flag for c in t.recent_changes(s.incident.onset - 3600, name))
            if a.flag not in target.kill_switches and not flipped:
                return HELD, f"the owners of {name} did not mark {a.flag} as safe to flip in an incident"
            sick = [c for c in t.graph.callees.get(name, ()) if s.failing(c) > 0.05]
            if not trouble and not sick:
                return HELD, f"neither {name} nor anything it calls is in trouble"
            why = f"{sick[0]}, which it calls, is failing" if sick else f"{name} is in trouble"
            return CLEARED, f"{a.flag} may be flipped in an incident, and {why}"


def capacity(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str, Data]:
    a, t, name = p.action, s.telemetry, target.name
    if a.kind is not Kind.SCALE:
        return CLEARED, "does not change capacity", {}
    want = a.replicas or 0
    if target.autoscaled:
        return REFUSED, f"an autoscaler sets the replicas of {name} and would undo this", {}
    if want == target.replicas:
        return REFUSED, f"{name} already runs {want} replicas", {}
    if not target.min_replicas <= want <= target.max_replicas:
        low, high = target.min_replicas, target.max_replicas
        return REFUSED, f"{name} may run {low} to {high} replicas, not {want}", {"most": high}
    if want < target.replicas:
        cpu = (t.value(name, Metric.CPU) or 0.0) * target.replicas / want
        if cpu > 0.85:
            return REFUSED, f"{want} replicas would run at {cpu:.0%} CPU", {}
        return CLEARED, f"{want} replicas would run at {cpu:.0%} CPU", {}
    for datastore, pool in target.pools.items():
        limit = s.inventory[datastore].max_connections if datastore in s.inventory else None
        if not limit:
            continue
        used = t.value(datastore, Metric.CONNS)
        if used is None:
            return HELD, f"cannot see how many connections {datastore} has left", {}
        room = math.floor((s.policy.connection_ceiling - used) * limit / pool)
        if want - target.replicas > room:
            most = target.replicas + max(0, room)
            text = f"each replica opens {pool} connections; {datastore} has room for {most} replicas at most"
            return REFUSED, text, {"most": most}
    if want > target.replicas * s.policy.max_scale_factor:
        return HELD, f"{want} is more than {s.policy.max_scale_factor:g} times what runs now", {}
    return CLEARED, "within limits, and the databases behind it have room", {}


def reversibility(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    if p.action.kind is Kind.ROLLBACK and target.revisions and not target.revisions[0].reversible:
        current = target.revisions[0].id
        return REFUSED, f"{current} migrated the database one way; the old code cannot read it"
    return CLEARED, "can be undone"


def blast_radius(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str, Data]:
    """User traffic passing through x share touched at once x share that still works.

    The last factor matters: restarting something that is already dead puts nothing at risk.
    """
    entries = {n: svc.entry_share for n, svc in s.inventory.items() if svc.entry_share > 0}
    if not entries:
        return HELD, "no service is marked as user-facing, so the blast radius is unknown", {}
    graph = s.telemetry.graph
    known = target.name in graph
    exposure = graph.exposure(target.name, entries) if known else 1.0  # never seen it: assume the worst
    a, n = p.action, max(1, target.replicas)
    match a.kind:
        case Kind.RESTART:
            at_once = max(1, n // 4) / n
        case Kind.SCALE:
            at_once = max(0, n - (a.replicas or 0)) / n
        case _:
            at_once = 1.0
    working = 1.0 - s.failing(target.name)
    risk = exposure * at_once * working
    data: Data = {
        "exposure": round(exposure, 3),
        "at_once": round(at_once, 3),
        "working": round(working, 3),
        "risk": round(risk, 3),
    }
    text = f"puts {risk:.0%} of user traffic at risk (limit {s.policy.max_blast_radius:.0%})"
    return (HELD if risk > s.policy.max_blast_radius else CLEARED), text, data


def tempo(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    ran = [r for r in s.others if r.state not in NEVER_RAN]
    if any(
        r.incident == p.incident and r.action == p.action and r.state in (State.UNDONE, State.FAILED)
        for r in ran
    ):
        return REFUSED, "this was already tried in this incident and did not help"
    recent = [r for r in ran if s.now - r.created < s.policy.window]
    limits = [
        (sum(r.action.service == target.name for r in recent), s.policy.actions_per_service, target.name),
        (sum(r.incident == p.incident for r in ran), s.policy.actions_per_incident, "this incident"),
        (len(recent), s.policy.actions_per_window, "the whole system"),
    ]
    for count, limit, what in limits:
        if count >= limit:
            return HELD, f"{count} actions already on {what}; more would be thrashing"
    return CLEARED, "within the pace limits"


def conflict(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str, Data]:
    """Two changes that touch the same users at the same time cannot be told apart afterwards."""
    mine = s.reach(target.name) | {target.name}
    for r in s.others:
        if r.is_running and mine & (s.reach(r.action.service) | {r.action.service}):
            return REFUSED, f"'{r.action}' is still in progress and affects the same users", {"wait": True}
        if r.state is State.HELD and r.incident == p.incident:
            return REFUSED, f"'{r.action}' is already waiting for a person", {"wait": True}
    return CLEARED, "nothing else in progress affects the same users", {}


def people(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    """If someone is already working on the target, stay out of their way.

    A change around the moment the incident opened is a suspect, not a responder: nobody reacts within
    a few samples.
    """
    since = s.incident.opened_at + 4 * s.telemetry.cfg.interval
    theirs = [c for c in s.telemetry.recent_changes(since, target.name) if not c.action]
    if theirs:
        return HELD, f"someone changed {target.name} during this incident: {theirs[-1].detail}"
    return CLEARED, f"nobody else has touched {target.name} since the incident began"


def freeze(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    reason = s.policy.frozen_because(s.now)
    return (HELD, f"change freeze: {reason}") if reason else (CLEARED, "no change freeze")


def trust(p: Proposal, target: ServiceState, s: Situation) -> tuple[Verdict, str]:
    if s.agent in s.policy.trusted_agents:
        return CLEARED, f"{s.agent} is trusted by policy"
    text = (
        f"{s.agent} has earned {s.trust:.0%} for {p.action.kind}, and {s.policy.trust_needed:.0%} is needed"
    )
    return (CLEARED if s.trust >= s.policy.trust_needed else HELD), text


RULES: tuple[Rule, ...] = (
    visibility, scope, citations, grounds, capacity, reversibility,
    blast_radius, tempo, conflict, people, freeze, trust,
)  # fmt: skip


def clear(p: Proposal, s: Situation) -> Clearance:
    """Run every check and return the strictest verdict, with all the reasons."""
    target = s.inventory.get(p.action.service)
    if target is None:
        checks = [Check("scope", REFUSED, f"there is no service called {p.action.service}")]
    else:
        checks = [_run(rule, p, target, s) for rule in RULES]
    return Clearance(
        verdict=max(c.verdict for c in checks),
        checks=tuple(checks),
        action=p.action,
        agent=s.agent,
        incident=p.incident,
        issued_at=s.now,
        expect=target.version if target else "",
    )


def _run(rule: Rule, p: Proposal, target: ServiceState, s: Situation) -> Check:
    name = rule.__name__
    try:
        verdict, detail, *rest = rule(p, target, s)
    except Exception as error:
        return Check(name, REFUSED, f"this check failed to run ({type(error).__name__}), so the answer is no")
    return Check(name, verdict, detail, dict(rest[0]) if rest else {})
