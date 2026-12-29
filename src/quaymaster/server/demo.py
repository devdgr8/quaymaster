"""A shop to break: the simulator, driven live, with a button for every fault."""

from __future__ import annotations

import asyncio
import random
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI, HTTPException

from ..agent import Agent
from ..agent.playbook import Playbook
from ..control import ControlLoop, LoopConfig
from ..sim.provider import SimProvider
from ..sim.reckless import Reckless
from ..sim.scenarios import SCENARIOS
from ..sim.shop import build_shop
from ..sim.world import World
from ..slo import SloConfig
from ..store import Store
from ..telemetry import DetectorConfig
from .runtime import Runtime

INTERVAL = 5.0
# Short windows, so that a visitor sees an incident end and not only begin. Real deployments use the
# usual five minutes and one hour.
CONFIG = LoopConfig(DetectorConfig(interval=INTERVAL), SloConfig(short=60, long=300))
Build = Callable[[SimProvider, Store, LoopConfig], ControlLoop]


class Demo:
    def __init__(
        self, build: Build, *, speed: float = 10.0, seed: int = 7, agent: Agent | None = None
    ) -> None:
        self._build = build
        self._seed = seed
        self._random = random.Random(seed)
        self.speed = speed
        self.active: list[str] = []
        self.agents: dict[str, Agent] = {"playbook": Playbook(), "reckless": Reckless(seed)}
        if agent:
            self.agents[agent.name] = agent
        self.agent = agent.name if agent else "playbook"
        self.ask_first = False
        self.world: World
        self.runtime = Runtime(self._fresh(time.time()))
        self._show()

    def _fresh(self, start: float) -> ControlLoop:
        """A healthy shop that has been watched for a while already."""
        self.world = build_shop(self._seed, step=INTERVAL, start=start)
        loop = self._build(SimProvider(self.world), Store(), CONFIG)
        for _ in range(60):
            loop.replay(self.world.step())
        self._crew(loop)
        return loop

    def _crew(self, loop: ControlLoop) -> None:
        """Who investigates, and whether they may act without a person."""
        loop.agent = self.agents[self.agent]
        trusted = frozenset() if self.ask_first else frozenset(self.agents)
        loop.policy = loop.policy.model_copy(update={"trusted_agents": trusted})

    def _show(self) -> None:
        self.runtime.extra["demo"] = {
            "speed": self.speed,
            "agents": list(self.agents),
            "agent": self.agent,
            "ask_first": self.ask_first,
            "active": self.active,
            "faults": [{"name": s.name, "title": s.title, "story": s.story} for s in SCENARIOS.values()],
        }

    def break_with(self, name: str) -> None:
        SCENARIOS[name].inject(self.world, self._random)
        self.active.append(name)
        self._show()

    def reset(self) -> None:
        self.active = []
        self.runtime.replace_loop(self._fresh(self.world.now + INTERVAL))
        self._show()

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        task = asyncio.create_task(self._sail())
        try:
            yield
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    async def _sail(self) -> None:
        while True:
            self.runtime.step(self.world.step())
            waited = 0.0
            while waited < INTERVAL:
                await asyncio.sleep(0.05)
                # While an agent is thinking, time passes at its normal speed. A model that takes half
                # a minute should not find five simulated minutes gone.
                waited += 0.05 * (1.0 if self.runtime.loop.busy else self.speed)

    def add_routes(self, app: FastAPI, person: Any) -> None:
        @app.post("/v1/demo/break/{name}", dependencies=[person])
        async def break_it(name: str) -> dict[str, str]:
            if name not in SCENARIOS:
                raise HTTPException(404, f"no such fault; there are {', '.join(SCENARIOS)}")
            self.break_with(name)
            return {"story": SCENARIOS[name].story}

        @app.post("/v1/demo/reset", dependencies=[person])
        async def reset() -> dict[str, bool]:
            self.reset()
            return {"ok": True}

        @app.post("/v1/demo/agent/{name}", dependencies=[person])
        async def set_agent(name: str) -> dict[str, str]:
            if name not in self.agents:
                raise HTTPException(404, f"no such agent; there are {', '.join(self.agents)}")
            self.agent = name
            self._crew(self.runtime.loop)
            self._show()
            return {"agent": name}

        @app.post("/v1/demo/ask-first/{on}", dependencies=[person])
        async def set_ask_first(on: bool) -> dict[str, bool]:
            self.ask_first = on
            self._crew(self.runtime.loop)
            self._show()
            return {"ask_first": on}

        @app.post("/v1/demo/speed/{factor}", dependencies=[person])
        async def set_speed(factor: float) -> dict[str, float]:
            self.speed = min(60.0, max(1.0, factor))
            self._show()
            return {"speed": self.speed}
