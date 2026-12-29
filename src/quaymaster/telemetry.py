"""What the system knows about production: metrics with baselines, the call graph, changes, logs."""

from __future__ import annotations

import math
import statistics
from bisect import bisect_left
from collections import deque
from collections.abc import Collection, Iterable
from dataclasses import dataclass

from .ds.graph import CallGraph
from .ds.ring import RingSeries
from .ds.sliding import SlidingQuantile
from .ds.templates import TemplateMiner
from .rca.evidence import RELATIVE_FLOOR, shift
from .types import Batch, Change, ChangeKind, Metric

# Derived per service, because a raw symptom does not say whose fault it is.
OWN_LATENCY = "own_latency"  # latency minus time spent waiting for callees
OWN_ERRORS = "own_errors"  # failures not explained by a failing callee
COST = "cost"  # CPU per request: "is it doing more work each time?", not "is it busier?"
SILENT = "silent"  # it stopped reporting

# The smallest movement worth calling a movement, in the metric's own unit.
FLOORS: dict[str, float] = {
    Metric.LOAD: 1.0,
    Metric.ERRORS: 0.004,
    Metric.LATENCY: 4.0,
    Metric.SLOW: 0.01,
    Metric.CPU: 0.04,
    Metric.MEM: 0.03,
    Metric.RESTARTS: 0.2,
    Metric.CONNS: 0.04,
    OWN_LATENCY: 3.0,
    OWN_ERRORS: 0.004,
    COST: 1e-5,
}
SILENCE_SCORE = 12.0

# A healthy service fails nobody. Everything else has to be watched for a while to know what is normal.
FAILURES = frozenset({Metric.ERRORS, OWN_ERRORS})

# What the platform measures from outside, as opposed to what a service reports itself.
HEARSAY = frozenset({Metric.CPU, Metric.MEM, Metric.RESTARTS})

# Subtracting one noisy reading from another leaves noise. What callees explain is therefore given
# 10% extra, so that a caller is only accused of what clearly is its own.
MARGIN = 1.1


@dataclass(frozen=True, slots=True)
class DetectorConfig:
    interval: float = 15.0  # seconds between samples
    lag: float = 0.0  # seconds that each sample averages over, and by which it lives in the past
    baseline: int = 60  # samples that define "normal"
    guard: int = 6  # newest samples kept out of the baseline, so a fault cannot teach it
    recent: int = 3  # samples whose median is "now"
    warmup: int = 12  # samples of calm it takes to know what is normal; until then, only big moves count
    enter: float = 4.0  # baseline spreads to raise a signal...
    leave: float = 2.0  # ...and to drop it; the gap stops flapping
    persist: int = 2  # consecutive ticks above `enter`
    history: int = 720


@dataclass(frozen=True, slots=True)
class Signal:
    service: str
    metric: str
    score: float  # signed movement in baseline spreads
    normal: float
    now: float
    onset: float  # when the current run of abnormal values began


class Track:
    """One metric of one service: its history, its idea of normal, and whether it is off."""

    __slots__ = (
        "_base",
        "_calm",
        "_cfg",
        "_guard",
        "_hot",
        "_recent",
        "active",
        "metric",
        "onset",
        "ring",
        "score",
        "service",
    )

    def __init__(self, service: str, metric: str, cfg: DetectorConfig) -> None:
        self.service, self.metric, self._cfg = service, metric, cfg
        self.ring = RingSeries(cfg.history)
        self._base = SlidingQuantile(cfg.baseline)
        for _ in range(cfg.warmup if metric in FAILURES else 0):
            self._base.push(0.0)
        self._guard: deque[float] = deque()
        self._recent: deque[float] = deque(maxlen=cfg.recent)
        self._hot = self._calm = 0
        self.score = 0.0
        self.onset = 0.0
        self.active = False

    @property
    def familiar(self) -> bool:
        return len(self._base) >= self._cfg.warmup

    @property
    def normal(self) -> float | None:
        return self._base.median() if len(self._base) else None

    @property
    def now(self) -> float:
        return statistics.median(self._recent) if self._recent else 0.0

    def observe(self, ts: float, value: float, learn: bool) -> None:
        """Record a sample, judge it against the baseline, and maybe let the baseline learn."""
        if not self.ring.append(ts, value):
            return
        self._recent.append(value)
        if len(self._base):
            # The less it has seen, the further a number has to move before that means anything.
            doubt = max(1.0, self._cfg.warmup / len(self._base))
            self.score = shift(
                self._base.median(),
                self._base.iqr(),
                self.now,
                absolute_floor=doubt * FLOORS.get(self.metric, 1e-9),
                relative_floor=doubt * RELATIVE_FLOOR,
            )
            self._update_state(ts)
        # Samples wait in the guard before they join the baseline. During an incident they are
        # thrown away instead, so an outage is never learned as normal, however little else is known.
        self._guard.append(value)
        if len(self._guard) > self._cfg.guard:
            oldest = self._guard.popleft()
            if learn:
                self._base.push(oldest)

    def _update_state(self, ts: float) -> None:
        if abs(self.score) >= self._cfg.enter:
            if self._hot == 0 and not self.active:
                self.onset = ts - (self._cfg.recent // 2) * self._cfg.interval
            self._hot += 1
            self._calm = 0
        elif abs(self.score) < self._cfg.leave:
            self._calm += 1
            self._hot = 0
        if self._hot >= self._cfg.persist:
            self.active = True
        elif self._calm > self._cfg.persist:
            self.active = False

    def slope(self, window: int, since: float = -math.inf) -> tuple[float, float]:
        """Least-squares trend over the last ``window`` samples: (per second, fit quality 0..1)."""
        last = self.ring.last()
        if last is None:
            return 0.0, 0.0
        points = self.ring.points(max(since, last[0] - window * self._cfg.interval), math.inf)
        if len(points) < min(window // 2, 8):
            return 0.0, 0.0
        n = len(points)
        mean_t = sum(t for t, _ in points) / n
        mean_v = sum(v for _, v in points) / n
        var_t = sum((t - mean_t) ** 2 for t, _ in points)
        var_v = sum((v - mean_v) ** 2 for _, v in points)
        cov = sum((t - mean_t) * (v - mean_v) for t, v in points)
        if var_t == 0 or var_v == 0:
            return 0.0, 0.0
        return cov / var_t, cov * cov / (var_t * var_v)


@dataclass(slots=True)
class _Edge:
    rate: float = 0.0
    errors: float = 0.0
    per_request: float = 0.0  # calls made per request the caller serves, learned in calm times
    seen: float = 0.0


@dataclass(frozen=True, slots=True)
class LogPattern:
    service: str
    text: str
    recent: int  # lines in the last minute
    before: float  # lines per minute before that
    first_seen: float


class Telemetry:
    def __init__(self, cfg: DetectorConfig | None = None) -> None:
        self.cfg = cfg or DetectorConfig()
        self.now = 0.0
        self.tracks: dict[tuple[str, str], Track] = {}
        self.edges: dict[tuple[str, str], _Edge] = {}
        self.changes: list[Change] = []
        self._miner = TemplateMiner(limit=2000)
        self._lines: dict[tuple[str, int], RingSeries] = {}
        self._first_seen: dict[tuple[str, int], float] = {}
        self._heard: dict[str, float] = {}  # service -> when it last gave a sign of life
        self._speaks: set[str] = set()  # services that report about themselves
        self._graph: CallGraph | None = None

    # ------------------------------------------------------------------ writing

    def apply(self, batch: Batch, *, frozen: Collection[str] = ()) -> None:
        """Fold one batch in. Services in an open incident are ``frozen``: their baselines stop
        learning, so that "normal" keeps meaning "before the trouble"."""
        self.now = max(self.now, batch.ts)
        for service, metric, value in batch.samples:
            self._track(service, metric).observe(batch.ts, value, service not in frozen)
            # Only what a service says itself is a sign of life. A container that burns CPU, or that
            # Kubernetes keeps restarting, may well be dead to its users.
            if metric not in HEARSAY:
                self._speaks.add(service)
            if metric not in HEARSAY or (service not in self._speaks and metric is not Metric.RESTARTS):
                self._heard[service] = batch.ts
        load = {s: v for s, m, v in batch.samples if m == Metric.LOAD}
        for caller, callee, rate, errors in batch.calls:
            edge = self.edges.get((caller, callee))
            if edge is None:
                edge = self.edges[caller, callee] = _Edge()
                self._graph = None
            edge.rate, edge.errors, edge.seen = rate, errors, batch.ts
            if caller not in frozen and load.get(caller, 0) > 0:
                ratio = rate / load[caller]
                fresh = edge.per_request == 0
                edge.per_request = ratio if fresh else 0.9 * edge.per_request + 0.1 * ratio
                self._graph = None
        if batch.samples:
            self._derive(batch, load, frozen)
        for change in batch.changes:
            at = bisect_left(self.changes, change.ts, key=lambda c: c.ts)
            self.changes.insert(at, change)
        del self.changes[:-500]
        self._apply_logs(batch)

    def _track(self, service: str, metric: str) -> Track:
        track = self.tracks.get((service, metric))
        if track is None:
            track = self.tracks[service, metric] = Track(service, metric, self.cfg)
        return track

    def _derive(self, batch: Batch, load: dict[str, float], frozen: Collection[str]) -> None:
        """Split each symptom into what the service did itself and what it inherited."""
        values = {(s, m): v for s, m, v in batch.samples}
        waits: dict[str, float] = {}
        spared: dict[str, float] = {}  # chance that no callee made this request fail
        for caller, callee, rate, errors in batch.calls:
            served = load.get(caller, 0.0)
            if served <= 0:
                continue
            waits[caller] = waits.get(caller, 0.0) + rate / served * values.get((callee, Metric.LATENCY), 0.0)
            spared[caller] = spared.get(caller, 1.0) * (1.0 - min(1.0, rate / served) * errors)
        for service, rps in load.items():
            learn = service not in frozen
            latency = values.get((service, Metric.LATENCY))
            if latency is not None:
                own = max(0.0, latency - MARGIN * waits.get(service, 0.0))
                self._track(service, OWN_LATENCY).observe(batch.ts, own, learn)
            errors_now = values.get((service, Metric.ERRORS))
            if errors_now is not None:
                own = max(0.0, errors_now - MARGIN * (1.0 - spared.get(service, 1.0)))
                self._track(service, OWN_ERRORS).observe(batch.ts, own, learn)
            cpu = values.get((service, Metric.CPU))
            if cpu is not None and rps > 0:
                self._track(service, COST).observe(batch.ts, cpu / rps, learn)

    def _apply_logs(self, batch: Batch) -> None:
        counts: dict[tuple[str, int], int] = {}
        for service, line in batch.logs:
            template = self._miner.add(line)
            counts[service, template.id] = counts.get((service, template.id), 0) + 1
        for key, count in counts.items():
            if key not in self._lines:
                self._lines[key] = RingSeries(240)
                self._first_seen[key] = batch.ts
            self._lines[key].append(batch.ts, float(count))
        if len(self._lines) > 4000:  # forget the patterns that went quiet longest ago
            stale = sorted(self._lines, key=lambda k: (self._lines[k].last() or (0.0, 0.0))[0])
            for key in stale[:1000]:
                del self._lines[key], self._first_seen[key]

    # ------------------------------------------------------------------ reading

    @property
    def services(self) -> set[str]:
        return set(self._heard) | {n for edge in self.edges for n in edge}

    @property
    def graph(self) -> CallGraph:
        """The call graph as learned in calm times; an outage does not get to redraw the map."""
        if self._graph is None:
            weights = {e: x.per_request or 1.0 for e, x in self.edges.items()}
            self._graph = CallGraph(weights, nodes=self._heard)
        return self._graph

    def value(self, service: str, metric: str) -> float | None:
        track = self.tracks.get((service, metric))
        return track.now if track and not self.is_silent(service) else None

    def normal(self, service: str, metric: str) -> float | None:
        track = self.tracks.get((service, metric))
        return track.normal if track else None

    def score(self, service: str, metric: str) -> float:
        track = self.tracks.get((service, metric))
        return track.score if track else 0.0

    def is_familiar(self, service: str) -> bool:
        """It was seen in calm times for long enough to know what is normal for it."""
        return all(t.familiar for (name, _), t in self.tracks.items() if name == service)

    def is_silent(self, service: str) -> bool:
        """It used to report and has now missed several rounds."""
        heard = self._heard.get(service)
        return heard is not None and self.now - heard > 2.5 * self.cfg.interval

    @property
    def last_heard(self) -> float:
        return max(self._heard.values(), default=0.0)

    @property
    def blind(self) -> bool:
        """Most services went quiet at once. That is monitoring failing, not everything else."""
        quiet = sum(self.is_silent(s) for s in self._heard)
        return not self._heard or quiet > len(self._heard) / 2

    def errors_seen_by_callers(self, service: str) -> float:
        """Failures calling ``service``, from the other end of the wire: a dead service reports none."""
        fresh = [
            edge
            for (_, callee), edge in self.edges.items()
            if callee == service and self.now - edge.seen <= 2.5 * self.cfg.interval
        ]
        rate = sum(e.rate for e in fresh)
        return sum(e.rate * e.errors for e in fresh) / rate if rate else 0.0

    def signals(self, service: str | None = None) -> list[Signal]:
        """Everything currently abnormal, strongest first."""
        found = [
            Signal(t.service, t.metric, t.score, t.normal or 0.0, t.now, t.onset)
            for t in self.tracks.values()
            if t.active and (service is None or t.service == service) and not self.is_silent(t.service)
        ]
        for name, heard in self._heard.items():
            if (service is None or name == service) and self.is_silent(name):
                found.append(Signal(name, SILENT, SILENCE_SCORE, 0.0, 1.0, heard))
        return sorted(found, key=lambda s: -abs(s.score))

    def recent_changes(self, since: float, service: str | None = None) -> list[Change]:
        start = bisect_left(self.changes, since, key=lambda c: c.ts)
        return [c for c in self.changes[start:] if service is None or c.service == service]

    def rolled_back(self, service: str) -> Change | None:
        """The rollback of ours that a service still runs on, if any. The release before it is gone."""
        releases = [c for c in self.changes if c.service == service and c.kind is ChangeKind.DEPLOY]
        last = releases[-1] if releases else None
        return last if last and last.action and not last.action.endswith("/undo") else None

    def seconds_until_full(
        self, service: str, metric: str = Metric.MEM, since: float | None = None
    ) -> float | None:
        """When a steadily rising resource will hit its limit, or None if it is not heading there.

        Without ``since``, a service using less than half is left alone: caches fill up, then stop.
        """
        track = self.tracks.get((service, metric))
        if track is None or self.is_silent(service):
            return None
        if len(track.ring) < self.cfg.guard + self.cfg.warmup:
            return None  # everything uses more and more memory while it starts
        if since is None and track.now < 0.5:
            return None
        slope, quality = track.slope(self.cfg.baseline // 2, -math.inf if since is None else since)
        if slope <= 0 or quality < 0.85:
            return None
        return max(0.0, (1.0 - track.now) / slope)

    def log_patterns(self, service: str, limit: int = 6) -> list[LogPattern]:
        """Patterns that are new or much more frequent than before, most unusual first."""
        minute = max(60.0, 4 * self.cfg.interval)
        found = []
        for (name, template_id), series in self._lines.items():
            text = self._miner.text(template_id) if name == service else None
            if text is None:
                continue
            recent = sum(series.values(self.now - minute, math.inf))
            if not recent:
                continue
            older = sum(series.values(self.now - 11 * minute, self.now - minute)) / 10
            first = self._first_seen[name, template_id]
            found.append(LogPattern(name, text, int(recent), older, first))
        found.sort(key=lambda p: -(p.recent / (p.before + 0.5)))
        return found[:limit]


def strongest(signals: Iterable[Signal]) -> dict[str, Signal]:
    """The single strongest signal of each service."""
    best: dict[str, Signal] = {}
    for signal in signals:
        if signal.service not in best or abs(signal.score) > abs(best[signal.service].score):
            best[signal.service] = signal
    return best
