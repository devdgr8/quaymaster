"""Kill the process at every single point where it touches the disk or production."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from rig import Rig

from quaymaster.infra.base import NotLeader, Receipt, Unavailable
from quaymaster.sim.provider import SimProvider
from quaymaster.sim.shop import build_shop
from quaymaster.store import RUNNING, IllegalMove, State, Store
from quaymaster.types import Action, Kind


class Crash(BaseException):
    """Not an Exception, so no handler in the product can swallow it, just like a power cut."""


class Fuse:
    def __init__(self, blow_at: int) -> None:
        self.passed = 0
        self.blow_at = blow_at

    def __call__(self) -> None:
        self.passed += 1
        if self.passed == self.blow_at:
            raise Crash


class CrashyStore(Store):
    def __init__(self, path: Path, fuse: Fuse) -> None:
        self.fuse = fuse
        super().__init__(path)

    @contextmanager
    def transaction(self) -> Iterator[None]:
        outermost = not self._depth
        with super().transaction():
            yield
            if outermost:
                self.fuse()  # died before the commit: nothing of it may survive
        if outermost:
            self.fuse()  # died right after the commit: all of it must survive


class CrashyProvider(SimProvider):
    fuse: Fuse

    def apply(self, action_id: str, action: Action, **kw: Any) -> Receipt:
        self.fuse()  # the intent is on disk, production is untouched
        receipt = super().apply(action_id, action, **kw)
        self.fuse()  # production has changed and nobody wrote it down
        return receipt

    def undo(self, action_id: str, action: Action, receipt: Receipt, **kw: Any) -> None:
        self.fuse()
        super().undo(action_id, action, receipt, **kw)
        self.fuse()


def play(tmp_path: Path, scenario: str, crash_at: int) -> tuple[Rig, Fuse, int]:
    """Run a whole incident, dying once at the given point and starting again from disk."""
    path = tmp_path / f"{scenario}-{crash_at}.db"
    fuse, crashes = Fuse(0), 0
    rig = Rig(store=CrashyStore(path, fuse), leadership=lambda now: 1)
    provider = CrashyProvider(rig.world)
    provider.fuse = fuse
    rig.provider = rig.loop.provider = rig.loop.executor.provider = provider
    rig.calm().break_with(scenario)
    fuse.passed, fuse.blow_at = 0, crash_at
    for _ in range(100):
        try:
            rig.step()
        except Crash:
            crashes += 1
            rig.loop.store.close()
            rig.start(CrashyStore(path, fuse), leadership=lambda now: 1)
    return rig, fuse, crashes


def assert_production_matches_the_record(rig: Rig) -> None:
    replicas = {n: s.replicas for n, s in build_shop().services.items()}
    kept = [r for r in sorted(rig.records, key=lambda r: r.applied_at or 0) if r.state is State.KEPT]
    for r in kept:
        if r.action.kind is Kind.SCALE:
            replicas[r.action.service] = r.action.replicas or 0
    assert {n: s.replicas for n, s in rig.world.services.items()} == replicas
    bad, total = rig.world.bad_requests, rig.world.total_requests
    rig.run(10)
    assert (rig.world.bad_requests - bad) / (rig.world.total_requests - total) < 0.005


@pytest.mark.parametrize("scenario", ["bad-deploy", "checkout-rush"])
def test_no_crash_point_loses_or_repeats_an_action(tmp_path: Path, scenario: str) -> None:
    _, fuse, _ = play(tmp_path, scenario, 0)
    points = fuse.passed
    assert points > 10
    for point in range(1, points + 1):
        rig, _, crashes = play(tmp_path, scenario, point)
        assert crashes == 1, f"point {point} was never reached"
        ids = [w.split(":")[0] for w in rig.provider.writes]
        assert len(ids) == len(set(ids)), f"point {point}: applied twice: {rig.provider.writes}"
        assert not [r for r in rig.records if r.state in RUNNING], f"point {point}: left hanging"
        assert {r.id for r in rig.records if r.receipt} == {i for i in ids if "/undo" not in i}
        assert all(not i.is_open for i in rig.loop.desk.incidents.values()), f"point {point}: never closed"
        assert_production_matches_the_record(rig)
        audited = [e["data"]["id"] for _, e in rig.loop.store.audit_entries(limit=999) if "act" in e["kind"]]
        assert set(audited) == {r.id for r in rig.records}, f"point {point}: missing from the audit log"


def test_an_undo_survives_every_crash_point(tmp_path: Path) -> None:
    """Same again for an action that does not help and has to be put back."""

    def broken_twice(crash_at: int) -> tuple[Rig, int]:
        fuse = Fuse(0)
        path = tmp_path / f"undo-{crash_at}.db"
        rig = Rig(store=CrashyStore(path, fuse), leadership=lambda now: 1)
        provider = CrashyProvider(rig.world)
        provider.fuse = fuse
        rig.provider = rig.loop.provider = rig.loop.executor.provider = provider
        rig.calm().break_with("bad-deploy")
        # The previous version is just as broken, so rolling back cannot help.
        payments = rig.world.services["payments"]
        payments.effects[payments.revisions[1].id] = payments.effects[payments.revisions[0].id]
        fuse.passed, fuse.blow_at = 0, crash_at
        for _ in range(80):
            try:
                rig.step()
            except Crash:
                rig.loop.store.close()
                rig.start(CrashyStore(path, fuse), leadership=lambda now: 1)
        return rig, fuse.passed

    clean, points = broken_twice(0)
    assert [r.state for r in clean.records if r.receipt] == [State.UNDONE]
    version = clean.world.services["payments"].revisions[0].id
    for point in range(1, points + 1):
        rig, _ = broken_twice(point)
        ids = [w.split(":")[0] for w in rig.provider.writes]
        assert len(ids) == len(set(ids)), f"point {point}: {rig.provider.writes}"
        assert not [r for r in rig.records if r.state in RUNNING], f"point {point}: left hanging"
        assert rig.world.services["payments"].revisions[0].id == version, f"point {point}: not put back"


def test_a_leader_that_wakes_up_late_cannot_act(tmp_path: Path) -> None:
    """A is paused, B takes over and acts, A wakes up still believing it leads."""
    rig = Rig(store=Store(tmp_path / "ha.db"))
    rig.calm().break_with("bad-deploy")
    assert rig.run(20, until=lambda: any(r.state is State.CLEARED for r in rig.records))
    sleeper, record = rig.loop, next(r for r in rig.records if r.state is State.CLEARED)
    old_epoch = sleeper.epoch
    assert old_epoch is not None

    rig.world.now += 120  # longer than the lease
    rig.start(Store(tmp_path / "ha.db"))
    assert rig.run(20, until=lambda: rig.loop.records[record.id].state is State.VERIFYING)
    assert (rig.loop.epoch or 0) > old_epoch
    writes = list(rig.provider.writes)

    with pytest.raises(NotLeader):
        rig.provider.apply("late", record.action, epoch=old_epoch, expect="whatever")
    incident = sleeper.desk.incidents[record.incident]
    with pytest.raises(IllegalMove, match="no longer cleared"):
        sleeper.executor.step(record, incident, rig.world.now, old_epoch)
    assert rig.provider.writes == writes


def test_a_platform_that_answers_only_sometimes(tmp_path: Path) -> None:
    """Every answer may get lost, before or after the change was made. It is still made once."""

    class Flaky(SimProvider):
        calls = 0

        def apply(self, action_id: str, action: Action, **kw: Any) -> Receipt:
            self.calls += 1
            if self.calls % 3 == 1:
                raise Unavailable("timeout, nothing happened")
            receipt = super().apply(action_id, action, **kw)
            if self.calls % 3 == 2:
                raise Unavailable("timeout, but it did happen")
            return receipt

    rig = Rig()
    flaky = Flaky(rig.world)
    rig.provider = rig.loop.provider = rig.loop.executor.provider = flaky
    rig.calm().break_with("bad-deploy").run(80)
    assert [r.state for r in rig.records if r.receipt] == [State.KEPT]
    assert flaky.calls == 3
    assert len(flaky.writes) == 1
