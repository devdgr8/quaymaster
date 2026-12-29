"""Page people for user pain, not for causes: error-budget burn rate over two windows."""

from __future__ import annotations

import math
from dataclasses import dataclass

from .ds.ring import RingSeries


@dataclass(frozen=True, slots=True)
class SloConfig:
    objective: float = 0.999  # share of requests that must be good
    short: float = 300.0
    long: float = 3600.0
    page_at: float = 14.4  # at this rate a 30-day budget is gone in two days
    calm_below: float = 3.0  # still spending too fast, but that is a ticket, not an emergency

    @property
    def budget(self) -> float:
        return 1.0 - self.objective


class SloTracker:
    """Burn rate = share of bad requests / share allowed to be bad. 1.0 spends the budget exactly.

    Both windows must exceed the threshold, as the Google SRE Workbook recommends. The long one
    ignores a brief blip; the short one clears the alert within minutes of a fix instead of an hour.
    """

    def __init__(self, cfg: SloConfig, interval: float) -> None:
        self.cfg = cfg
        size = int(cfg.long / interval) + 2
        self._size = size
        self._asked: dict[str, RingSeries] = {}
        self._bad: dict[str, RingSeries] = {}

    def observe(self, journey: str, ts: float, rate: float, bad_share: float) -> None:
        asked = self._asked.setdefault(journey, RingSeries(self._size))
        bad = self._bad.setdefault(journey, RingSeries(self._size))
        asked.append(ts, rate)
        bad.append(ts, rate * min(1.0, max(0.0, bad_share)))

    @property
    def journeys(self) -> list[str]:
        return list(self._asked)

    def bad_share(self, journey: str, window: float, now: float) -> float:
        if journey not in self._asked:
            return 0.0
        asked = sum(self._asked[journey].values(now - window + 1e-6, math.inf))
        return sum(self._bad[journey].values(now - window + 1e-6, math.inf)) / asked if asked else 0.0

    def burn(self, journey: str, window: float, now: float) -> float:
        return self.bad_share(journey, window, now) / self.cfg.budget

    def is_calm(self, journey: str, window: float, now: float) -> bool:
        return self.burn(journey, window, now) < self.cfg.calm_below

    def paging(self, now: float) -> dict[str, float]:
        """Journeys that deserve a page right now, with their short-window burn rate."""
        found = {}
        for journey in self._asked:
            short = self.burn(journey, self.cfg.short, now)
            if short >= self.cfg.page_at and self.burn(journey, self.cfg.long, now) >= self.cfg.page_at:
                found[journey] = short
        return found
