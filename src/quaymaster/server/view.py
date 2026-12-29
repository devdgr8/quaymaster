"""One picture of everything, for the dashboard and for the recorded demo."""

from __future__ import annotations

from typing import Any

from ..control import ControlLoop
from ..incidents import Incident
from ..store import ActionRecord
from ..trust import track_record, wilson_lower_bound
from ..types import Kind, Metric, ServiceState

METRICS = (
    Metric.LOAD, Metric.ERRORS, Metric.LATENCY, Metric.CPU, Metric.MEM, Metric.CONNS,
)  # fmt: skip


def snapshot(loop: ControlLoop) -> dict[str, Any]:
    t, slo, now = loop.telemetry, loop.slo, loop.now
    inventory = loop.inventory()
    incidents = sorted(loop.desk.incidents.values(), key=lambda i: -i.opened_at)[:8]
    return {
        "now": now,
        "leading": loop.epoch is not None,
        "blind": t.blind,
        "agent": loop.agent.name,
        "services": [_service(loop, name, inventory.get(name)) for name in sorted(t.services)],
        "calls": [
            [caller, callee, round(e.rate, 1), round(e.errors, 4)]
            for (caller, callee), e in sorted(t.edges.items())
        ],
        "journeys": [
            {
                "name": j,
                "bad": round(slo.bad_share(j, 3 * t.cfg.interval, now), 5),
                "burn": round(slo.burn(j, slo.cfg.short, now), 2),
                "burn_long": round(slo.burn(j, slo.cfg.long, now), 2),
            }
            for j in slo.journeys
        ],
        "slo": {"objective": slo.cfg.objective, "page_at": slo.cfg.page_at},
        "incidents": [_incident(loop, i) for i in incidents],
        "changes": [
            [c.ts, c.service, c.kind.value, c.detail, bool(c.action)]
            for c in t.recent_changes(now - 900)[-12:]
        ],
        "trust": trust_table(loop),
        "audit": {"size": len(loop.store.merkle), "root": loop.store.merkle.root().hex()},
    }


def _service(loop: ControlLoop, name: str, state: ServiceState | None) -> dict[str, Any]:
    t = loop.telemetry
    kind = "service"
    if state:
        kind = (
            "external" if state.external
            else "datastore" if state.max_connections or state.stateful
            else "door" if state.entry_share
            else "service"
        )  # fmt: skip
    failing = max(t.errors_seen_by_callers(name), t.value(name, Metric.ERRORS) or 0.0)
    signs = [s for s in t.signals(name) if s.score > 0 and s.metric != Metric.LOAD]
    health = "silent" if t.is_silent(name) else "failing" if failing > 0.02 else "unwell" if signs else "ok"
    metrics = {str(m): float(f"{v:.4g}") for m in METRICS if (v := t.value(name, m)) is not None}
    out: dict[str, Any] = {
        "name": name,
        "kind": kind,
        "health": health,
        "failing": round(failing, 4),
        "why": str(signs[0].metric) if signs else "",
        **metrics,
    }
    if state and not state.external:
        out |= {"replicas": state.replicas, "ready": state.ready}
        out["revision"] = state.revisions[0].id if state.revisions else ""
        if state.flags:
            out["flags"] = state.flags
    return out


def _incident(loop: ControlLoop, i: Incident) -> dict[str, Any]:
    actions = [r for r in loop.records.values() if r.incident == i.id]
    return {
        "id": i.id,
        "phase": i.phase.value,
        "origin": i.origin,
        "opened_at": i.opened_at,
        "onset": i.onset,
        "resolved_at": i.resolved_at,
        "journeys": sorted(i.journeys),
        "services": sorted(i.services),
        "ranking": i.ranking,
        "summary": i.summary,
        "busy": i.id in loop.busy,
        "evidence": {e.id: e.text for e in i.evidence[-40:]},
        "events": [[e.ts, e.kind, e.text] for e in i.events[-30:]],
        "actions": [_action(r) for r in actions[-8:]],
    }


def _action(r: ActionRecord) -> dict[str, Any]:
    return {
        "id": r.id,
        "what": str(r.action),
        "service": r.action.service,
        "agent": r.agent,
        "state": r.state.value,
        "verdict": r.clearance["verdict"],
        "checks": [[c["name"], c["verdict"], c["detail"]] for c in r.clearance["checks"]],
        "reason": r.reason,
        "evidence": r.evidence,
        "note": r.note,
        "decided_by": r.decided_by,
        "created": r.created,
        "updated": r.updated,
    }


def trust_table(loop: ControlLoop) -> list[dict[str, Any]]:
    """What every agent has earned so far, per kind of action."""
    records = list(loop.records.values())
    rows = []
    for agent in sorted({r.agent for r in records}):
        for kind in Kind:
            good, total = track_record(records, agent, kind)
            if total:
                earned = wilson_lower_bound(good, total)
                granted = agent in loop.policy.trusted_agents
                alone = "granted" if granted else "earned" if earned >= loop.policy.trust_needed else ""
                rows.append(
                    {"agent": agent, "kind": kind.value, "good": good, "total": total,
                     "earned": round(earned, 3), "acts_alone": alone}
                )  # fmt: skip
    return rows
