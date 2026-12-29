"""Quaymaster's own health, in Prometheus' text format.

A system that guards production has to be watched itself. ``deploy/`` has the alerts and dashboard
built on these names.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Iterable
from typing import TYPE_CHECKING

from ..ds.ddsketch import DDSketch
from ..incidents import Phase
from ..store import State

if TYPE_CHECKING:
    from .runtime import Runtime

Row = tuple[str, float]


def _summary(sketch: DDSketch) -> Iterable[Row]:
    if sketch.count:
        for q in (0.5, 0.99):
            yield f'{{quantile="{q}"}}', sketch.quantile(q)
    yield "_count", sketch.count


def exposition(runtime: Runtime) -> str:
    loop, stats = runtime.loop, runtime.stats
    phases = Counter(i.phase for i in loop.desk.incidents.values())
    states = Counter(r.state for r in loop.records.values())
    families: list[tuple[str, str, str, Iterable[Row]]] = [
        ("batches_total", "counter", "Rounds of telemetry handled", [("", stats.batches)]),
        ("points_total", "counter", "Measurements handled", [("", stats.points)]),
        ("turned_away_total", "counter", "Batches refused because the queue was full",
         [("", stats.turned_away)]),
        ("errors_total", "counter", "Rounds that could not be handled", [("", stats.errors)]),
        ("backlog", "gauge", "Batches waiting", [("", runtime.backlog)]),
        ("viewers", "gauge", "Open dashboards", [("", runtime.viewers)]),
        ("leader", "gauge", "1 if this instance may act", [("", loop.epoch is not None)]),
        ("blind", "gauge", "1 if telemetry has stopped arriving", [("", loop.telemetry.blind)]),
        ("tick_seconds", "summary", "Time to handle one round", _summary(stats.tick_seconds)),
        ("commit_seconds", "summary", "Time to store one batch durably", _summary(stats.commit_seconds)),
        ("incidents", "gauge", "Incidents by phase", [(f'{{phase="{p}"}}', phases[p]) for p in Phase]),
        ("actions", "gauge", "Proposals by state", [(f'{{state="{s}"}}', states[s]) for s in State]),
        ("audit_entries", "gauge", "Entries in the audit log", [("", len(loop.store.merkle))]),
    ]  # fmt: skip
    if (down := runtime.extra.get("sources_down")) is not None:
        sources = [(f'{{source="{s}"}}', float(s not in down)) for s in ("kubernetes", "prometheus")]
        families.append(("source_up", "gauge", "1 if the last look at this source worked", sources))
    usage = getattr(loop.agent, "usage", None)
    if usage:
        kinds = ("input_tokens", "cached_tokens", "output_tokens")
        used = [(f'{{kind="{k}"}}', float(getattr(usage, k))) for k in kinds]
        families.append(("model_tokens_total", "counter", "Tokens used by the agent", used))
    lines: list[str] = []
    for name, kind, text, rows in families:
        lines += [f"# HELP quaymaster_{name} {text}", f"# TYPE quaymaster_{name} {kind}"]
        lines += [f"quaymaster_{name}{label} {float(value):g}" for label, value in rows]
    return "\n".join(lines) + "\n"
