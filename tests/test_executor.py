"""Judging a change by numbers that live in the past, as those of any real monitoring system do."""

from __future__ import annotations

from collections.abc import Callable

import pytest

from quaymaster.executor import Executor, VerifyConfig
from quaymaster.incidents import Incident, IncidentDesk
from quaymaster.infra.base import Receipt
from quaymaster.sim.averaging import Averaged
from quaymaster.slo import SloConfig, SloTracker
from quaymaster.store import ActionRecord, State, Store
from quaymaster.telemetry import DetectorConfig, Telemetry
from quaymaster.types import Action, Batch, Inventory, Kind, Metric

STEP, WINDOW, ROLLOUT = 5.0, 30.0, 15.0


class Platform:
    """One service, whose rollouts take a while."""

    def __init__(self) -> None:
        self.now = 0.0
        self.changed: list[float] = []

    def inventory(self) -> Inventory:
        return {}

    def apply(self, action_id: str, action: Action, *, epoch: int, expect: str) -> Receipt:
        self.changed.append(self.now)
        return Receipt("2")

    def undo(self, action_id: str, action: Action, receipt: Receipt, *, epoch: int) -> None:
        self.changed.append(self.now)

    def settled(self, service: str) -> bool:
        return self.now - self.changed[-1] >= ROLLOUT


def judge(failing: Callable[[float], float], *, lag: float = WINDOW) -> tuple[ActionRecord, float]:
    """Change something 20 s after trouble began. ``failing`` says what share of requests really fails, by
    the time since the change. Returns the verdict, and when it was reached."""
    t = Telemetry(DetectorConfig(interval=STEP, lag=lag))
    slo = SloTracker(SloConfig(short=60, long=300), STEP)
    platform, store, lens = Platform(), Store(), Averaged(WINDOW)
    executor = Executor(platform, store, IncidentDesk(t, slo, lambda: "i"), VerifyConfig())
    incident = Incident("i", 600, 590, "burn", journeys={"web": 100.0}, services={"web"})
    record = ActionRecord(
        id="a", incident="i", agent="playbook", action=Action(kind=Kind.ROLLBACK, service="web"), reason="",
        evidence=[], state=State.CLEARED, created=610, clearance={"checks": []},
    )  # fmt: skip
    store.add_action(record)
    for tick in range(1, 250):
        now = platform.now = tick * STEP
        bad = failing(now - 610)
        truth = Batch(ts=now, samples=[("web", Metric.LOAD, 100.0), ("web", Metric.ERRORS, bad)])
        seen = lens(truth)
        t.apply(seen)
        slo.observe("web", now, 100.0, next(v for _, m, v in seen.samples if m == Metric.ERRORS))
        if now >= 610:
            executor.step(record, incident, now, 1)
            if record.is_final:
                return record, now - 610
    raise AssertionError("no verdict")


def fixed_by_the_rollout(since: float) -> float:
    """The release is bad for everyone from -20 s on, until its rollback is through."""
    return 0.9 if -20 <= since < ROLLOUT else 0.0


def test_a_good_fix_is_not_blamed_for_trouble_that_was_still_growing() -> None:
    """Happened on a real cluster: the averages went on rising after the right rollback, 60% to 89%, and
    it was undone."""
    record, after = judge(fixed_by_the_rollout)
    assert record.state is State.KEPT, record.note
    assert after <= 60
    assert record.before["web"] > 0.75  # not the 45% that the averages had reached by then


def test_half_a_fix_is_measured_against_the_real_trouble() -> None:
    record, _ = judge(lambda since: 0.9 if -20 <= since < ROLLOUT else 0.35 if since >= ROLLOUT else 0.0)
    assert record.state is State.KEPT, record.note
    assert record.note.startswith("helped")


@pytest.mark.parametrize("lag", [0.0, WINDOW])
def test_a_change_that_makes_it_worse_is_undone_soon(lag: float) -> None:
    record, after = judge(lambda since: 0.05 if since < 0 else 0.6, lag=lag)
    assert (record.state, record.note[:14]) == (State.UNDONE, "made web worse")
    assert after <= ROLLOUT + lag + 4 * STEP


def test_a_change_that_does_nothing_is_undone_when_patience_runs_out() -> None:
    record, after = judge(lambda since: 0.3 if since >= -20 else 0.0)
    assert (record.state, record.note) == (State.UNDONE, "did not help")
    assert after <= ROLLOUT + 90 + WINDOW + 2 * STEP
