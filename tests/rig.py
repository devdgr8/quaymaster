"""A shop, a fault and a control loop, ready to run."""

from __future__ import annotations

import asyncio
import itertools
import random
from collections.abc import Callable
from dataclasses import replace
from typing import Any

from quaymaster.control import ControlLoop, LoopConfig
from quaymaster.infra.base import Provider
from quaymaster.policy import Policy
from quaymaster.sim.averaging import Averaged
from quaymaster.sim.provider import SimProvider
from quaymaster.sim.scenarios import SCENARIOS
from quaymaster.sim.shop import build_shop
from quaymaster.slo import SloConfig
from quaymaster.store import ActionRecord, Store
from quaymaster.telemetry import DetectorConfig
from quaymaster.types import Action, Batch, Kind

CONFIG = LoopConfig(DetectorConfig(interval=5.0), SloConfig(short=60, long=300))


TRUSTING = Policy(trusted_agents=frozenset({"playbook"}))


class Rig:
    def __init__(
        self,
        seed: int = 0,
        *,
        policy: Policy | None = None,
        store: Store | None = None,
        window: float = 0,  # seconds that every measurement averages over, as in Prometheus
        **kw: Any,
    ):
        self.world = build_shop(seed)
        self.lens = Averaged(window) if window else None
        self.config = replace(CONFIG, detector=replace(CONFIG.detector, lag=window))
        self.seed = seed
        self.provider = SimProvider(self.world)
        self.seen: list[Batch] = []
        self.ids = itertools.count(1)
        self.policy = policy or TRUSTING
        self.loop = self.start(store or Store(), **kw)

    def start(self, store: Store, provider: Provider | None = None, **kw: Any) -> ControlLoop:
        """A new process: same world, same database, empty memory. It catches up from the log."""
        kw.setdefault("new_id", lambda: f"{next(self.ids):04d}")
        self.loop = ControlLoop(provider or self.provider, store, self.policy, self.config, **kw)
        for batch in self.seen:
            self.loop.replay(batch)
        return self.loop

    def run(self, ticks: int, until: Callable[[], bool] | None = None) -> bool:
        for _ in range(ticks):
            self.step()
            if until and until():
                return True
        return False

    def step(self) -> None:
        batch = self.world.step()
        if self.lens:
            batch = self.lens(batch)
        self.seen.append(batch)
        self.loop.tick(batch)
        for incident in self.loop.wanting():
            asyncio.run(self.loop.investigate(incident))

    def calm(self) -> Rig:
        self.run(60)
        assert not self.loop.desk.incidents
        return self

    def newborn(self) -> Rig:
        """Half a minute after the installation."""
        self.world.install()
        self.run(6)
        return self

    def break_with(self, scenario: str) -> Rig:
        SCENARIOS[scenario].inject(self.world, random.Random(self.seed))
        return self

    @property
    def records(self) -> list[ActionRecord]:
        return list(self.loop.records.values())


def rollback(service: str) -> Action:
    return Action(kind=Kind.ROLLBACK, service=service)


def restart(service: str) -> Action:
    return Action(kind=Kind.RESTART, service=service)


def scale(service: str, replicas: int) -> Action:
    return Action(kind=Kind.SCALE, service=service, replicas=replicas)


def flip(service: str, flag: str, enabled: bool) -> Action:
    return Action(kind=Kind.SET_FLAG, service=service, flag=flag, enabled=enabled)
