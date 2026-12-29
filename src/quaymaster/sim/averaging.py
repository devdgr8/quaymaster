"""What a monitoring system makes of the truth: averages over a window, and therefore the recent past.

The simulated shop reports every instant exactly. Prometheus does not: ``rate(...[1m])`` answers for the
whole last minute, so trouble seems to grow slowly even if it came all at once, and to linger after it is
gone. Anything that judges a change by such numbers has to know that, and is tested with this.
"""

from __future__ import annotations

from collections import defaultdict, deque

from ..types import Batch, Metric

SHARES = (Metric.ERRORS, Metric.LATENCY, Metric.SLOW)  # per request, so busy moments weigh more


class Averaged:
    def __init__(self, window: float) -> None:
        self._window = window
        self._kept: deque[Batch] = deque()

    def __call__(self, batch: Batch) -> Batch:
        self._kept.append(batch)
        while self._kept[0].ts <= batch.ts - self._window:
            self._kept.popleft()
        looks = len(self._kept)
        load: defaultdict[str, float] = defaultdict(float)
        total: defaultdict[tuple[str, str], float] = defaultdict(float)
        calls: defaultdict[tuple[str, str], list[float]] = defaultdict(lambda: [0.0, 0.0])
        for past in self._kept:
            seen = {(s, m): v for s, m, v in past.samples}
            for (service, metric), value in seen.items():
                if metric in SHARES:
                    total[service, metric] += value * seen.get((service, Metric.LOAD), 0.0)
                elif metric == Metric.CPU:
                    total[service, metric] += value / looks
                elif metric == Metric.LOAD:
                    load[service] += value
            for caller, callee, rate, failed in past.calls:
                calls[caller, callee][0] += rate
                calls[caller, callee][1] += rate * failed
        gauges = [x for x in batch.samples if x[1] not in (*SHARES, Metric.CPU, Metric.LOAD)]
        rates = [(s, Metric.LOAD, v / looks) for s, v in load.items()]
        shares = [
            (s, m, v / load[s] if m in SHARES and load[s] else v if m not in SHARES else 0.0)
            for (s, m), v in total.items()
        ]
        edges = [(a, b, rate / looks, bad / rate if rate else 0.0) for (a, b), (rate, bad) in calls.items()]
        return Batch.model_construct(
            ts=batch.ts,
            samples=[*gauges, *rates, *shares],
            calls=edges,
            changes=batch.changes,
            logs=batch.logs,
        )
