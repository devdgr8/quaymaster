"""Reads raw Kubernetes objects: which release runs, what it may use, what its owners allow.

What a workload's owners allow is written in annotations on the workload itself, next to the code it
describes, and reviewed with it. docs/OPERATIONS.md has the list.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import datetime
from functools import cached_property
from typing import Any

from ..types import Revision, ServiceState

log = logging.getLogger(__name__)

Json = dict[str, Any]

DOMAIN = "quaymaster.dev"
MANAGED = f"{DOMAIN}/managed"  # label: only workloads carrying it are seen, let alone touched
FLAGS_FOR = f"{DOMAIN}/flags-for"  # label on the ConfigMap that holds a service's flags
MARKER = f"{DOMAIN}/last-action"
ONE_WAY = f"{DOMAIN}/one-way-migration"  # on the pod template of a release that cannot be rolled back
RESTARTED = "kubectl.kubernetes.io/restartedAt"
POD_HASH = "pod-template-hash"
REVISION = "deployment.kubernetes.io/revision"
UNREADABLE = "?"


@dataclass(frozen=True, slots=True)
class Marker:
    """The last thing Quaymaster did to an object, stored on the object itself."""

    id: str = ""
    epoch: int = 0
    version: str = ""  # of the service, right after that change
    undo: Json = field(default_factory=dict)

    @classmethod
    def on(cls, thing: Json | None) -> Marker:
        raw = ((thing or {}).get("metadata", {}).get("annotations") or {}).get(MARKER)
        try:
            return cls(**json.loads(raw)) if raw else cls()
        except (TypeError, ValueError):
            return cls(id=UNREADABLE)

    def __str__(self) -> str:
        fields = {"id": self.id, "epoch": self.epoch, "version": self.version, "undo": self.undo}
        return json.dumps(fields, separators=(",", ":"))


@dataclass(frozen=True)  # without slots, so that costly properties can be remembered
class Service:
    """A workload with everything that belongs to it, as raw Kubernetes objects."""

    plural: str  # "deployments" or "statefulsets"
    workload: Json
    history: tuple[Json, ...] = ()  # its ReplicaSets
    flags: Json | None = None  # its ConfigMap of flags
    autoscaled: bool = False

    @property
    def name(self) -> str:
        return str(self.workload["metadata"]["name"])

    @cached_property
    def code(self) -> str:
        return essence(self.workload["spec"]["template"])

    @cached_property
    def _aged(self) -> list[tuple[float, str, Json]]:
        """Its ReplicaSets with their age and code, oldest first."""
        by_age = sorted(self.history, key=lambda rs: (created(rs), revision_number(rs)))
        return [(created(rs), essence(rs["spec"]["template"]), rs) for rs in by_age]

    @cached_property
    def version(self) -> str:
        """A fingerprint of what people decide about this service, and of nothing else.

        The resourceVersion would also move when a pod becomes ready, and the generation when an
        autoscaler does its work. During an incident both happen all the time, and neither is a reason to
        leave a wrong change in place.
        """
        spec = self.workload["spec"]
        if self.autoscaled:
            spec = {k: v for k, v in spec.items() if k != "replicas"}
        content = json.dumps([spec, (self.flags or {}).get("data") or {}], sort_keys=True)
        return f"{self.workload['metadata']['uid'][:8]}-{hashlib.sha256(content.encode()).hexdigest()[:12]}"

    @property
    def epoch(self) -> int:
        """The highest leader that has touched any part of this service."""
        return max(Marker.on(self.workload).epoch, Marker.on(self.flags).epoch)

    @cached_property
    def releases(self) -> list[Json]:
        """The ReplicaSets that ran different code, newest first, beginning with the current one.

        Two traps. A restart makes a new ReplicaSet of the same code, so "the previous one" may be no
        way back at all. And a rollback gives an old ReplicaSet the highest revision number, so
        ordering by that would make the next rollback return to the release that was just withdrawn.
        """
        running = [(at, rs) for at, code, rs in self._aged if code == self.code]
        if not running:
            return []  # the controller has not caught up yet
        born = running[0][0]
        found, seen = [running[-1][1]], {self.code}
        for at, code, rs in reversed(self._aged):
            if at <= born and code not in seen:
                found.append(rs)
                seen.add(code)
        return found

    @cached_property
    def went_live(self) -> float | None:
        """When this release went live, as far as Kubernetes itself can tell."""
        born = [at for at, code, _ in self._aged if code == self.code]
        if not born:
            return None
        if all(at <= born[0] for at, code, _ in self._aged if code != self.code):
            return born[0]
        # An older release was brought back. Its ReplicaSet is as old as ever, the rollout is not.
        rollouts = [
            timestamp(c["lastUpdateTime"])
            for c in self.workload.get("status", {}).get("conditions") or []
            if c["type"] == "Progressing"
        ]
        return max(rollouts, default=None)

    @property
    def settled(self) -> bool:
        spec, status = self.workload["spec"], self.workload.get("status", {})
        want = spec.get("replicas", 1)
        if status.get("observedGeneration", 0) < self.workload["metadata"]["generation"]:
            return False  # the controller has not even seen the change
        done = status.get("updatedReplicas", 0) >= want or (
            bool(status.get("currentRevision")) and status["currentRevision"] == status.get("updateRevision")
        )
        return bool(done and status.get("replicas", 0) == want and status.get("availableReplicas", 0) >= want)

    def limit(self, resource: str) -> float | None:
        """CPU cores or bytes of memory that one replica may use."""
        total = 0.0
        for container in self.workload["spec"]["template"]["spec"]["containers"]:
            given = container.get("resources") or {}
            amount = (given.get("limits") or {}).get(resource) or (given.get("requests") or {}).get(resource)
            if amount is None:
                return None
            total += quantity(str(amount))
        return total or None

    def state(self, live_since: float) -> ServiceState:
        spec, status = self.workload["spec"], self.workload.get("status", {})
        revisions = [
            Revision(
                id=release_name(rs),
                created=live_since if n == 0 else created(rs),
                reversible=(rs["spec"]["template"]["metadata"].get("annotations") or {}).get(ONE_WAY)
                != "true",
            )
            for n, rs in enumerate(self.releases)
        ]
        state = ServiceState(
            name=self.name,
            replicas=spec.get("replicas", 1),
            ready=status.get("availableReplicas", 0),
            version=self.version,
            revisions=tuple(revisions),
            stateful=self.plural == "statefulsets",
            autoscaled=self.autoscaled,
            flags=self.switches,
        )
        return owners_wishes(state, self.workload["metadata"].get("annotations") or {})

    @property
    def switches(self) -> dict[str, bool]:
        data = (self.flags or {}).get("data") or {}
        return {name: text == "true" for name, text in data.items() if text in ("true", "false")}


def _names(text: str) -> frozenset[str]:
    return frozenset(x.strip() for x in text.split(",") if x.strip())


def _pools(text: str) -> dict[str, int]:
    pairs = (x.split("=") for x in _names(text))
    return {name.strip(): int(size) for name, size in pairs}


def _yes(text: str) -> bool:
    return {"true": True, "false": False}[text]


def _share(text: str) -> float:
    if not 0 <= float(text) <= 1:
        raise ValueError
    return float(text)


WISHES: dict[str, tuple[str, Callable[[str], Any]]] = {
    "entry-share": ("entry_share", _share),
    "protected": ("protected", _yes),
    "stateful": ("stateful", _yes),
    "min-replicas": ("min_replicas", int),
    "max-replicas": ("max_replicas", int),
    "connects-to": ("pools", _pools),
    "max-connections": ("max_connections", int),
    "kill-switches": ("kill_switches", _names),
}


def owners_wishes(state: ServiceState, annotations: dict[str, str]) -> ServiceState:
    """Apply the owners' annotations. One that makes no sense must not be ignored: it was probably
    meant to forbid something. Until it is fixed, a person decides everything about the service."""
    known: dict[str, Any] = {}
    for key, text in annotations.items():
        domain, _, name = key.partition("/")
        if domain != DOMAIN or key in (MARKER, ONE_WAY):
            continue
        try:
            attribute, parse = WISHES[name]
            known[attribute] = parse(text)
        except (KeyError, ValueError):
            log.warning("%s has the annotation %s=%r, which makes no sense", state.name, key, text)
            return replace(state, **{**known, "protected": True})
    return replace(state, **known)


def essence(template: Json) -> str:
    """What a pod template says about the code it runs, without the marks that machinery leaves."""
    meta = template.get("metadata") or {}
    labels = {k: v for k, v in (meta.get("labels") or {}).items() if k != POD_HASH}
    notes = {k: v for k, v in (meta.get("annotations") or {}).items() if k != RESTARTED}
    return json.dumps([labels, notes, template["spec"]], sort_keys=True)


def release_name(rs: Json) -> str:
    template = rs["spec"]["template"]
    version = (template["metadata"].get("labels") or {}).get("app.kubernetes.io/version")
    if version:
        return str(version)
    image = template["spec"]["containers"][0]["image"].rsplit("/", 1)[-1]
    tag = image.partition("@sha256:")[2][:12] or image.partition(":")[2] or "latest"
    return f"{tag} (revision {revision_number(rs)})"


def created(thing: Json) -> float:
    return timestamp(thing["metadata"]["creationTimestamp"])


def timestamp(text: str) -> float:
    return datetime.fromisoformat(text).timestamp()


def revision_number(rs: Json) -> int:
    return int((rs["metadata"].get("annotations") or {}).get(REVISION, 0))


UNITS = {"m": 1e-3, "k": 1e3, "M": 1e6, "G": 1e9, "T": 1e12,
         "Ki": 2**10, "Mi": 2**20, "Gi": 2**30, "Ti": 2**40}  # fmt: skip


def quantity(text: str) -> float:
    """Kubernetes' way of writing numbers: 250m, 64Mi, 1.5, 2G."""
    unit = next((u for u in sorted(UNITS, key=len, reverse=True) if text.endswith(u)), "")
    return float(text.removesuffix(unit)) * UNITS.get(unit, 1.0)


def owner(thing: Json) -> str:
    """The uid of the controller that made this object."""
    return next((o["uid"] for o in thing["metadata"].get("ownerReferences") or [] if o.get("controller")), "")


def label(s: Service) -> str:
    return release_name(s.releases[0]) if s.releases else ""
