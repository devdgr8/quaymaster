"""Once per interval: ask Kubernetes what runs and Prometheus how it is doing, and submit both together.

Pull, not push. If this process is down nothing piles up anywhere, and there is one place that decides
which instant all the numbers belong to.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager

from ..infra.base import ProviderError, Unavailable
from ..infra.kube import KubeProvider
from ..infra.prometheus import Numbers, Prometheus
from ..types import Batch, Call, Change, Metric
from .runtime import Busy, Runtime

log = logging.getLogger(__name__)

Sample = tuple[str, Metric, float]


class Collector:
    def __init__(
        self, runtime: Runtime, provider: KubeProvider, prometheus: Prometheus, *, log_lines: int = 0
    ) -> None:
        self.runtime, self.provider, self.prometheus = runtime, provider, prometheus
        self.interval = runtime.loop.cfg.detector.interval
        self._log_lines = log_lines
        self.down: dict[str, str] = {}  # source -> why it could not be reached
        self._first_news: list[Change] = []

    @asynccontextmanager
    async def first_look(self) -> AsyncIterator[None]:
        """Know the fleet before old telemetry is replayed: only the owners' annotations say which
        traffic is users' traffic, and without that the error budget would start out empty."""
        for _ in range(10):
            picture = await self._try("kubernetes", self.provider.fetch)
            if picture:
                self._first_news = self.provider.install(picture)
                break
            await asyncio.sleep(1)
        yield

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        task = asyncio.create_task(self._run())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _run(self) -> None:
        while True:
            try:
                await self.once(time.time())
            except Exception:
                log.exception("a round of collecting failed")
            await asyncio.sleep(self.interval - time.time() % self.interval)

    async def once(self, at: float) -> None:
        batch = await self.look(at)
        with contextlib.suppress(Busy):  # there will be fresher numbers in a moment
            await self.runtime.submit(batch)

    async def look(self, at: float) -> Batch:
        known_until = self.runtime.loop.telemetry.now
        picture, numbers, lines = await asyncio.gather(
            self._try("kubernetes", self.provider.fetch),
            self._try("prometheus", lambda: self.prometheus.measure(at)),
            asyncio.to_thread(self.provider.read_logs, self.interval, self._log_lines)
            if self._log_lines
            else _nothing(),
        )
        changes, self._first_news = self._first_news, []
        changes += self.provider.install(picture) if picture else []
        samples, calls = samples_from(numbers or {}, self.provider)
        news = [c for c in changes if self._is_news(c, known_until)]
        return Batch(ts=at, samples=samples, calls=calls, changes=news, logs=lines)

    async def _try[T](self, source: str, ask: Callable[[], T]) -> T | None:
        try:
            answer = await asyncio.to_thread(ask)
        except (Unavailable, ProviderError) as error:
            if source not in self.down:
                log.warning("lost %s: %s", source, error)
            self.down[source] = str(error)
            return None
        if self.down.pop(source, None):
            log.warning("%s is back", source)
        return answer

    def _is_news(self, change: Change, known_until: float) -> bool:
        """After a restart, the first look finds again what the replayed log tells already."""
        if change.ts > known_until:
            return True
        since = known_until - 2 * self.interval  # Kubernetes' clock may differ a little, and rounds down
        near = self.runtime.loop.telemetry.recent_changes(since, change.service)
        return change.ts > since and not any(c.kind is change.kind for c in near)


async def _nothing() -> list[tuple[str, str]]:
    return []


def samples_from(numbers: Numbers, provider: KubeProvider) -> tuple[list[Sample], list[Call]]:
    """Turn raw rates into the shares and means the rest of the system thinks in."""

    def of(query: str, service: str, callee: str = "") -> float | None:
        return numbers.get(query, {}).get((service, callee))

    samples: list[Sample] = []
    for (service, _), load in numbers.get("load", {}).items():
        if service in provider.services and not provider.inventory()[service].ready:
            continue  # Kubernetes says that it is gone. What Prometheus still averages is its past.
        samples.append((service, Metric.LOAD, load))
        if load <= 0:
            continue
        samples.append((service, Metric.ERRORS, min(1.0, (of("failed", service) or 0.0) / load)))
        if (seconds := of("seconds", service)) is not None:
            samples.append((service, Metric.LATENCY, 1000 * seconds / load))
        if (in_time := of("in_time", service)) is not None:
            samples.append((service, Metric.SLOW, max(0.0, 1 - in_time / load)))
    use: dict[str, dict[str, float]] = {"cores": {}, "bytes": {}}
    for query, total in use.items():
        for (source, _), value in numbers.get(query, {}).items():
            name = provider.pods.get(source, source)
            total[name] = total.get(name, 0.0) + value
    for name, s in provider.services.items():
        replicas = max(1, provider.inventory()[name].ready)
        for query, metric, resource in (("cores", Metric.CPU, "cpu"), ("bytes", Metric.MEM, "memory")):
            used, limit = use[query].get(name), s.limit(resource)
            if used is not None and limit:
                samples.append((name, metric, used / (limit * replicas)))
        most, used = provider.inventory()[name].max_connections, of("connections", name)
        if most and used is not None:
            samples.append((name, Metric.CONNS, used / most))
        if name in provider.restarts:
            samples.append((name, Metric.RESTARTS, float(provider.restarts[name])))
    calls: list[Call] = []
    for (caller, callee), rate in numbers.get("calls", {}).items():
        if callee and rate > 0:
            calls.append((caller, callee, rate, min(1.0, (of("calls_failed", caller, callee) or 0.0) / rate)))
    return samples, calls
