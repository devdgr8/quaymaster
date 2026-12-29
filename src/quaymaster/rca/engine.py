"""Rank the services most likely to be the cause, and say why in words a person can check.

    score = own evidence x (1 + boost for position in the call graph + boost for a recent change)

*Own* evidence is what a service did itself, after subtracting what its callees explain. It
multiplies everything else, on purpose: a deploy or a suspicious position in the graph can reorder
services that are misbehaving, but can never by itself accuse one that is healthy. That is what
stops "someone deployed a minute ago" from being blamed for an unrelated crash.

A third boost, for whichever service went wrong first, sounded just as sensible and was removed: over
1,169 simulated incidents with noisy telemetry it was right 6 times where the rest was wrong, and
wrong 11 times where the rest was right. See docs/BENCHMARKS.md.
"""

from __future__ import annotations

import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field

from ..telemetry import COST, FLOORS, MARGIN, OWN_ERRORS, OWN_LATENCY, SILENT, Telemetry
from ..types import Change, ChangeKind, Metric
from .evidence import combine

# What a service does by itself. Load is left out: more or less traffic is someone else's doing.
OWN_METRICS = (OWN_ERRORS, OWN_LATENCY, COST, Metric.CPU, Metric.MEM, Metric.RESTARTS, Metric.CONNS)

# Calls to it fail and it does not know: it hangs, is cut off, or died a moment ago and its last good
# numbers are still being averaged. No metric of its own will ever show this.
UNREACHABLE = "unreachable"

# Being busy is not being broken. These count only once there is little left.
SCARCE = {Metric.CPU: 0.75, Metric.CONNS: 0.8}

WORDS = {
    OWN_ERRORS: "fails by itself",
    OWN_LATENCY: "is slow by itself",
    COST: "burns more CPU per request than usual",
    Metric.CPU: "is short of CPU",
    Metric.MEM: "is using more memory",
    Metric.RESTARTS: "keeps restarting",
    Metric.CONNS: "is running out of connections",
}


@dataclass(frozen=True, slots=True)
class Weights:
    walk: float = 0.6
    change: float = 0.6


@dataclass(frozen=True, slots=True)
class Suspect:
    service: str
    score: float
    share: float  # of the total score; how far ahead it is, not a probability
    reasons: tuple[str, ...]
    parts: dict[str, float]
    path: tuple[str, ...]  # how the trouble reaches users
    change: Change | None = None
    metrics: dict[str, tuple[float, float]] = field(default_factory=dict)  # metric -> (normal, now)


def own_scores(t: Telemetry, service: str) -> dict[str, float]:
    if t.is_silent(service):
        # It cannot speak for itself, so its callers do, in the same unit as anyone's own errors.
        # How full its memory was when it went quiet says a lot about why.
        return {SILENT: _from_outside(t, service), Metric.MEM: t.score(service, Metric.MEM)}
    if (service, Metric.LOAD) not in t.tracks:
        return {OWN_ERRORS: _from_outside(t, service)}  # someone else's service: it never reports
    scores = {
        m: t.score(service, m)
        for m in OWN_METRICS
        if m not in SCARCE or (t.value(service, m) or 0.0) >= SCARCE[Metric(m)]
    }
    unnoticed = t.errors_seen_by_callers(service) - MARGIN * (t.value(service, Metric.ERRORS) or 0.0)
    if unnoticed > 0.02:
        scores[UNREACHABLE] = unnoticed / FLOORS[OWN_ERRORS]
    if t.seconds_until_full(service) is not None:
        # A slow leak drags its own baseline along and never looks unusual. Where it is heading does.
        scores[Metric.MEM] = max(scores[Metric.MEM], t.cfg.enter)
    return scores


def _from_outside(t: Telemetry, service: str) -> float:
    seen = t.errors_seen_by_callers(service)
    return seen / FLOORS[OWN_ERRORS] if seen > 0.02 else 0.0


def symptom(t: Telemetry, service: str) -> float:
    """How unhealthy a service looks to whoever calls it, whoever's fault that is."""
    if t.is_silent(service) or (service, Metric.LOAD) not in t.tracks:
        return combine([_from_outside(t, service)])
    failing = max(t.score(service, Metric.ERRORS), _from_outside(t, service))
    return combine((failing, t.score(service, Metric.LATENCY)))


def rank(
    t: Telemetry,
    impacted: Mapping[str, float],
    onset: float,
    *,
    among: Collection[str] | None = None,
    lookback: float = 1800.0,
    weights: Weights | None = None,
    limit: int = 5,
) -> list[Suspect]:
    """``impacted`` maps each hurting user journey to how badly it hurts; ``onset`` is when it began.

    ``among`` limits the search to the services of one incident, so that two unrelated faults are not
    blamed on each other.
    """
    w = weights or Weights()
    graph = t.graph
    considered = t.services if among is None else t.services & set(among)
    parts = {s: {m: v for m, v in own_scores(t, s).items() if v >= t.cfg.leave} for s in considered}
    own = {s: combine(p.values()) for s, p in parts.items()}
    top = max(own.values(), default=0.0)
    if top <= 0:
        return []
    look = {s: symptom(t, s) for s in t.services}
    walk = graph.blame_walk(impacted, lambda n: look.get(n, 0.0), lambda n: own.get(n, 0.0))
    furthest = max(walk.values(), default=0.0) or 1.0

    scored = []
    for service, evidence in own.items():
        if not evidence:
            continue
        change = _suspicious_change(t, service, onset, lookback)
        nearness = math.exp(-max(0.0, onset - change.ts) / (lookback / 3)) if change else 0.0
        boost = w.walk * walk.get(service, 0.0) / furthest + w.change * nearness
        scored.append((evidence / top * (1 + boost), service, change))
    scored.sort(key=lambda x: (-x[0], x[1]))
    total = sum(s for s, _, _ in scored)
    worst = max(impacted, key=lambda j: impacted[j], default="")
    return [
        Suspect(
            service=service,
            score=round(score, 4),
            share=round(score / total, 4),
            reasons=_reasons(t, service, parts[service], change, onset),
            parts={k: round(v, 2) for k, v in parts[service].items()},
            path=tuple(graph.strongest_path(worst, service, lambda n: look.get(n, 0.0) / 10)),
            change=change,
            metrics={
                m: (t.normal(service, m) or 0.0, t.value(service, m) or 0.0)
                for m in parts[service]
                if (service, m) in t.tracks
            },
        )
        for score, service, change in scored[:limit]
    ]


def _suspicious_change(t: Telemetry, service: str, onset: float, lookback: float) -> Change | None:
    """The last change by a person or pipeline before the trouble began. Our own do not count, and
    neither does a release that we have taken back since."""
    slack = 4 * t.cfg.interval  # onset is estimated from smoothed samples and runs a little late
    found = [c for c in t.recent_changes(onset - lookback, service) if c.ts <= onset + slack and not c.action]
    if found and (back := t.rolled_back(service)):
        found = [c for c in found if c.kind is not ChangeKind.DEPLOY or c.ts > back.ts]
    return found[-1] if found else None


def _reasons(
    t: Telemetry, service: str, parts: Mapping[str, float], change: Change | None, onset: float
) -> tuple[str, ...]:
    reasons = []
    if SILENT in parts:
        reasons.append("has stopped reporting, and its callers cannot reach it")
    if UNREACHABLE in parts:
        seen, knows = t.errors_seen_by_callers(service), t.value(service, Metric.ERRORS) or 0.0
        reasons.append(f"cannot be reached: {seen:.0%} of the calls to it fail, and it reports {knows:.0%}")
    for metric in sorted(parts, key=lambda m: -parts[m]):
        if metric in WORDS:
            normal, now = t.normal(service, metric), t.value(service, metric)
            if metric == COST and normal and now:
                reasons.append(f"burns {now / normal:.1f} times the usual CPU per request")
                continue
            detail = (
                f" ({_show(metric, now)}, normally {_show(metric, normal)})" if normal is not None else ""
            )
            reasons.append(WORDS[metric] + detail)
    left = t.seconds_until_full(service)
    if left is not None:
        reasons.append(f"will run out of memory in about {left / 60:.0f} min")
    if change:
        ago = max(0, round(onset - change.ts))
        reasons.append(f"changed {ago} s before the trouble began: {change.detail}")
    return tuple(reasons[:5])


def _show(metric: str, value: float | None) -> str:
    if value is None:
        return "?"
    if metric in (Metric.LATENCY, OWN_LATENCY):
        return f"{value:.0f} ms"
    if metric == Metric.RESTARTS:
        return f"{value:.0f}"
    return f"{value * 100:.1f}%"
