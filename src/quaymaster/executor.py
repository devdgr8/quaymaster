"""Carrying out a cleared action so that a crash at any point does no harm.

    cleared -> applying -> verifying -> kept
                  |            \\-> undoing -> undone
                  \\-> stale / failed

An action is a saga: do it, prove it helped, otherwise put it back. The intent is written to disk
*before* production is touched, and the provider applies each action id at most once. So after a crash
the new process simply carries on from the recorded state. There is no separate recovery code, which
means there is none to be wrong.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from .incidents import Incident, IncidentDesk
from .infra.base import NotLeader, Provider, ProviderError, Stale, Unavailable
from .store import ActionRecord, State, Store
from .types import Kind

log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class VerifyConfig:
    settle_timeout: float = 180.0  # a rollout that takes longer has gone wrong
    soak: float = 30.0  # how long to watch once the rollout is done
    patience: float = 90.0  # how long to wait for an improvement
    improved: float = 0.5  # keep the change if failures fell to this share of what they were
    harm: float = 0.05  # undo at once if this many more requests fail than before
    give_up: float = 120.0  # how long to keep asking a platform that does not answer


class Executor:
    def __init__(self, provider: Provider, store: Store, desk: IncidentDesk, cfg: VerifyConfig) -> None:
        self.provider, self.store = provider, store
        self.t, self.slo = desk.t, desk.slo
        self.horizon = desk.horizon
        self.cfg = cfg

    def step(self, r: ActionRecord, incident: Incident, now: float, epoch: int) -> None:
        """Move one action forward as far as it can go right now. NotLeader is for the caller."""
        if r.state is State.CLEARED:
            before = {j: self._bad(j, 3 * self.t.cfg.interval) for j in self.slo.journeys}
            self.store.move(r, State.APPLYING, now, before=before)
        if r.state is State.APPLYING:
            self._apply(r, now, epoch)
        elif r.state is State.VERIFYING:
            self._verify(r, incident, now)
        if r.state is State.UNDOING:
            self._undo(r, now, epoch)

    def _apply(self, r: ActionRecord, now: float, epoch: int) -> None:
        try:
            receipt = self.provider.apply(r.id, r.action, epoch=epoch, expect=r.expect)
        except NotLeader:
            raise
        except Stale as error:
            self.store.move(r, State.STALE, now, note=str(error))
        except ProviderError as error:
            self.store.move(r, State.FAILED, now, note=str(error))
        except Unavailable as error:
            if now - r.updated > self.cfg.give_up:
                note = f"the platform is not answering ({error}); the change may or may not be there"
                self.store.move(r, State.FAILED, now, note=note)
        else:
            self.store.move(r, State.VERIFYING, now, receipt=receipt, applied_at=now)

    def _undo(self, r: ActionRecord, now: float, epoch: int) -> None:
        assert r.receipt is not None
        try:
            self.provider.undo(r.id, r.action, r.receipt, epoch=epoch)
        except NotLeader:
            raise
        except (Stale, ProviderError) as error:
            self.store.move(r, State.FAILED, now, note=f"{r.note}; could not be undone: {error}")
        except Unavailable as error:
            if now - r.updated > self.cfg.give_up:
                note = f"{r.note}; could not be undone, the platform is not answering ({error})"
                self.store.move(r, State.FAILED, now, note=note)
        else:
            self.store.move(r, State.UNDONE, now)

    # ------------------------------------------------------------------ did it help?

    def _bad(self, journey: str, window: float) -> float:
        return round(self.slo.bad_share(journey, window, self.t.now), 5)

    def _verify(self, r: ActionRecord, incident: Incident, now: float) -> None:
        assert r.applied_at is not None
        keep, undo = State.KEPT, State.UNDOING
        reach = {r.action.service} | self.t.graph.upstream(r.action.service)
        watched = [j for j in self.slo.journeys if j in reach]
        interval, lag = self.t.cfg.interval, self.t.cfg.lag

        current = self.provider.inventory().get(r.action.service)
        if r.receipt and current and current.version != r.receipt.version:
            note = f"{r.action.service} was changed by someone else while this was being checked"
            return self.store.move(r, State.FAILED, now, note=note)
        if self.t.blind:  # a change is kept only if it can be seen to help
            if now - self.t.last_heard > self.cfg.settle_timeout:
                note = "monitoring went dark, so nobody can tell whether this helped"
                self.store.move(r, undo, now, note=note)
            return None
        if now - r.applied_at <= lag / 2:
            # Most of what these numbers average over was before the change, when the trouble was perhaps
            # still growing. What they show now is therefore what the change is measured against.
            r.before = {j: max(was, self._bad(j, 3 * interval)) for j, was in r.before.items()}
        if r.settled_at is None:
            if self._settled(r.action.service):
                r.settled_at = now
            elif now - r.applied_at > self.cfg.settle_timeout:
                return self.store.move(r, undo, now, note="the change never finished rolling out")
            return None
        waited = now - r.settled_at
        if waited >= lag + 3 * interval:  # from here on they tell about nothing but the change
            for journey in watched:
                was, bad = r.before.get(journey, 0.0), self._bad(journey, 3 * interval)
                if bad > 1.25 * was + self.cfg.harm:
                    note = f"made {journey} worse: {was:.1%} -> {bad:.1%} of requests bad"
                    return self.store.move(r, undo, now, note=note)
        if waited < self.cfg.soak:
            return None
        if not incident.journeys:
            return self._verify_forecast(r, now, waited)

        hurt = [j for j in incident.journeys if j in watched] or list(incident.journeys)
        was = sum(r.before.get(j, 0.0) for j in hurt)
        bad = sum(self._bad(j, self.cfg.soak) for j in hurt)
        done = {"settled_at": r.settled_at}
        if all(self.slo.is_calm(j, self.cfg.soak, self.t.now) for j in hurt):
            return self.store.move(r, keep, now, note="users are fine again", **done)
        if bad <= self.cfg.improved * was:
            note = f"helped: {was / len(hurt):.1%} -> {bad / len(hurt):.1%} of requests bad"
            return self.store.move(r, keep, now, note=note, **done)
        if waited >= self.cfg.patience + lag:
            return self.store.move(r, undo, now, note="did not help", **done)
        return None

    def _verify_forecast(self, r: ActionRecord, now: float, waited: float) -> None:
        """Nobody was hurting yet, so success means the resource is no longer about to run out."""
        if waited < 2 * self.cfg.soak:
            return
        left = self.t.seconds_until_full(r.action.service, since=r.settled_at)
        # A restart cures nothing. The most it can do is buy time, so that is what it is judged by.
        enough = self.horizon / 2 if r.action.kind is Kind.RESTART else self.horizon
        if left is None:
            self.store.move(r, State.KEPT, now, note="memory is no longer climbing")
        elif left > enough:
            note = f"bought {left / 60:.0f} minutes; the leak itself still needs a fix"
            self.store.move(r, State.KEPT, now, note=note)
        elif waited >= self.cfg.patience:
            self.store.move(r, State.UNDOING, now, note="memory keeps climbing")

    def _settled(self, service: str) -> bool:
        try:
            return self.provider.settled(service)
        except (ProviderError, Unavailable):
            return False
