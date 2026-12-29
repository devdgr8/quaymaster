"""``quaymaster serve``: the same control loop as in the demo, connected to a real cluster."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import re
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Any, Literal, Self

import yaml
from fastapi import FastAPI
from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

from ..agent import Agent
from ..commitlog import CommitLog
from ..control import ControlLoop, LoopConfig
from ..infra.kube import Api, ClusterApi, KubeProvider
from ..infra.lease import KubeLease
from ..infra.prometheus import Prometheus
from ..memory import Memory
from ..policy import Policy
from ..slo import SloConfig
from ..store import Store
from ..telemetry import DetectorConfig
from ..types import ServiceName
from .app import create_app
from .auth import Tokens
from .collector import Collector, samples_from
from .notify import Notifier
from .runtime import Runtime

log = logging.getLogger(__name__)


def seconds(text: str) -> float:
    """Prometheus' way of writing a duration: 90s, 1m, 1m30s."""
    found = re.fullmatch(r"(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?", text)
    total = (
        sum(int(n or 0) * unit for n, unit in zip(found.groups(), (3600, 60, 1), strict=True)) if found else 0
    )
    if not total:
        raise ValueError(f"{text!r} is not a duration such as 30s, 1m or 1m30s")
    return float(total)


def _duration(text: str) -> str:
    seconds(text)
    return text


class Strict(BaseModel):
    """As in the policy, a key that is not known is an error and not a comment."""

    model_config = ConfigDict(extra="forbid", frozen=True)


class KubernetesSettings(Strict):
    namespace: ServiceName
    lease: ServiceName = "quaymaster"
    log_lines: int = Field(default=0, ge=0, le=500)  # per service and interval; 0 leaves logs alone
    flag_delay: float = Field(default=75, ge=0)  # seconds until a changed ConfigMap reaches the pods


class PrometheusSettings(Strict):
    url: str
    match: str = ""  # labels that every query is limited to; the namespace unless told otherwise
    window: Annotated[str, AfterValidator(_duration)] = "1m"
    objective: str = "0.5"  # a slow request takes longer than this; must be one of the histogram's buckets
    queries: dict[str, str] = {}


class Settings(Strict):
    kubernetes: KubernetesSettings
    prometheus: PrometheusSettings
    host: str = "0.0.0.0"
    port: int = 8080
    public_url: str = ""  # put into notifications
    data: Path = Path("data")
    telemetry_mb: int = Field(default=512, ge=64)  # the log kept for replays; the oldest part goes first
    policy: Path = Path("policy.yaml")
    tokens: Path = Path("tokens.yaml")
    runbooks: Path | None = None
    agent: Literal["playbook", "claude"] = "playbook"
    interval: float = Field(default=15, ge=1)
    slo: SloConfig = SloConfig()

    @field_validator("slo", mode="before")
    @classmethod
    def _known_names_only(cls, raw: Any) -> Any:
        try:
            return SloConfig(**raw) if isinstance(raw, dict) else raw
        except TypeError as error:
            raise ValueError(str(error)) from error

    @model_validator(mode="after")
    def _makes_sense(self) -> Self:
        if self.slo.short < 4 * self.interval or self.slo.long <= self.slo.short:
            raise ValueError("slo.short must cover at least four intervals, and slo.long more than that")
        return self

    @classmethod
    def load(cls, path: Path) -> Settings:
        """Relative paths are relative to the file they are written in."""
        raw = yaml.safe_load(path.read_text())
        found = cls.model_validate(raw)
        paths = {k: getattr(found, k) for k in ("data", "policy", "tokens", "runbooks")}
        return found.model_copy(update={k: path.parent / p for k, p in paths.items() if p})


@dataclass(frozen=True)
class Parts:
    app: FastAPI
    runtime: Runtime
    provider: KubeProvider
    lease: KubeLease
    collector: Collector


def connect(
    settings: Settings, api: Api, now: Callable[[], float] = time.time
) -> tuple[KubeProvider, Prometheus]:
    k, p = settings.kubernetes, settings.prometheus
    provider = KubeProvider(api, k.namespace, flag_delay=k.flag_delay, now=now)
    prometheus = Prometheus(
        p.url,
        match=p.match or f'namespace="{k.namespace}"',
        window=p.window,
        objective=p.objective,
        queries=p.queries,
        token=os.environ.get("QUAYMASTER_PROMETHEUS_TOKEN", ""),
    )
    return provider, prometheus


def build(
    settings: Settings, api: Api, agent: Agent | None = None, *, now: Callable[[], float] = time.time
) -> Parts:
    provider, prometheus = connect(settings, api, now)
    settings.data.mkdir(parents=True, exist_ok=True)
    home = os.environ.get("POD_NAMESPACE") or settings.kubernetes.namespace
    # A restarted process is a new leader, even when its pod keeps the name.
    holder = f"{socket.gethostname()}-{uuid.uuid4().hex[:6]}"
    lease = KubeLease(api, home, settings.kubernetes.lease, holder, floor=lambda: provider.highest_epoch)
    loop = ControlLoop(
        provider,
        Store(settings.data / "state.db"),
        Policy.load(settings.policy),
        LoopConfig(
            DetectorConfig(interval=settings.interval, lag=seconds(settings.prometheus.window)), settings.slo
        ),
        agent=agent,
        memory=Memory(settings.runbooks),
        leadership=lease.epoch,
    )
    commits = CommitLog(settings.data / "telemetry", retain_bytes=settings.telemetry_mb * 2**20)
    runtime = Runtime(loop, commits=commits, now=now)
    collector = Collector(runtime, provider, prometheus, log_lines=settings.kubernetes.log_lines)
    beside = [collector.running]
    runtime.extra["sources_down"] = collector.down
    if webhook := os.environ.get("QUAYMASTER_WEBHOOK"):
        notifier = Notifier(webhook, settings.public_url)
        notifier.catch_up(loop)
        runtime.listeners.append(notifier.look)
        beside.append(notifier.running)
    around = [lambda: _holding(lease), collector.first_look]
    app = create_app(runtime, Tokens.load(settings.tokens), around=around, beside=beside)
    return Parts(app, runtime, provider, lease, collector)


@asynccontextmanager
async def _holding(lease: KubeLease) -> AsyncIterator[None]:
    """Keep the lease while we run, and hand it over once the control loop has stopped."""

    async def renew() -> None:
        while True:
            try:
                await asyncio.to_thread(lease.poll)
            except Exception as error:
                log.warning("the lease could not be renewed: %s", error)
            await asyncio.sleep(lease.ttl / 6)

    task = asyncio.create_task(renew())
    try:
        yield
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        with contextlib.suppress(Exception):
            await asyncio.to_thread(lease.release)


def serve(config: Path, make_agent: Callable[[str], Agent | None]) -> None:
    import uvicorn

    settings = Settings.load(config)
    parts = build(settings, ClusterApi(), make_agent(settings.agent))
    uvicorn.run(
        parts.app,
        host=settings.host,
        port=settings.port,
        log_level="warning",
        timeout_graceful_shutdown=5,
        server_header=False,
    )


# --------------------------------------------------------------------------- quaymaster check


def check(config: Path) -> int:
    """Look at everything ``serve`` would rely on, and say what is missing. Changes nothing."""
    settings = Settings.load(config)
    Policy.load(settings.policy)
    api = ClusterApi()
    problems = list(_examine(settings, api))
    for problem in problems:
        print(f"PROBLEM  {problem}")
    count = len(problems)
    print(f"\n{count} problem{'s' if count > 1 else ''}" if problems else "\nReady to serve.")
    return 1 if problems else 0


def _examine(settings: Settings, api: Api) -> Iterator[str]:
    provider, prometheus = connect(settings, api)
    yield from _permissions(settings, api)
    provider.install(provider.fetch())
    if not provider.services:
        yield f"nothing in {settings.kubernetes.namespace} carries the label quaymaster.dev/managed=true"
        return
    samples, calls = samples_from(prometheus.measure(time.time()), provider)
    print(f"{'SERVICE':20} {'REPLICAS':>8}  {'RELEASE':24} {'WAY BACK':24} {'USERS':>6}  METRICS")
    unseen: dict[str, list[str]] = {"load": [], "cpu": []}
    for name, s in sorted(provider.inventory().items()):
        metrics = [str(m) for n, m, _ in samples if n == name]
        now, back = (*(r.id for r in s.revisions[:2]), "none", "none")[:2]
        print(f"{name:20} {s.replicas:>8}  {now:24} {back:24} {s.entry_share:>6.0%}  {' '.join(metrics)}")
        for metric, names in unseen.items():
            if metric not in metrics:
                names.append(name)
        if s.protected and not s.stateful:
            print(f"{'':20} a person decides everything about {name}")
    print(f"\n{len(calls)} calls between services seen")
    if names := unseen["load"]:
        yield f"Prometheus knows no traffic of {', '.join(names)}, so their health cannot be judged"
    if names := unseen["cpu"]:
        yield f"no CPU share for {', '.join(names)}: do they have a CPU limit, and is cAdvisor scraped?"
    shares = sum(s.entry_share for s in provider.inventory().values())
    if not 0.99 <= shares <= 1.01:
        yield f"the entry-share annotations add up to {shares:.0%} of user traffic, not 100%"
    if not calls:
        yield "no calls between services, so causes and blast radius cannot be worked out"


def _permissions(settings: Settings, api: Api) -> Iterator[str]:
    needed = [("apps", "deployments", v) for v in ("list", "get", "patch")]
    needed += [("apps", "replicasets", "list"), ("", "pods", "list"), ("", "configmaps", "list")]
    needed += [("autoscaling", "horizontalpodautoscalers", "list")]
    for group, resource, verb in needed:
        attributes = {
            "namespace": settings.kubernetes.namespace, "group": group, "resource": resource, "verb": verb,
        }  # fmt: skip
        body = {"apiVersion": "authorization.k8s.io/v1", "kind": "SelfSubjectAccessReview",
                "spec": {"resourceAttributes": attributes}}  # fmt: skip
        answer = api("POST", "/apis/authorization.k8s.io/v1/selfsubjectaccessreviews", body)
        if not answer["status"]["allowed"]:
            yield f"this account may not {verb} {resource} in {settings.kubernetes.namespace}"
