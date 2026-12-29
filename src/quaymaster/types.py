"""The vocabulary of the system.

Anything an agent or a client can send is a strict pydantic model that forbids unknown fields.
Anything created inside is a plain dataclass.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from enum import IntEnum, StrEnum
from typing import Annotated, Any, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator


class NotAllowed(Exception):
    """The request makes no sense in the current state."""


# Kubernetes' own rule for names. It also shuts out shell metacharacters, path traversal and
# look-alike Unicode letters before any of them reach the rest of the system.
ServiceName = Annotated[str, Field(pattern=r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")]
FlagName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_.-]{0,62}$")]
Number = Annotated[float, Field(allow_inf_nan=False)]
Call = tuple[ServiceName, ServiceName, Number, Number]


class Metric(StrEnum):
    LOAD = "load"  # requests per second
    ERRORS = "errors"  # share of requests that failed, 0..1
    LATENCY = "latency"  # mean milliseconds; means add up along a call chain, percentiles do not
    SLOW = "slow"  # share of requests over the latency objective, 0..1; user-facing services only
    CPU = "cpu"  # share of the CPU limit in use
    MEM = "mem"  # share of the memory limit in use
    RESTARTS = "restarts"  # container restarts so far
    CONNS = "conns"  # share of the connection limit in use; datastores only


# --------------------------------------------------------------------------- telemetry in


class ChangeKind(StrEnum):
    DEPLOY = "deploy"
    FLAG = "flag"
    SCALE = "scale"


class Change(BaseModel):
    """Something a person or a pipeline did to production."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    ts: float
    service: ServiceName
    kind: ChangeKind
    detail: str = Field(default="", max_length=300)
    flag: FlagName | None = None
    was: str = Field(default="", max_length=100)  # the old revision, "on"/"off" or replica count
    action: str = Field(default="", max_length=60)  # set when Quaymaster itself made the change


class Batch(BaseModel):
    """Everything observed at one instant, usually one scrape."""

    model_config = ConfigDict(extra="forbid")

    ts: float = Field(gt=0, allow_inf_nan=False)
    samples: list[tuple[ServiceName, Metric, Number]] = Field(default_factory=list, max_length=20_000)
    # caller, callee, requests per second, share that failed as the CALLER saw it
    calls: list[Call] = Field(default_factory=list, max_length=20_000)
    changes: list[Change] = Field(default_factory=list, max_length=500)
    logs: list[tuple[ServiceName, Annotated[str, Field(max_length=2000)]]] = Field(
        default_factory=list, max_length=20_000
    )

    @property
    def cost(self) -> int:
        """What rate limits count."""
        return max(1, len(self.samples) + len(self.calls) + len(self.logs) + len(self.changes))


# --------------------------------------------------------------------------- actions


class Kind(StrEnum):
    """The whole list of things that can be done to production through Quaymaster.

    It is closed on purpose. There is no "run a command" and no "delete": what cannot be expressed
    cannot be asked for, however persuasive the request.
    """

    ROLLBACK = "rollback"
    SCALE = "scale"
    RESTART = "restart"
    SET_FLAG = "set_flag"


class Action(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    kind: Kind
    service: ServiceName
    replicas: int | None = Field(default=None, ge=0, le=10_000)
    flag: FlagName | None = None
    enabled: bool | None = None

    @model_validator(mode="after")
    def _exactly_the_right_arguments(self) -> Self:
        wanted = {
            Kind.SCALE: {"replicas"},
            Kind.SET_FLAG: {"flag", "enabled"},
        }.get(self.kind, set())
        given = {k for k in ("replicas", "flag", "enabled") if getattr(self, k) is not None}
        if given != wanted:
            raise ValueError(f"{self.kind} takes {sorted(wanted) or 'no arguments'}, got {sorted(given)}")
        return self

    def __str__(self) -> str:
        match self.kind:
            case Kind.SCALE:
                return f"scale {self.service} to {self.replicas}"
            case Kind.SET_FLAG:
                return f"turn {'on' if self.enabled else 'off'} {self.flag} in {self.service}"
            case Kind.ROLLBACK:
                return f"roll back {self.service}"
            case Kind.RESTART:
                return f"restart {self.service}"


class Proposal(BaseModel):
    """What an agent asks for. It does not contain the agent's name: that comes from its token."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    incident: str = Field(max_length=40)
    action: Action
    reason: str = Field(max_length=2000)
    evidence: list[Annotated[str, Field(pattern=r"^E[0-9]{1,6}$")]] = Field(
        default_factory=list, max_length=20
    )


class Verdict(IntEnum):
    """Ordered from permissive to strict. Verdicts combine with max(), so a check can only ever make
    the outcome stricter, never looser."""

    CLEARED = 0
    HELD = 1  # a person decides
    REFUSED = 2


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    verdict: Verdict
    detail: str
    data: dict[str, Any] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {**asdict(self), "verdict": self.verdict.name.lower()}


@dataclass(frozen=True, slots=True)
class Clearance:
    verdict: Verdict
    checks: tuple[Check, ...]
    action: Action
    agent: str
    incident: str
    issued_at: float
    expect: str  # version of the target when it was checked; acting on any other version is refused

    @property
    def blocking(self) -> list[Check]:
        return [c for c in self.checks if c.verdict is self.verdict] if self.verdict else []

    def as_dict(self) -> dict[str, Any]:
        return {
            "verdict": self.verdict.name.lower(),
            "checks": [c.as_dict() for c in self.checks],
            "action": self.action.model_dump(mode="json", exclude_none=True),
            "summary": str(self.action),
            "agent": self.agent,
            "incident": self.incident,
        }


# --------------------------------------------------------------------------- what is running


@dataclass(frozen=True, slots=True)
class Revision:
    id: str
    created: float
    reversible: bool = True  # False once it ran a database migration the old code cannot read


@dataclass(frozen=True, slots=True)
class ServiceState:
    """One service as the platform reports it right now."""

    name: str
    replicas: int
    ready: int
    version: str  # opaque; changes whenever anyone changes the object
    revisions: tuple[Revision, ...] = ()  # newest first
    entry_share: float = 0.0  # share of user traffic that arrives here
    external: bool = False  # someone else runs it
    stateful: bool = False
    protected: bool = False  # its owner always wants a person to decide
    autoscaled: bool = False  # something else sets the number of replicas
    min_replicas: int = 1
    max_replicas: int = 10
    pools: dict[str, int] = field(default_factory=dict)  # datastore -> connections per replica
    max_connections: int | None = None
    flags: dict[str, bool] = field(default_factory=dict)
    kill_switches: frozenset[str] = frozenset()  # flags the owner declared safe to flip mid-incident


Inventory = dict[str, ServiceState]
