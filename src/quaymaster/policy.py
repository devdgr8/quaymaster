"""What the owners of production allow. Read once from YAML, and never by an agent."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Annotated, Self

import yaml
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .types import Kind, ServiceName

Share = Annotated[float, Field(ge=0, le=1)]
Seconds = Annotated[float, Field(gt=0)]


class Freeze(BaseModel):
    """A period in which a person decides everything, such as a sale."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    start: datetime
    end: datetime
    reason: str

    @model_validator(mode="after")
    def _in_order(self) -> Self:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            raise ValueError("a freeze needs time zones, e.g. 2027-01-14T00:00:00+05:30")
        if self.end <= self.start:
            raise ValueError("a freeze must end after it starts")
        return self


class Policy(BaseModel):
    """Unknown keys are errors: a typo in a safety rule must not silently switch it off."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    # ---- how much may be put at risk
    max_blast_radius: Share = 0.6  # share of user traffic one unattended action may touch
    hands_off: frozenset[ServiceName] = frozenset()  # never touched, whoever asks
    always_ask: frozenset[Kind] = frozenset()  # kinds that always need a person
    freezes: tuple[Freeze, ...] = ()

    # ---- what a sensible action looks like
    max_scale_factor: float = Field(default=3.0, gt=1)
    connection_ceiling: Share = 0.92  # keep the rest of a database's connections for people
    busy_at: Share = 0.65  # CPU above which adding replicas makes sense
    release_lookback: Seconds = 3600  # older releases are not suspects

    # ---- how often
    actions_per_service: int = Field(default=2, ge=1)
    actions_per_incident: int = Field(default=4, ge=1)
    actions_per_window: int = Field(default=10, ge=1)
    window: Seconds = 1800
    hold_expires: Seconds = 900  # an approval request older than this no longer describes reality
    calls_per_incident: int = Field(default=150, ge=10)  # tool calls one agent gets to investigate

    # ---- who
    trusted_agents: frozenset[str] = frozenset()  # may act alone from the first day; nobody unless named
    trust_needed: Share = 0.64  # everyone else earns it: five successes in a row, or nine out of ten

    @classmethod
    def load(cls, path: Path) -> Policy:
        return cls.model_validate(yaml.safe_load(path.read_text()) or {})

    def frozen_because(self, now: float) -> str | None:
        for f in self.freezes:
            if f.start.timestamp() <= now < f.end.timestamp():
                return f.reason
        return None
