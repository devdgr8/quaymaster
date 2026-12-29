"""A queueing model of a microservice shop that can be broken on purpose, and repaired.

It is not a replay: requests flow down the call graph, saturation causes queueing, failures travel
back up, caches shield databases, connection limits run out, and every action really changes the
state it claims to change. A wrong fix makes things worse here just as it would in production.

It only ever talks to the rest of the system through a telemetry batch and an inventory. Nothing
outside this package can see which fault is active.
"""

from __future__ import annotations

import math
import random
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from ..ds.graph import CallGraph
from ..types import Batch, Change, ChangeKind, Inventory, Metric, Revision, ServiceState

BASE_ERRORS = 0.00004
ROLLOUT_SECONDS = 25.0
BOOT_SECONDS = 20.0
RESTART_SECONDS = 25.0
SIGMA = 0.45  # spread of request latency around its median (log-normal)


@dataclass(frozen=True, slots=True)
class Effect:
    """How a bad version, a flag or an outage changes the service it sits on."""

    errors: float = 0.0  # extra share of failed requests
    slower: float = 1.0  # own latency multiplier
    extra_ms: float = 0.0
    cpu: float = 1.0  # CPU per request multiplier
    leak: float = 0.0  # share of the memory limit lost per minute
    message: str = ""  # what the service logs while this is happening


@dataclass(frozen=True, slots=True)
class Link:
    per_request: float
    critical: bool = True  # False: the caller has a fallback and does not fail with it
    timeout_ms: float = 2000.0
    cached_by: str = ""  # while this service is down, every request takes this path


@dataclass(frozen=True, slots=True)
class Marker:
    """The last action applied, stored on the object it changed (an annotation, in Kubernetes)."""

    action_id: str
    epoch: int
    undo: dict[str, Any]
    generation: int


@dataclass(slots=True)
class Service:
    name: str
    base_ms: float
    cpu_ms: float
    replicas: int
    cores: float = 1.0
    calls: dict[str, Link] = field(default_factory=dict)
    journey_rps: float = 0.0
    importance: float = 0.0
    objective_ms: float = 0.0
    external: bool = False
    stateful: bool = False
    protected: bool = False
    max_replicas: int = 10
    pools: dict[str, int] = field(default_factory=dict)
    max_connections: int | None = None
    flags: dict[str, bool] = field(default_factory=dict)
    kill_switches: frozenset[str] = frozenset()
    reroutes: dict[str, str] = field(default_factory=dict)  # flag -> callee it stops using
    mem_base: float = 0.45
    # ---- changes while running
    revisions: list[Revision] = field(default_factory=list)
    born: dict[str, float] = field(default_factory=dict)  # revision id -> when it was first released
    effects: dict[str, Effect] = field(default_factory=dict)  # revision id -> what it does
    flag_effects: dict[tuple[str, bool], Effect] = field(default_factory=dict)
    outage: Effect | None = None  # belongs to neither a version nor a flag
    down: bool = False
    mem: float = 0.45
    restarts: int = 0
    rollout: tuple[str, float] | None = None  # (previous revision, started at)
    restarting_until: float = 0.0
    killed_until: float = 0.0
    booting: list[tuple[float, int]] = field(default_factory=list)
    generation: int = 1
    marker: Marker | None = None

    @property
    def releases(self) -> list[Revision]:
        """The current one, and those from before it. One that was taken back is no way back."""
        current = self.revisions[0]
        return [r for r in self.revisions if r is current or self.born[r.id] < self.born[current.id]]


@dataclass(slots=True)
class Flows:
    """Everything computed about one tick."""

    ready: dict[str, int]
    mix: dict[str, list[tuple[float, Effect]]]
    offered: dict[str, float]
    served: dict[str, float] = field(default_factory=dict)
    rho: dict[str, float] = field(default_factory=dict)  # demand over capacity; above 1 is overload
    latency: dict[str, float] = field(default_factory=dict)
    errors: dict[str, float] = field(default_factory=dict)
    conns: dict[str, float] = field(default_factory=dict)
    rate: dict[tuple[str, str], float] = field(default_factory=dict)
    lost: dict[tuple[str, str], float] = field(default_factory=dict)  # failures as the caller sees them


class World:
    def __init__(
        self, services: list[Service], *, seed: int = 0, step: float = 5.0, start: float = 1e6
    ) -> None:
        self.services = {s.name: s for s in services}
        self.rng = random.Random(seed)
        self.step_seconds = step
        self.now = start
        self.demand = dict.fromkeys(self.services, 1.0)
        self.link_delay: dict[tuple[str, str], float] = {}
        self.pending: deque[Callable[[], None]] = deque()  # one runs at the start of each step
        self.acting = ""  # id of the action being applied, so its changes can be told apart
        self.bad_requests = 0.0
        self.total_requests = 0.0
        self._changes: list[Change] = []
        self._previous_errors: dict[str, float] = {}
        self._counter = 100
        edges = {(s.name, callee): link.per_request for s in services for callee, link in s.calls.items()}
        groups = CallGraph(edges, nodes=self.services).components()
        self._callees_first = [name for group in groups for name in group]
        self._callers_first = self._callees_first[::-1]
        for s in services:
            s.mem = s.mem_base
            s.revisions = [Revision(self._next_revision(), start - 86400.0 * (i + 1)) for i in range(2)]
            s.born = {r.id: r.created for r in s.revisions}

    def _next_revision(self) -> str:
        self._counter += 1
        return f"v{self._counter}"

    # ------------------------------------------------------------------ things that happen to it

    def install(self) -> None:
        """As if everything had just been installed: each service is on its very first release."""
        for s in self.services.values():
            if not s.external:
                s.revisions = [replace(s.revisions[0], created=self.now)]
                self._note(s.name, ChangeKind.DEPLOY, f"release {s.revisions[0].id}", "")

    def _note(self, service: str, kind: ChangeKind, detail: str, was: str, flag: str | None = None) -> None:
        change = Change(
            ts=self.now, service=service, kind=kind, detail=detail, flag=flag, was=was, action=self.acting
        )
        self._changes.append(change)
        self.services[service].generation += 1

    def deploy(self, name: str, effect: Effect | None = None, *, reversible: bool = True) -> None:
        s = self.services[name]
        revision = Revision(self._next_revision(), self.now, reversible)
        s.rollout = (s.revisions[0].id, self.now)
        s.revisions.insert(0, revision)
        s.born[revision.id] = self.now
        if effect:
            s.effects[revision.id] = effect
        self._note(name, ChangeKind.DEPLOY, f"release {revision.id}", s.rollout[0])

    def rollback(self, name: str, to: str) -> None:
        s = self.services[name]
        target = next(r for r in s.revisions if r.id == to)
        s.rollout = (s.revisions[0].id, self.now)
        s.revisions.remove(target)
        s.revisions.insert(0, replace(target, created=self.now))
        self._note(name, ChangeKind.DEPLOY, f"rollback to {to}", s.rollout[0])

    def set_flag(self, name: str, flag: str, enabled: bool) -> None:
        flags = self.services[name].flags
        was, flags[flag] = flags.get(flag, False), enabled
        self._note(name, ChangeKind.FLAG, f"{flag} turned {_on(enabled)}", _on(was), flag)

    def scale(self, name: str, replicas: int) -> None:
        s = self.services[name]
        self._note(
            name, ChangeKind.SCALE, f"scaling from {s.replicas} to {replicas} replicas", str(s.replicas)
        )
        if replicas > s.replicas:
            s.booting.append((self.now + BOOT_SECONDS, replicas - s.replicas))
        s.replicas = replicas

    def restart(self, name: str) -> None:
        s = self.services[name]
        s.restarting_until = self.now + RESTART_SECONDS
        s.restarts += 1
        s.down = False
        s.generation += 1

    # ------------------------------------------------------------------ physics

    def _ready(self, s: Service) -> int:
        if s.down or self.now < s.killed_until:
            return 0
        s.booting = [(at, n) for at, n in s.booting if at > self.now]
        ready = s.replicas - sum(n for _, n in s.booting)
        if self.now < s.restarting_until:
            ready -= max(1, s.replicas // 4)  # a rolling restart takes a few pods at a time
        return max(0, ready)

    def _mix(self, s: Service) -> list[tuple[float, Effect]]:
        """Active effects and the share of requests each applies to."""
        found = []
        newest = 1.0
        if s.rollout:
            newest = min(1.0, (self.now - s.rollout[1]) / ROLLOUT_SECONDS)
            old = s.effects.get(s.rollout[0])
            if old and newest < 1:
                found.append((1 - newest, old))
            if newest >= 1:
                s.rollout = None
        current = s.effects.get(s.revisions[0].id)
        if current:
            found.append((newest, current))
        for (flag, when), effect in s.flag_effects.items():
            if s.flags.get(flag) is when:
                found.append((1.0, effect))
        if s.outage:
            found.append((1.0, s.outage))
        return found

    def step(self) -> Batch:
        """Advance one tick and report what monitoring would have seen."""
        self.now += self.step_seconds
        if self.pending:
            self.pending.popleft()()
        wave = 1 + 0.08 * math.sin(self.now / 900)
        f = Flows(
            ready={n: self._ready(s) for n, s in self.services.items()},
            mix={n: self._mix(s) for n, s in self.services.items()},
            offered={
                n: s.journey_rps * self.demand[n] * wave * self.rng.gauss(1, 0.02)
                for n, s in self.services.items()
            },
        )
        for name in self._callers_first:
            self._flow_down(f, self.services[name])
        for name in self._callees_first:
            self._flow_back(f, self.services[name])
        for s in self.services.values():
            self._memory(s, sum(w * e.leak for w, e in f.mix[s.name]))
        self._previous_errors = f.errors
        return self._observe(f)

    def _flow_down(self, f: Flows, s: Service) -> None:
        """Requests travel from callers to callees."""
        name = s.name
        cpu_ms = s.cpu_ms * (1 + sum(w * (e.cpu - 1) for w, e in f.mix[name]))
        capacity = math.inf if s.external else f.ready[name] * s.cores * 1000 / cpu_ms
        f.rho[name] = 0.0 if s.external else f.offered[name] / capacity if capacity else math.inf
        f.served[name] = min(f.offered[name], capacity)
        for callee, link in s.calls.items():
            per = link.per_request
            if any(s.flags.get(flag) and to == callee for flag, to in s.reroutes.items()):
                per = 0.0
            if link.cached_by and not f.ready[link.cached_by]:
                per = 1.0
            retries = 1 + 0.5 * min(1.0, self._previous_errors.get(callee, 0.0))
            f.rate[name, callee] = f.served[name] * per * retries
            f.offered[callee] += f.rate[name, callee]

    def _flow_back(self, f: Flows, s: Service) -> None:
        """Latency and failures travel from callees to callers."""
        name = s.name
        busy = min(f.rho[name], 0.98)
        own = s.base_ms * (1 + busy**6 / (1 - busy))
        own *= 1 + sum(w * (e.slower - 1) for w, e in f.mix[name])
        own += sum(w * e.extra_ms for w, e in f.mix[name])
        fail = BASE_ERRORS + sum(w * e.errors for w, e in f.mix[name])
        if not f.ready[name] and not s.external:
            fail = 1.0
        elif f.rho[name] > 1:
            fail += 1 - 1 / f.rho[name]
        if s.max_connections:
            opened = sum(
                f.ready[c.name] * c.pools[name] * (0.6 + 0.4 * min(1.0, f.rho[c.name]))
                for c in self.services.values()
                if name in c.pools
            )
            f.conns[name] = opened / s.max_connections
            if f.conns[name] > 1:
                fail += 1 - 1 / f.conns[name]
        total, success = own, 1 - min(1.0, fail)
        for callee, link in s.calls.items():
            wait = f.latency[callee] + self.link_delay.get((name, callee), 0.0)
            if not f.ready[callee] and not self.services[callee].external:
                wait = 1.0  # connection refused comes back at once
            timed_out = _share_above(link.timeout_ms, wait)
            f.lost[name, callee] = 1 - (1 - f.errors[callee]) * (1 - timed_out)
            calls = f.rate[name, callee] / f.served[name] if f.served[name] else 0.0
            total += calls * min(wait, link.timeout_ms)
            if link.critical:
                success *= 1 - min(1.0, calls) * f.lost[name, callee]
        f.latency[name], f.errors[name] = total, 1 - success

    def _memory(self, s: Service, leak: float) -> None:
        if self.now < max(s.restarting_until, s.killed_until):
            s.mem += (s.mem_base - s.mem) * 0.5
            return
        if s.rollout:  # new pods start with empty heaps
            s.mem += (s.mem_base - s.mem) * 0.3
        s.mem += leak * self.step_seconds / 60
        if s.mem >= 1.0:
            # Replicas share the load, so they leak at the same pace and die within seconds of each
            # other. They come back, and leak again.
            s.killed_until = self.now + RESTART_SECONDS
            s.restarts += s.replicas

    # ------------------------------------------------------------------ what monitoring sees

    def _noisy(self, value: float, spread: float = 0.03, cap: float = math.inf) -> float:
        return min(cap, max(0.0, value * self.rng.gauss(1, spread)))

    def _observe(self, f: Flows) -> Batch:
        noisy = self._noisy
        samples: list[tuple[str, Metric, float]] = []
        logs: list[tuple[str, str]] = []
        for name, s in self.services.items():
            slow = 0.0
            if s.journey_rps:
                slow = _share_above(s.objective_ms, f.latency[name])
                asked = s.journey_rps * self.demand[name] * self.step_seconds
                self.bad_requests += min(1.0, f.errors[name] + (1 - f.errors[name]) * slow) * asked
                self.total_requests += asked
            # A dead process reports nothing. Neither does someone else's service: only our side of
            # the call is visible.
            if s.external or not f.ready[name]:
                continue
            samples += [
                (name, Metric.LOAD, noisy(f.served[name], 0.02)),
                (name, Metric.ERRORS, noisy(f.errors[name], 0.1, 1.0)),
                (name, Metric.LATENCY, noisy(f.latency[name], 0.04)),
                (name, Metric.CPU, noisy(min(1.0, f.rho[name]), 0.04, 1.0)),
                (name, Metric.MEM, noisy(s.mem, 0.01, 1.0)),
                (name, Metric.RESTARTS, float(s.restarts)),
            ]
            if name in f.conns:
                samples.append((name, Metric.CONNS, noisy(min(1.0, f.conns[name]), 0.02, 1.0)))
            if s.journey_rps:
                samples.append((name, Metric.SLOW, noisy(slow, cap=1.0)))
            logs += self._log_lines(name, f)
        calls = [
            (caller, callee, noisy(rate, 0.02), noisy(f.lost[caller, callee], 0.05, 1.0))
            for (caller, callee), rate in f.rate.items()
            if f.ready[caller]
        ]
        changes, self._changes = self._changes, []
        return Batch(ts=self.now, samples=samples, calls=calls, changes=changes, logs=logs)

    def _log_lines(self, name: str, f: Flows) -> list[tuple[str, str]]:
        rng = self.rng
        lines = [f"INFO request done status=200 took={rng.randint(2, 90)}ms id={rng.getrandbits(48):012x}"]
        for weight, effect in f.mix[name]:
            if effect.message and weight > 0.05:
                lines += [
                    effect.message.format(n=rng.randint(1, 9999), id=f"{rng.getrandbits(40):010x}")
                    for _ in range(rng.randint(1, 4))
                ]
        lines += [
            f"ERROR call to {callee} failed after {rng.randint(1, 2000)}ms, giving up"
            for callee in self.services[name].calls
            if f.errors[name] > 0.02 and f.lost[name, callee] > 0.02
        ]
        return [(name, line) for line in lines]

    # ------------------------------------------------------------------ what the platform reports

    def inventory(self) -> Inventory:
        return {
            name: ServiceState(
                name=name,
                replicas=s.replicas,
                ready=self._ready(s),
                version=str(s.generation),
                revisions=tuple(s.releases[:5]),
                entry_share=s.importance,
                external=s.external,
                stateful=s.stateful,
                protected=s.protected,
                max_replicas=s.max_replicas,
                pools=dict(s.pools),
                max_connections=s.max_connections,
                flags=dict(s.flags),
                kill_switches=s.kill_switches,
            )
            for name, s in self.services.items()
        }


def _on(flag: bool) -> str:
    return "on" if flag else "off"


def _share_above(limit: float, mean: float) -> float:
    """Share of requests slower than ``limit`` when latency is log-normal with this mean."""
    if mean <= 0:
        return 0.0
    median = mean / math.exp(SIGMA * SIGMA / 2)
    return 0.5 * math.erfc(math.log(limit / median) / (SIGMA * math.sqrt(2)))
