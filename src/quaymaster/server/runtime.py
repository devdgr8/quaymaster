"""What surrounds the control loop in a running process: durability, back-pressure, agents, viewers.

Everything here runs on one event loop, and the control loop runs on it too. An agent waiting for a
model gives way; a decision, once started, runs to the end undisturbed. That is the whole concurrency
story, and why there is not a single lock. ADR-0004 has the trade-off.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from bisect import bisect_left
from collections import deque
from collections.abc import AsyncGenerator, AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

from ..commitlog import CommitLog, GroupCommit
from ..control import ControlLoop
from ..ds.ddsketch import DDSketch
from ..ds.templates import masked
from ..incidents import Incident
from ..types import Batch
from .view import snapshot

log = logging.getLogger(__name__)


class Busy(Exception):
    """The queue is full. The sender keeps its data and tries again later."""


class Assembler:
    """Joins what several collectors report about the same interval into one batch.

    Causes are found by comparing services with each other at one moment, so half a picture would be
    worse than a slightly late one. An interval is released when data for a later one arrives, or when
    nothing more has come for a moment.
    """

    def __init__(self, interval: float) -> None:
        self._interval = interval
        self._slot = -1  # the interval being put together...
        self._released = -1  # ...and the last one that was given out
        self._parts: list[Batch] = []

    @property
    def pending(self) -> bool:
        return bool(self._parts)

    def add(self, batch: Batch) -> Iterator[Batch]:
        slot = int(batch.ts // self._interval)
        if slot > self._slot:
            yield from self.flush()
            self._slot = slot
        if slot < self._slot or slot <= self._released:
            # Too late to be compared with its peers. A change or a log line is news all the same.
            batch = Batch.model_construct(
                ts=batch.ts, samples=[], calls=[], changes=batch.changes, logs=batch.logs
            )
            if not batch.changes and not batch.logs:
                return
        self._parts.append(batch)

    def flush(self) -> Iterator[Batch]:
        parts, self._parts = self._parts, []
        self._released = self._slot
        if parts:
            yield Batch.model_construct(
                ts=max(p.ts for p in parts),
                samples=[x for p in parts for x in p.samples],
                calls=[x for p in parts for x in p.calls],
                changes=[x for p in parts for x in p.changes],
                logs=[x for p in parts for x in p.logs],
            )


@dataclass(slots=True)
class Stats:
    batches: int = 0
    points: int = 0
    turned_away: int = 0
    errors: int = 0
    errors_in_a_row: int = 0
    tick_seconds: DDSketch = field(default_factory=DDSketch)
    commit_seconds: DDSketch = field(default_factory=DDSketch)


class Runtime:
    def __init__(
        self,
        loop: ControlLoop,
        *,
        commits: CommitLog | None = None,
        queue_limit: int = 256,
        grace: float = 1.0,  # seconds to wait for the rest of an interval
        now: Callable[[], float] = time.time,
    ) -> None:
        self.loop = loop
        self._grace = grace
        self.now = now  # to tell what lies in the future; decisions use the telemetry's own time
        self.clock = time.monotonic  # for rate limits
        self.stats = Stats()
        self.extra: dict[str, Any] = {}  # added to every view, e.g. by the demo
        self.listeners: list[Callable[[ControlLoop], None]] = []  # called after every change of state
        self._commits = commits
        self._group = GroupCommit(commits) if commits else None
        self._queue: asyncio.Queue[Batch] = asyncio.Queue(queue_limit)
        self._assembler = Assembler(loop.cfg.detector.interval)
        self._investigations: set[asyncio.Task[None]] = set()
        self._viewers: set[asyncio.Queue[str]] = set()
        self._consumer: asyncio.Task[None] | None = None
        self._history: deque[list[float]] = deque(maxlen=180)  # time, then one number per journey

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        self._catch_up()
        self._consumer = consumer = asyncio.create_task(self._consume())
        try:
            yield
        finally:
            consumer.cancel()
            for task in self._investigations:
                task.cancel()
            await asyncio.gather(consumer, *self._investigations, return_exceptions=True)
            if self._commits:
                self._commits.close()

    def _catch_up(self) -> None:
        """Rebuild baselines from the log, so that a restart does not mean starting blind."""
        if not self._commits:
            return
        cfg, started = self.loop.cfg.detector, time.perf_counter()
        first, end = self._commits.first_offset, self._commits.next_offset
        if first == end:
            return

        def written(offset: int) -> float:
            return Batch.model_validate_json(next(self._commits.read(offset))[1]).ts  # type: ignore[union-attr]

        # The log may hold days. What is needed is the longest that anything here looks back, and since
        # batches are nearly in order of time, a binary search finds its beginning in a dozen reads.
        baseline = (cfg.baseline + cfg.guard + cfg.recent) * cfg.interval
        need = max(baseline, self.loop.slo.cfg.long, self.loop.policy.release_lookback)
        latest = self.now() + cfg.interval  # if this machine's clock once ran ahead, forget that part
        since = min(written(end - 1), latest) - need - 2 * cfg.interval
        begin = bisect_left(range(first, end), since, key=written) + first
        for _, raw in self._commits.read(begin):
            batch = Batch.model_validate_json(raw)
            for whole in self._assembler.add(batch) if batch.ts <= latest else ():
                self.loop.replay(whole)
        took = time.perf_counter() - started
        log.info("replayed %d of %d batches in %.2f s", end - begin, end - first, took)

    # ------------------------------------------------------------------ in

    async def submit(self, batch: Batch) -> int:
        """Store a batch durably, then queue it. Returns its offset in the log."""
        if self._queue.full():
            self.stats.turned_away += 1
            raise Busy
        if batch.logs:  # what varies from line to line is never needed, and may be personal
            batch = batch.model_copy(update={"logs": [(s, masked(line)) for s, line in batch.logs]})
        offset = -1
        if self._group:
            started = time.perf_counter()
            offset = await self._group.append([batch.model_dump_json().encode()])
            self.stats.commit_seconds.add(time.perf_counter() - started)
        await self._queue.put(batch)
        return offset

    async def _consume(self) -> None:
        patience = 2 * self.loop.cfg.detector.interval
        while True:
            pending = self._assembler.pending
            try:
                batch = await asyncio.wait_for(self._queue.get(), self._grace if pending else patience)
                ready = list(self._assembler.add(batch))
            except TimeoutError:
                # If nothing has arrived for long, time passes all the same: actions being verified must
                # not hang, and the gate has to know that it can no longer see.
                ready = list(self._assembler.flush()) if pending else [Batch(ts=self.now())]
            for whole in ready:
                self.step(whole)

    def step(self, batch: Batch) -> None:
        started = time.perf_counter()
        try:
            self.loop.tick(batch)
            for incident in self.loop.wanting():
                self._investigate(incident)
        except Exception:
            # One bad batch must not stop the watch. Repeated failures show up in /readyz.
            log.exception("a round of telemetry could not be handled")
            self.stats.errors += 1
            self.stats.errors_in_a_row += 1
        else:
            self.stats.errors_in_a_row = 0
        self.stats.batches += 1
        self.stats.points += batch.cost
        self.stats.tick_seconds.add(time.perf_counter() - started)
        slo, now, recent = self.loop.slo, self.loop.now, 3 * self.loop.cfg.detector.interval
        self._history.append([now, *(round(slo.bad_share(j, recent, now), 5) for j in slo.journeys)])
        self.publish()

    def _investigate(self, incident: Incident) -> None:
        self.loop.busy.add(incident.id)
        task = asyncio.create_task(self.loop.investigate(incident))
        self._investigations.add(task)
        task.add_done_callback(self._finished)

    def _finished(self, task: asyncio.Task[None]) -> None:
        self._investigations.discard(task)
        if not task.cancelled() and (error := task.exception()):
            log.error("an investigation crashed", exc_info=error)
        self.publish()

    # ------------------------------------------------------------------ out

    def view(self) -> dict[str, Any]:
        return {**snapshot(self.loop), **self.extra}

    def publish(self) -> None:
        for listener in self.listeners:
            listener(self.loop)
        if not self._viewers:
            return
        frame = _pack(self.view())  # packed once, however many are watching
        for queue in self._viewers:
            if queue.full():
                queue.get_nowait()  # a slow viewer skips frames; it never holds up anyone or grows
            queue.put_nowait(frame)

    async def watch(self) -> AsyncGenerator[str]:
        queue: asyncio.Queue[str] = asyncio.Queue(1)
        self._viewers.add(queue)
        try:
            yield _pack({**self.view(), "history": list(self._history)})
            while True:
                yield await queue.get()
        finally:
            self._viewers.discard(queue)

    def problem(self) -> str:
        """Why this instance should get no traffic, or nothing."""
        if self._consumer is None or self._consumer.done():
            return "not started"
        if self._commits and self._commits.failed:
            return "the telemetry log cannot be written"
        if self.stats.errors_in_a_row >= 3:
            return "telemetry cannot be handled"
        return ""

    def replace_loop(self, loop: ControlLoop) -> None:
        """Start over with a different world. Only the demo does this."""
        for task in self._investigations:
            task.cancel()
        self.loop = loop
        self._history.clear()
        self.publish()

    @property
    def viewers(self) -> int:
        return len(self._viewers)

    @property
    def backlog(self) -> int:
        return self._queue.qsize()


def _pack(frame: dict[str, Any]) -> str:
    return json.dumps(frame, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
