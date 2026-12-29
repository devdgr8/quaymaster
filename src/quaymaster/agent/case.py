"""Everything an agent can do about an incident.

The built-in playbook, Claude and any outside agent on MCP get exactly this and nothing else: read
the facts, propose one typed action, or hand over to a person. There is no method that changes
production.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any

from ..incidents import Incident
from ..rca.engine import Suspect, rank
from ..store import ActionRecord, State
from ..telemetry import COST, OWN_ERRORS, OWN_LATENCY
from ..types import Action, Change, Kind, Metric, NotAllowed, Proposal

if TYPE_CHECKING:
    from ..control import ControlLoop

SHOWN = (
    Metric.LOAD, Metric.ERRORS, OWN_ERRORS, Metric.LATENCY, OWN_LATENCY,
    Metric.CPU, COST, Metric.MEM, Metric.RESTARTS, Metric.CONNS,
)  # fmt: skip


class Case:
    def __init__(self, loop: ControlLoop, incident: Incident, agent: str, *, not_before: float = 0.0) -> None:
        self._loop = loop
        self.incident = incident
        self.agent = agent
        self.proposed = 0
        self._not_before = not_before  # giving up earlier than this would be premature
        self.unsure = False

    def _cite(self, kind: str, service: str, text: str, **data: Any) -> str:
        return self.incident.cite(self._loop.now, kind, service, text, **data)

    def note_step(self, tool: str, args: dict[str, Any]) -> None:
        """Let people follow an investigation while it happens, and count its steps: each one stays with
        the incident, so an agent that never stops asking would slow down everybody else."""
        taken = sum(e.kind == "agent.step" and e.data["by"] == self.agent for e in self.incident.events)
        if taken >= self._loop.policy.calls_per_incident:
            raise NotAllowed(f"{self.agent} has used all its {taken} tool calls for this incident")
        shown = ", ".join(str(v)[:80] for k, v in args.items() if k in ("service", "query", "kind"))
        text = f"{self.agent}: {tool.replace('_', ' ')} {shown}".strip()
        self.incident.log(self._loop.now, "agent.step", text, by=self.agent)

    # ------------------------------------------------------------------ reading

    def overview(self) -> dict[str, Any]:
        """The incident so far: who is hurting, since when, and what has been tried."""
        i, now = self.incident, self._loop.now
        tried = [r for r in self._loop.records.values() if r.incident == i.id]
        return {
            "incident": i.id,
            "began_seconds_ago": round(now - i.onset),
            "kind": "users are hurting" if i.journeys else "early warning, users are not hurting yet",
            "user_journeys_hurting": {
                j: f"{self._loop.slo.bad_share(j, 60, now):.1%} of requests bad" for j in i.journeys
            },
            "services_looking_unwell": sorted(i.services),
            "evidence": [{"id": e.id, "about": e.service, "fact": e.text} for e in i.evidence[:12]],
            "already_tried": [
                {"action": str(r.action), "result": r.state.value, "note": r.note} for r in tried
            ],
        }

    def suspects(self) -> list[Suspect]:
        i = self.incident
        lookback = self._loop.policy.release_lookback
        return rank(
            self._loop.telemetry,
            i.journeys,
            i.onset,
            among=i.services,
            lookback=lookback,
            weights=self._loop.cfg.weights,
        )

    def rank_causes(self) -> list[dict[str, Any]]:
        """The services most likely to be the cause, each with its reasons and an evidence id."""
        ranking = [
            {
                "service": s.service,
                "share_of_suspicion": round(s.share, 2),
                "reasons": list(s.reasons),
                "how_it_reaches_users": " -> ".join(s.path),
                "evidence_id": self.cite_suspect(s),
            }
            for s in self.suspects()
        ]
        if ranking:
            self.incident.ranking = ranking
        return ranking

    def cite_suspect(self, s: Suspect) -> str:
        return self._cite("cause", s.service, f"{s.service} " + "; ".join(s.reasons), score=s.score)

    def inspect(self, service: str) -> dict[str, Any]:
        """State, health, logs and neighbours of one service."""
        t, state = self._loop.telemetry, self._loop.inventory().get(service)
        if state is None and service not in t.services:
            return {"error": f"there is no service called {service}", "services": sorted(t.services)}
        metrics = {}
        for metric in SHOWN:
            now, normal = t.value(service, metric), t.normal(service, metric)
            if now is not None and normal is not None:
                metrics[str(metric)] = {
                    "now": _short(now),
                    "normal": _short(normal),
                    "unusual_by": round(t.score(service, metric), 1),
                }
        report: dict[str, Any] = {
            "service": service,
            "metrics": metrics,
            "metric_units": "shares are 0..1, latency is milliseconds, unusual_by is in normal spreads",
        }
        if t.is_silent(service):
            report["silent"] = "it has stopped reporting"
        if not t.is_familiar(service):
            report["careful"] = "hardly seen in calm times: its normal values are a first impression"
        left = t.seconds_until_full(service)
        if left is not None:
            text = f"memory of {service} will be full in about {left / 60:.0f} min"
            report["forecast"] = {"fact": text, "evidence_id": self._cite("forecast", service, text)}
        graph = t.graph
        if service in graph:
            report["calls"] = {c: self._health(c) for c in graph.callees[service]}
            report["called_by"] = {c: self._health(c) for c in graph.callers[service]}
        patterns = t.log_patterns(service)
        if patterns:
            report["unusual_log_lines"] = [
                {
                    "pattern": p.text,
                    "last_minute": p.recent,
                    "usual_per_minute": round(p.before, 1),
                    "evidence_id": self._cite("log", service, f"{service} logs: {p.text}"),
                }
                for p in patterns
            ]
        if state:
            report["platform"] = {
                "replicas": state.replicas,
                "ready": state.ready,
                "replica_limits": [state.min_replicas, state.max_replicas],
                "revisions_newest_first": [
                    {
                        "id": r.id,
                        "age_seconds": round(self._loop.now - r.created),
                        "can_be_rolled_back": r.reversible,
                    }
                    for r in state.revisions
                ],
                "flags": state.flags,
                "flags_safe_to_flip_in_an_incident": sorted(state.kill_switches),
                "database_connections_per_replica": state.pools,
                "run_by_someone_else": state.external,
            }
        return report

    def _health(self, service: str) -> str:
        t = self._loop.telemetry
        if t.is_silent(service):
            return "not responding"
        failing = max(t.errors_seen_by_callers(service), t.value(service, Metric.ERRORS) or 0.0)
        if failing > 0.02:
            return f"failing {failing:.0%} of requests"
        return "slower than usual" if t.score(service, Metric.LATENCY) > t.cfg.enter else "fine"

    def recent_changes(self, minutes: float = 60) -> list[dict[str, Any]]:
        """Deploys, flags and scaling, newest first."""
        t, i = self._loop.telemetry, self.incident
        return [
            {
                "service": c.service,
                "kind": c.kind.value,
                "what": c.detail,
                "before": c.was,
                "seconds_before_trouble": round(i.onset - c.ts),
                "by": "quaymaster" if c.action else "a person or pipeline",
                "evidence_id": self.cite_change(c),
            }
            for c in reversed(t.recent_changes(self._loop.now - 60 * minutes))
        ][:20]

    def cite_change(self, c: Change) -> str:
        return self._cite("change", c.service, f"{c.service}: {c.detail}", changed_at=c.ts)

    def search_memory(self, query: str, limit: int = 3) -> list[dict[str, Any]]:
        """Runbooks and past incidents that resemble the query."""
        return self._loop.memory.search(query, limit)

    # ------------------------------------------------------------------ deciding

    def propose(self, action: Action, reason: str, evidence: list[str]) -> dict[str, Any]:
        """Ask for an action. The answer says whether it was cleared, held or refused, and why."""
        self.proposed += 1
        proposal = Proposal(incident=self.incident.id, action=action, reason=reason, evidence=evidence)
        record = self._loop.propose(self.agent, proposal)
        return {
            "action_id": record.id,
            "verdict": record.clearance["verdict"],
            "meaning": {
                "cleared": "it is being carried out now and will be undone if it does not help; stop here",
                "held": "a person has been asked to decide; stop here",
                "refused": "it will not happen; consider something else, or escalate",
            }[record.clearance["verdict"]],
            "reasons": [
                {"check": c["name"], "says": c["detail"], **c["data"]}
                for c in record.clearance["checks"]
                if c["verdict"] == record.clearance["verdict"] != "cleared"
            ],
        }

    def escalate(self, summary: str) -> dict[str, Any]:
        """Hand the incident to a person, with what was found."""
        now, summary = self._loop.now, summary[:2000]
        if now < self._not_before:
            self.unsure = True
            self.incident.look_at = self._not_before
            text = f"{self.agent}: {summary} The measurements are still catching up, so it will look again"
            self.incident.log(now, "agent.unsure", text)
            return {
                "status": "too early to give up: most measurements still show the calm before the trouble"
            }
        self._loop.escalate(self.incident, self.agent, summary)
        return {"status": "a person has been asked to take over; stop here"}

    def attempts(self) -> list[ActionRecord]:
        """What has already failed in this incident."""
        hopeless = (State.UNDONE, State.FAILED, State.DENIED)
        records = self._loop.records.values()
        return [r for r in records if r.incident == self.incident.id and r.state in hopeless]

    def tried(self) -> set[Action]:
        """Asking for one of these again would only be refused."""
        return {r.action for r in self.attempts()}

    # ------------------------------------------------------------------ for the playbook

    def raw(self) -> ControlLoop:
        return self._loop


def _short(value: float) -> float:
    return float(f"{value:.3g}")


__all__ = ["Case", "Kind"]
