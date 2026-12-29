"""The control loop: observe, decide what is wrong, ask an agent, check its answer, act, verify.

It is the only writer. Everything that changes state runs here, on one thread, driven by the
timestamps in the telemetry. That is why there are no locks, and why replaying the same telemetry
always gives the same decisions.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from . import gate
from .agent import Agent, AgentFailed, Case
from .agent.playbook import Playbook
from .executor import Executor, VerifyConfig
from .incidents import Incident, IncidentDesk, Phase
from .infra.base import NotLeader, Provider
from .memory import Memory
from .policy import Policy
from .rca.engine import Weights
from .slo import SloConfig, SloTracker
from .store import ActionRecord, State, Store
from .telemetry import DetectorConfig, Telemetry
from .trust import track_record, wilson_lower_bound
from .types import Batch, Clearance, Inventory, Metric, NotAllowed, Proposal, Verdict

log = logging.getLogger(__name__)

Leadership = Callable[[float], int | None]  # now -> epoch, or None while someone else leads


@dataclass(frozen=True, slots=True)
class LoopConfig:
    detector: DetectorConfig = field(default_factory=DetectorConfig)
    slo: SloConfig = field(default_factory=SloConfig)
    verify: VerifyConfig = field(default_factory=VerifyConfig)
    weights: Weights = field(default_factory=Weights)
    horizon: float = 900.0  # act on resources that will run out within this time
    look_after: float = 10.0  # let the symptoms spread before drawing conclusions
    look_again: float = 45.0  # wait this long after an action before asking what else is wrong
    lease_ttl: float = 60.0


class ControlLoop:
    def __init__(
        self,
        provider: Provider,
        store: Store,
        policy: Policy | None = None,
        cfg: LoopConfig | None = None,
        *,
        agent: Agent | None = None,
        memory: Memory | None = None,
        leadership: Leadership | None = None,
        new_id: Callable[[], str] | None = None,
    ) -> None:
        self.provider, self.store = provider, store
        self.policy = policy or Policy()
        self.cfg = cfg or LoopConfig()
        self.telemetry = Telemetry(self.cfg.detector)
        self.slo = SloTracker(self.cfg.slo, self.cfg.detector.interval)
        # Random, never a counter: ids are written onto the things they change, and a counter that
        # starts again after a lost database would make the platform think a new action is an old one.
        self._new_id = new_id or (lambda: uuid.uuid4().hex[:12])
        self.desk = IncidentDesk(
            self.telemetry, self.slo, lambda: f"inc-{self._new_id()}", horizon=self.cfg.horizon
        )
        self.executor = Executor(provider, store, self.desk, self.cfg.verify)
        self.playbook = Playbook()
        self.agent: Agent = agent or self.playbook
        self.memory = memory or Memory()
        holder = self._new_id()
        self._leadership = leadership or (lambda now: store.lease("leader", holder, now, self.cfg.lease_ttl))
        self.epoch: int | None = None
        self.records: dict[str, ActionRecord] = {}
        self.busy: set[str] = set()  # incidents an agent is looking at right now
        self.now = 0.0
        self._load()

    def inventory(self) -> Inventory:
        return self.provider.inventory()

    # ------------------------------------------------------------------ one step

    def tick(self, batch: Batch) -> None:
        """Take in one round of telemetry and do whatever follows from it."""
        self.now = max(self.now, batch.ts)
        self._observe(batch)
        epoch = self._leadership(self.now)
        if epoch is None:
            self.epoch = None  # a standby keeps watching, so it can take over without a cold start
            return
        if self.epoch is None:
            self._load()
        self.epoch = epoch
        opened, _ = self.desk.tick()
        for incident in opened:
            incident.look_at = self.now + self.cfg.look_after
            what = sorted(incident.journeys) or sorted(incident.services)
            self._record(incident, "incident.opened", about=what)
        try:
            for record in [r for r in self.records.values() if r.is_running]:
                self._advance(record, epoch)
        except NotLeader:
            log.warning("a newer leader is active; standing by")
            self.epoch = None
            return
        self._expire_holds()
        self._file_resolved()
        for incident in self.desk.open:
            self._update_phase(incident)
            self.store.save_incident(incident)

    def _record(self, incident: Incident, kind: str, **data: Any) -> None:
        """Save an incident and its audit entry together, or neither."""
        with self.store.transaction():
            self.store.audit(self.now, kind, {"id": incident.id, **data})
            self.store.save_incident(incident)

    def replay(self, batch: Batch) -> None:
        """Take in telemetry from before a restart. Nothing is decided and nothing is done."""
        self.now = max(self.now, batch.ts)
        self._observe(batch)

    def _observe(self, batch: Batch) -> None:
        self.telemetry.apply(batch, frozen=self.desk.frozen(batch.ts))
        values = {(s, m): v for s, m, v in batch.samples}
        for name, state in self.inventory().items():
            if state.entry_share <= 0:
                continue
            load = values.get((name, Metric.LOAD))
            if load is not None:
                failed = values.get((name, Metric.ERRORS), 0.0)
                slow = values.get((name, Metric.SLOW), 0.0)
                self.slo.observe(name, batch.ts, load, failed + (1 - failed) * slow)
            elif self.telemetry.is_silent(name) and not self.telemetry.blind:
                usual = self.telemetry.normal(name, Metric.LOAD) or 1.0
                self.slo.observe(name, batch.ts, usual, 1.0)  # a dead front door fails everyone

    def _load(self) -> None:
        """Take over from whoever led before, or from ourselves before a restart."""
        self.records = {r.id: r for r in self.store.actions()}
        self.desk.incidents = {i.id: i for i in self.store.incidents()}

    def _advance(self, record: ActionRecord, epoch: int) -> None:
        incident = self.desk.incidents[record.incident]
        was = record.state
        self.executor.step(record, incident, self.now, epoch)
        if record.state is was:
            return
        note = f": {record.note}" if record.note else ""
        incident.log(self.now, f"action.{record.state}", f"{record.action}{note}", id=record.id)

    def _update_phase(self, incident: Incident) -> None:
        """Work out where an incident stands from its actions, every time, instead of remembering it.

        An action and its incident are saved one after the other. A crash in between used to leave the
        incident waiting for ever for an action that had already finished.
        """
        mine = [r for r in self.records.values() if r.incident == incident.id]
        if any(r.is_running for r in mine):
            incident.phase = Phase.MITIGATING
        elif any(r.state is State.HELD for r in mine):
            incident.phase = Phase.WAITING
        elif incident.phase in (Phase.MITIGATING, Phase.WAITING):
            last = max(mine, key=lambda r: r.updated)
            if last.state in (State.FAILED, State.DENIED, State.EXPIRED):
                why = {
                    State.FAILED: f"'{last.action}' needs a person: {last.note}",
                    State.DENIED: f"{last.decided_by} said no to '{last.action}'",
                    State.EXPIRED: f"nobody decided about '{last.action}' in time",
                }[last.state]
                self.escalate(incident, "quaymaster", why)
            else:
                # Not before the measurements have caught up, or what was just cured would be cured again.
                interval, lag = self.cfg.detector.interval, self.cfg.detector.lag
                kept = last.state is State.KEPT
                self._look_again(incident, max(self.cfg.look_again, lag) if kept else 4 * interval + lag)

    def _look_again(self, incident: Incident, delay: float) -> None:
        incident.phase = Phase.INVESTIGATING
        incident.look_at = self.now + delay

    def _clear_view(self, incident: Incident) -> float:
        """When the measurements will show the trouble itself, and no longer the calm before it."""
        return incident.opened_at + self.cfg.look_after + self.cfg.detector.lag

    def _expire_holds(self) -> None:
        for r in self.records.values():
            if r.state is State.HELD and self.now - r.created > self.policy.hold_expires:
                self.store.move(r, State.EXPIRED, self.now, note="nobody decided in time")

    def _file_resolved(self) -> None:
        for incident in self.desk.incidents.values():
            if incident.resolved_at != self.now:
                continue
            actions = [r for r in self.records.values() if r.incident == incident.id]
            with self.store.transaction():
                for r in actions:
                    if r.state is State.HELD:  # or someone would later approve a cure for a healthy system
                        note = "the trouble ended before anyone decided"
                        self.store.move(r, State.EXPIRED, self.now, note=note)
                self._record(incident, "incident.resolved", seconds=round(self.now - incident.opened_at))
            self.memory.remember(incident, actions)

    # ------------------------------------------------------------------ agents

    def wanting(self) -> list[Incident]:
        """Incidents that need an agent to look at them now."""
        if self.epoch is None or self.telemetry.blind:
            return []
        recovering = 4 * self.cfg.detector.interval
        return [
            i
            for i in self.desk.open
            if i.phase is Phase.INVESTIGATING
            and i.look_at <= self.now
            and i.id not in self.busy
            and not self.desk.is_calm(i, recovering)  # it is about to close by itself
        ]

    async def investigate(self, incident: Incident) -> None:
        self.busy.add(incident.id)
        try:
            try:
                await self._ask(self.agent, incident)
            except AgentFailed as error:
                incident.log(self.now, "agent.failed", f"{self.agent.name}: {error}; using the playbook")
                if incident.phase is Phase.INVESTIGATING:
                    await self._ask(self.playbook, incident)
        except NotAllowed as reason:  # it was resolved, or leadership moved on, while the agent was thinking
            log.info("investigation of %s ended early: %s", incident.id, reason)
        finally:
            self.busy.discard(incident.id)

    async def _ask(self, agent: Agent, incident: Incident) -> None:
        incident.log(self.now, "agent.started", f"{agent.name} is looking into it")
        case = Case(self, incident, agent.name, not_before=self._clear_view(incident))
        await agent.investigate(case)
        if incident.phase is Phase.INVESTIGATING and not case.unsure:
            waiting = any(r.is_running for r in self.records.values())
            if case.proposed or waiting:
                self._look_again(incident, self.cfg.look_again)
            else:
                self.escalate(incident, agent.name, "the agent finished without a suggestion")

    def case_for(self, incident_id: str, agent: str) -> Case:
        return Case(self, self._open_incident(incident_id), agent)

    def _open_incident(self, incident_id: str) -> Incident:
        incident = self.desk.incidents.get(incident_id)
        if incident is None or not incident.is_open:
            raise NotAllowed(f"there is no open incident {incident_id[:40]}")
        return incident

    # ------------------------------------------------------------------ decisions

    def _clear(self, agent: str, proposal: Proposal, without: str = "") -> Clearance:
        others = [r for r in self.records.values() if r.id != without]
        kind = proposal.action.kind
        situation = gate.Situation(
            now=self.now,
            telemetry=self.telemetry,
            inventory=self.inventory(),
            incident=self.desk.incidents[proposal.incident],
            policy=self.policy,
            others=others,
            agent=agent,
            trust=wilson_lower_bound(*track_record(others, agent, kind)),
        )
        return gate.clear(proposal, situation)

    def propose(self, agent: str, proposal: Proposal) -> ActionRecord:
        """The only way to get anything done. ``agent`` comes from the caller's credentials."""
        if self.epoch is None:
            raise NotAllowed("this instance is on standby")
        incident = self._open_incident(proposal.incident)
        clearance = self._clear(agent, proposal)
        state = {
            Verdict.CLEARED: State.CLEARED,
            Verdict.HELD: State.HELD,
            Verdict.REFUSED: State.REFUSED,
        }[clearance.verdict]
        record = ActionRecord(
            id=f"act-{self._new_id()}",
            incident=incident.id,
            agent=agent,
            action=proposal.action,
            reason=proposal.reason,
            evidence=list(proposal.evidence),
            state=state,
            created=self.now,
            updated=self.now,
            clearance=clearance.as_dict(),
            expect=clearance.expect,
        )
        why = "; ".join(c.detail for c in clearance.blocking)
        text = f"{agent}: {proposal.action}" + (f" ({why})" if why else "")
        incident.log(self.now, f"action.{state}", text, id=record.id)
        with self.store.transaction():  # the action cites evidence that lives in the incident
            self.store.add_action(record)
            self.store.save_incident(incident)
        self.records[record.id] = record
        self._update_phase(incident)
        return record

    def decide(self, action_id: str, person: str, approve: bool) -> ActionRecord:
        """A person answers a held action. ``person`` comes from their credentials."""
        record = self.records.get(action_id)
        if record is None or record.state is not State.HELD:
            raise NotAllowed(f"{action_id} is not waiting for a decision")
        if person == record.agent:
            raise NotAllowed("nobody may approve their own proposal")
        incident = self.desk.incidents[record.incident]
        if not approve:
            self.store.move(record, State.DENIED, self.now, decided_by=person)
            self._update_phase(incident)
            return record
        # Minutes may have passed. Check again, against what is true now: a person can overrule
        # "hold", never "refuse".
        proposal = Proposal(
            incident=incident.id, action=record.action, reason=record.reason, evidence=record.evidence
        )
        clearance = self._clear(record.agent, proposal, without=record.id)
        refused = clearance.verdict is Verdict.REFUSED
        changes: dict[str, Any] = {"clearance": clearance.as_dict(), "expect": clearance.expect}
        shown = {c["name"] for c in record.clearance["checks"] if c["verdict"] != "cleared"}
        new = "; ".join(c.detail for c in clearance.blocking if c.name not in shown)
        if new and not refused:  # a yes covers the reasons that were on the table, and no others
            self.store.ask_again(record, self.now, **changes)
            incident.log(self.now, "action.asked_again", f"{record.action}: {new}", id=record.id)
            raise NotAllowed(f"this came up after you were asked: {new}. Please decide again")
        changes["decided_by"] = person
        if refused:
            changes["note"] = "; ".join(c.detail for c in clearance.blocking)
        self.store.move(record, State.REFUSED if refused else State.CLEARED, self.now, **changes)
        self._update_phase(incident)
        text = f"{person} approved '{record.action}'" + (", but it is no longer safe" if refused else "")
        incident.log(self.now, f"action.{record.state}", text, id=record.id)
        return record

    def escalate(self, incident: Incident, by: str, summary: str) -> None:
        incident.phase = Phase.ESCALATED
        incident.summary = summary
        incident.log(self.now, "escalated", f"{by}: {summary}")
        self._record(incident, "incident.escalated", by=by, summary=summary)
