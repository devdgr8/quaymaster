"""The built-in agent: what an experienced on-call engineer tries first, written as rules.

It needs no model, no network and no key, answers in milliseconds, and is what the system falls back
to when Claude is slow, unreachable or over budget. It gets no special treatment from the gate.
"""

from __future__ import annotations

import math
from collections.abc import Iterator

from ..rca.engine import SCARCE, Suspect
from ..telemetry import OWN_ERRORS
from ..types import Action, ChangeKind, Kind, Metric
from .case import Case

COMFORTABLE = 0.6  # CPU share to aim for when adding replicas

Option = tuple[Action, str, list[str]]


class Playbook:
    name = "playbook"

    async def investigate(self, case: Case) -> None:
        case.rank_causes()  # puts the ranking on record
        suspects = case.suspects()[:3]
        for suspect in suspects:
            for action, reason, evidence in self._options(case, suspect):
                if action in case.tried():
                    continue
                answer = case.propose(action, reason, evidence)
                if answer["verdict"] != "refused":
                    return
                if any(r.get("wait") for r in answer["reasons"]):
                    return  # something else is in progress; the loop will ask again
                most = next((r["most"] for r in answer["reasons"] if "most" in r), None)
                if action.kind is Kind.SCALE and most and self._replicas(case, action.service) < most:
                    smaller = action.model_copy(update={"replicas": most})
                    why = f"{reason}, as far as the database allows"
                    if smaller in case.tried():
                        continue
                    if case.propose(smaller, why, evidence)["verdict"] != "refused":
                        return
        case.escalate(_summary(case, suspects))

    @staticmethod
    def _replicas(case: Case, service: str) -> int:
        return case.raw().inventory()[service].replicas

    def _options(self, case: Case, s: Suspect) -> Iterator[Option]:
        loop, t = case.raw(), case.raw().telemetry
        inventory = loop.inventory()
        state = inventory.get(s.service)
        cited = [case.cite_suspect(s)]
        if state is None or state.external:
            # We cannot fix someone else's service, but we may be able to stop depending on it.
            for caller in t.graph.callers.get(s.service, ()):
                ours = inventory.get(caller)
                switches = sorted(ours.kill_switches) if ours else []
                switches.sort(key=lambda f: s.service not in f)
                for flag in switches:
                    if ours and not ours.flags.get(flag, True):
                        action = Action(kind=Kind.SET_FLAG, service=caller, flag=flag, enabled=True)
                        yield action, f"{s.service} is failing and {caller} has a way round it", cited
            return

        change = s.change
        if change and change.kind is ChangeKind.FLAG and change.flag:
            action = Action(
                kind=Kind.SET_FLAG, service=s.service, flag=change.flag, enabled=change.was == "on"
            )
            yield action, f"trouble began right after {change.detail}", [*cited, case.cite_change(change)]
        innocent = "nothing was released"
        if change and change.kind is ChangeKind.DEPLOY:
            action = Action(kind=Kind.ROLLBACK, service=s.service)
            if len(state.revisions) < 2:
                innocent = "there is no earlier release"
            elif action in case.tried():
                innocent = "going back did not help"
            else:
                yield action, f"trouble began right after {change.detail}", [*cited, case.cite_change(change)]
                if not t.is_silent(s.service):
                    return  # restarting or scaling a broken release only hides it
        if t.is_silent(s.service):
            yield Action(kind=Kind.RESTART, service=s.service), "it has stopped responding", cited
            return
        if (t.value(s.service, Metric.CONNS) or 0.0) >= SCARCE[Metric.CONNS]:
            yield from self._give_back_connections(case, s.service, cited)
        memory = t.value(s.service, Metric.MEM) or 0.0
        if memory > 0.85 or t.seconds_until_full(s.service) is not None:
            yield Action(kind=Kind.RESTART, service=s.service), "it is running out of memory", cited
        cpu = t.value(s.service, Metric.CPU) or 0.0
        if cpu >= SCARCE[Metric.CPU]:
            # Requests it turned away are demand too, so 100% busy and failing half means 200%.
            demand = cpu / max(0.1, 1.0 - (t.value(s.service, OWN_ERRORS) or 0.0))
            wanted = math.ceil(state.replicas * demand / COMFORTABLE)
            wanted = min(max(wanted, state.replicas + 1), state.max_replicas)
            if wanted > state.replicas:
                action = Action(kind=Kind.SCALE, service=s.service, replicas=wanted)
                yield action, f"it is at {cpu:.0%} of its CPU and {innocent}", cited

    @staticmethod
    def _give_back_connections(case: Case, datastore: str, cited: list[str]) -> Iterator[Option]:
        """A database is out of connections: find who was just scaled up and undo that."""
        loop = case.raw()
        since = case.incident.onset - loop.policy.release_lookback
        for change in reversed(loop.telemetry.recent_changes(since)):
            state = loop.inventory().get(change.service)
            if change.kind is not ChangeKind.SCALE or change.action or state is None:
                continue
            if datastore in state.pools and change.was.isdigit() and int(change.was) < state.replicas:
                action = Action(kind=Kind.SCALE, service=change.service, replicas=int(change.was))
                reason = f"its new replicas took the last connections of {datastore}"
                yield action, reason, [*cited, case.cite_change(change)]


def _summary(case: Case, suspects: list[Suspect]) -> str:
    """What the person who takes over needs first: what was tried, then where to look."""
    tried = [
        f"{r.action} ({r.state}: {r.note})" if r.note else f"{r.action} ({r.state})" for r in case.attempts()
    ]
    text = f"Already tried: {', '.join(tried)}. " if tried else ""
    if suspects:
        first = suspects[0]
        text += f"Most likely {first.service}: {'; '.join(first.reasons)}. "
        text += "Nothing else I am allowed to do fits." if tried else "No action I am allowed to take fits."
    else:
        text += "No service shows trouble of its own. Look at what they share, such as the network."
    if len(suspects) > 1:
        text += f" Also look at {', '.join(s.service for s in suspects[1:])}."
    strangers = [s for s in sorted(case.incident.services) if not case.raw().telemetry.is_familiar(s)]
    if strangers:
        names = ", ".join(strangers[:3]) + (f" and {len(strangers) - 3} more" if len(strangers) > 3 else "")
        text += f" I have hardly seen {names} in calm times, so I may be wrong about what is normal there."
    return text
