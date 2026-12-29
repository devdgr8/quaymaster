"""Applies cleared actions to Kubernetes, and keeps an up-to-date picture of what runs there.

How the promises in ``base.py`` are kept:

* **Once.** The action's id is written onto the object by the same request that changes it. If the
  process dies before it notes the answer, the next one finds the id there and knows.
* **Never over someone else's work.** The spec must still be the one that the gate looked at, by its
  fingerprint. A pod that becomes ready is no conflict, and neither is an autoscaler doing its work. The
  write itself carries the ``resourceVersion`` read a moment earlier, which closes the last gap.
* **Never by a deposed leader.** The id is stored next to its leader's epoch; a lower one is refused.
* **Never without asking.** The same patch is sent as a server-side dry run first, so validation and
  admission policies get their say before anything has changed. (A quota on pods speaks up only later,
  when the pods are made. Then the change never settles, and is undone like any other that fails.)
"""

from __future__ import annotations

import json
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from typing import Any, Protocol

from ..types import Action, Change, ChangeKind, Inventory, Kind
from .base import NotLeader, ProviderError, Receipt, Stale, Unavailable
from .workload import (
    FLAGS_FOR,
    MANAGED,
    MARKER,
    POD_HASH,
    RESTARTED,
    UNREADABLE,
    Json,
    Marker,
    Service,
    created,
    label,
    owner,
)  # fmt: skip

APPS, CORE, SCALING = "/apis/apps/v1", "/api/v1", "/apis/autoscaling/v2"


class ApiError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status = status


class Api(Protocol):
    """One request to the API server. Raises ApiError, or Unavailable when there is no clear answer."""

    def __call__(
        self, method: str, path: str, body: Any = None, *, query: dict[str, str] | None = None
    ) -> Json: ...


class ClusterApi:
    """The official client, used for what it does well: finding, and refreshing, credentials.

    Objects stay plain JSON. A pod template that is read, turned into Python classes and written back
    would quietly lose every field the client library does not know yet.
    """

    def __init__(self, *, timeout: tuple[float, float] = (2.0, 5.0)) -> None:
        from kubernetes import client, config

        try:
            config.load_incluster_config()  # type: ignore[no-untyped-call]
        except config.ConfigException:
            config.load_kube_config()  # type: ignore[no-untyped-call]
        self._client = client.ApiClient()
        self._timeout = timeout

    def __call__(
        self, method: str, path: str, body: Any = None, *, query: dict[str, str] | None = None
    ) -> Json:
        patch = isinstance(body, list)
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json-patch+json" if patch else "application/json",
        }
        request = self._client.param_serialize(
            method=method,
            resource_path=path,
            query_params=list((query or {}).items()),
            header_params=headers,
            body=body,
            auth_settings=["BearerToken"],
        )
        try:
            answer = self._client.call_api(*request, _request_timeout=self._timeout)
            text = answer.read()  # type: ignore[no-untyped-call]
        except Exception as error:  # urllib3 has a dozen ways to say that nobody answered
            raise Unavailable(f"{type(error).__name__} from the API server") from error
        if path.endswith("/log"):
            return {"text": text.decode(errors="replace")} if answer.status < 300 else {}
        try:
            parsed: Json = json.loads(text)
        except ValueError:
            parsed = {}
        if answer.status == 429 or answer.status >= 500:
            raise Unavailable(f"the API server answered {answer.status}")
        if answer.status >= 400:
            raise ApiError(answer.status, parsed.get("message") or f"HTTP {answer.status}")
        return parsed


@dataclass(frozen=True, slots=True)
class Edit:
    """One change to one object, and what it takes to reverse it."""

    ops: list[Json]  # a JSON Patch
    undo: Json = field(default_factory=dict)
    on_flags: bool = False  # change the ConfigMap with the flags instead of the workload


@dataclass(frozen=True, slots=True)
class Picture:
    """One look at the namespace."""

    started: float  # on the monotonic clock
    at: float  # on the wall clock
    services: dict[str, Service]
    restarts: dict[str, dict[str, int]]  # service -> pod uid -> container restarts
    pods: dict[str, str]  # pod -> service, oldest first


class KubeProvider:
    """Reads come from a picture that a background task renews; writes go straight to the API server.

    The control loop asks for the inventory many times a round and must never wait for a network. A
    picture a few seconds old is safe to decide on, because every write is checked again by the server
    against the version the decision was based on.
    """

    def __init__(
        self,
        api: Api,
        namespace: str,
        *,
        flag_delay: float = 75.0,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._api, self.namespace = api, namespace
        self._flag_delay = flag_delay  # a mounted ConfigMap reaches the pods with the kubelet's next sync
        self._clock, self._now = clock, now
        self.services: dict[str, Service] = {}
        self._inventory: Inventory = {}
        self._live_since: dict[str, float] = {}
        self._written: dict[str, float] = {}  # service -> when we last changed it
        self._quiet_until: dict[str, float] = {}
        self._mine: list[Change] = []  # changes made here, to be reported with the next picture
        self._seen_restarts: dict[str, int] = {}  # pod uid -> count
        self.restarts: dict[str, int] = {}  # service -> total, which never goes down
        self.pods: dict[str, str] = {}
        self._last_look = 0.0

    # ------------------------------------------------------------------ reading

    def inventory(self) -> Inventory:
        return self._inventory

    def settled(self, service: str) -> bool:
        found = self.services.get(service)
        waiting = self._clock() < self._quiet_until.get(service, 0.0)
        return found is not None and not waiting and found.settled

    @property
    def highest_epoch(self) -> int:
        return max((s.epoch for s in self.services.values()), default=0)

    def _list(self, group: str, plural: str, **query: str) -> list[Json]:
        found = self._call("GET", f"{group}/namespaces/{self.namespace}/{plural}", **query)
        items: list[Json] = found["items"]
        return items

    def fetch(self) -> Picture:
        """Look at the whole namespace. Slow, so it runs on another thread, and it changes nothing here."""
        started, at = self._clock(), self._now()
        # resourceVersion=0: any recent state will do, so the server answers from memory, not from etcd.
        recent = {"resourceVersion": "0"}
        chosen = {"labelSelector": f"{MANAGED}=true", **recent}
        found = {p: self._list(APPS, p, **chosen) for p in ("deployments", "statefulsets")}
        history: dict[str, list[Json]] = {}
        for rs in self._list(APPS, "replicasets", **recent):
            history.setdefault(owner(rs), []).append(rs)
        flags = {
            cm["metadata"]["labels"][FLAGS_FOR]: cm
            for cm in self._list(CORE, "configmaps", labelSelector=FLAGS_FOR, **recent)
        }
        scaled = {
            (h["spec"]["scaleTargetRef"]["kind"].lower() + "s", h["spec"]["scaleTargetRef"]["name"])
            for h in self._list(SCALING, "horizontalpodautoscalers", **recent)
        }
        services: dict[str, Service] = {}
        by_owner: dict[str, str] = {}
        for plural, workloads in found.items():
            for w in workloads:
                name, uid = w["metadata"]["name"], w["metadata"]["uid"]
                mine = tuple(history.get(uid, ()))
                services[name] = Service(plural, w, mine, flags.get(name), (plural, name) in scaled)
                _ = services[name].releases, services[name].went_live  # worked out here, not on the loop
                by_owner |= {uid: name} | {rs["metadata"]["uid"]: name for rs in mine}
        restarts: dict[str, dict[str, int]] = {}
        pods: dict[str, str] = {}
        for pod in sorted(self._list(CORE, "pods", **recent), key=created):
            service = by_owner.get(owner(pod))
            if service is not None:
                states = pod.get("status", {}).get("containerStatuses") or []
                count = sum(c.get("restartCount", 0) for c in states)
                restarts.setdefault(service, {})[pod["metadata"]["uid"]] = count
                pods[pod["metadata"]["name"]] = service
        return Picture(started, at, services, restarts, pods)

    def install(self, picture: Picture) -> list[Change]:
        """Adopt a new picture, and tell what people and pipelines changed since the last one."""
        changes, self._mine = self._mine, []
        services: dict[str, Service] = {}
        for name, new in picture.services.items():
            old = self.services.get(name)
            if old and self._written.get(name, -1.0) >= picture.started:
                services[name] = old  # the picture was taken before our own write; ours is newer
                continue
            services[name] = new
            if old is None:
                self._live_since[name] = new.went_live or picture.at
                if new.releases and picture.at - self._live_since[name] < 3600:
                    # It went out before we were watching. That does not make it less of a suspect,
                    # unless it was our own rollback, just before this process was restarted.
                    ours = Marker.on(new.workload)
                    by = ours.id if ours.version == new.version and "replicaset" in ours.undo else ""
                    changes.append(self._deployed(new, "").model_copy(update={"action": by}))
                continue
            if new.code != old.code:
                born = new.went_live or 0.0
                self._live_since[name] = born if born > self._last_look else picture.at
            changes += self._differences(old, new, picture.at)
        for service, counts in picture.restarts.items():
            grown = sum(max(0, n - self._seen_restarts.get(uid, 0)) for uid, n in counts.items())
            self.restarts[service] = self.restarts.get(service, 0) + grown
        self._seen_restarts = {uid: n for counts in picture.restarts.values() for uid, n in counts.items()}
        self.services, self.pods, self._last_look = services, picture.pods, picture.at
        self._inventory = {name: s.state(self._live_since[name]) for name, s in services.items()}
        return changes

    def _deployed(self, s: Service, was: str, *, back: bool = False) -> Change:
        text = f"{'rollback to' if back else 'release'} {label(s)}"
        at = self._live_since[s.name]
        return Change(ts=at, service=s.name, kind=ChangeKind.DEPLOY, detail=text[:300], was=was[:100])

    def _differences(self, old: Service, new: Service, at: float) -> Iterable[Change]:
        if new.code != old.code and new.releases:
            back = bool(old.releases) and created(new.releases[0]) < created(old.releases[0])
            yield self._deployed(new, label(old), back=back)
        was, now = old.workload["spec"].get("replicas", 1), new.workload["spec"].get("replicas", 1)
        if was != now and not new.autoscaled:  # an autoscaler follows the trouble, it does not cause it
            text = f"scaling from {was} to {now} replicas"
            yield Change(ts=at, service=new.name, kind=ChangeKind.SCALE, detail=text, was=str(was))
        before, after = old.switches, new.switches
        for flag in sorted(before.keys() & after.keys()):
            if before[flag] != after[flag]:
                yield _flipped(new.name, flag, after[flag], at)

    # ------------------------------------------------------------------ writing

    def _read(self, name: str) -> Service:
        """The service as it is this very moment. Nothing is written on the strength of an old picture."""
        known = self.services.get(name)
        if known is None:
            raise ProviderError(f"{name} is not something this platform runs")
        workload = self._call("GET", self._home(known.plural, name))
        flags = self._call("GET", self._path(known.flags)) if known.flags else None
        history: tuple[Json, ...] = ()
        if known.plural == "deployments":
            uid = workload["metadata"]["uid"]
            history = tuple(rs for rs in self._list(APPS, "replicasets") if owner(rs) == uid)
        return Service(known.plural, workload, history, flags, known.autoscaled)

    def _home(self, plural: str, name: str) -> str:
        return f"{APPS}/namespaces/{self.namespace}/{plural}/{name}"

    def _path(self, flags: Json) -> str:
        return f"{CORE}/namespaces/{self.namespace}/configmaps/{flags['metadata']['name']}"

    def _call(self, method: str, path: str, body: Any = None, **query: str) -> Json:
        try:
            return self._api(method, path, body, query=query)
        except ApiError as error:
            if error.status == 409:
                raise
            raise ProviderError(str(error)) from error

    def apply(self, action_id: str, action: Action, *, epoch: int, expect: str) -> Receipt:
        def plan(s: Service) -> Edit:
            if s.version != expect:
                raise Stale(f"{s.name} changed since it was checked")
            return _edit(action, s, self._now())

        return self._once(action_id, action, epoch, plan)

    def undo(self, action_id: str, action: Action, receipt: Receipt, *, epoch: int) -> None:
        def plan(s: Service) -> Edit:
            if s.version != receipt.version:
                raise Stale(f"{s.name} was changed by someone else after {action_id}")
            return _reversal(action, s, receipt.undo)

        if action.kind is not Kind.RESTART:  # after a restart there is nothing to put back
            self._once(f"{action_id}/undo", action, epoch, plan)

    def _once(self, action_id: str, action: Action, epoch: int, plan: Callable[[Service], Edit]) -> Receipt:
        for _ in range(4):
            s = self._read(action.service)
            if s.epoch > epoch:
                raise NotLeader(f"epoch {epoch} is older than {s.epoch}")
            done = Marker.on(s.flags if action.kind is Kind.SET_FLAG else s.workload)
            if done.id == UNREADABLE:
                raise ProviderError(f"the note {MARKER} on {s.name} was edited by hand; remove it to go on")
            if done.id == action_id:
                return Receipt(done.version, done.undo)
            try:
                return self._write(action_id, epoch, s, plan(s))
            except ApiError:
                continue  # its status moved between our read and our write; look again
        raise Unavailable(f"{action.service} changes faster than it can be read")

    def _write(self, action_id: str, epoch: int, s: Service, edit: Edit) -> Receipt:
        thing = s.flags if edit.on_flags and s.flags else s.workload
        path = self._path(s.flags) if edit.on_flags and s.flags else self._home(s.plural, s.name)
        meta = thing["metadata"]
        guard = {"op": "replace", "path": "/metadata/resourceVersion", "value": meta["resourceVersion"]}
        room = (
            [] if meta.get("annotations") else [{"op": "add", "path": "/metadata/annotations", "value": {}}]
        )

        def patch(version: str, **query: str) -> Service:
            note = str(Marker(action_id, epoch, version, edit.undo))
            mark = {"op": "add", "path": pointer("metadata", "annotations", MARKER), "value": note}
            ops = [guard, *room, *edit.ops, mark]
            changed = self._call("PATCH", path, ops, fieldManager="quaymaster", **query)
            return replace(s, flags=changed) if edit.on_flags else replace(s, workload=changed)

        # The dry run also tells which version the object is going to have, so that the marker can
        # hold it. Reading it back afterwards would not do: someone could be quicker.
        version = patch("", dryRun="All").version
        self._adopt(action_id, s, patch(version))
        return Receipt(version, edit.undo)

    def _adopt(self, action_id: str, before: Service, after: Service) -> None:
        """Remember our own change at once, instead of waiting for the next picture."""
        at, name = self._now(), after.name
        if after.code != before.code:
            self._live_since[name] = at
        for change in self._differences(before, after, at):
            self._mine.append(change.model_copy(update={"action": action_id}))
        if after.flags is not before.flags:
            self._quiet_until[name] = self._clock() + self._flag_delay
        self.services[name] = after
        self._inventory = {**self._inventory, name: after.state(self._live_since[name])}
        self._written[name] = self._clock()

    # ------------------------------------------------------------------ logs

    def read_logs(self, seconds: float, lines: int) -> list[tuple[str, str]]:
        """The newest lines of one pod per service. Meant for small clusters; see OPERATIONS.md."""
        found = []
        newest = {service: pod for pod, service in self.pods.items()}
        for service, pod in newest.items():
            query = {"sinceSeconds": str(max(1, round(seconds))), "tailLines": str(lines)}
            path = f"{CORE}/namespaces/{self.namespace}/pods/{pod}/log"
            try:
                text = self._api("GET", path, query=query).get("text", "")
            except (ApiError, Unavailable):
                continue  # it may be starting; there is always a next round
            found += [(service, line[:2000]) for line in text.splitlines() if line.strip()]
        return found


def _flipped(service: str, flag: str, on: bool, at: float) -> Change:
    text, was = f"{flag} turned {'on' if on else 'off'}", "off" if on else "on"
    return Change(ts=at, service=service, kind=ChangeKind.FLAG, detail=text, flag=flag, was=was)


# --------------------------------------------------------------------------- edits


def pointer(*parts: str) -> str:
    """A JSON Pointer. Keys such as ``quaymaster.dev/last-action`` contain a slash themselves."""
    return "".join("/" + p.replace("~", "~0").replace("/", "~1") for p in parts)


def _edit(action: Action, s: Service, now: float) -> Edit:
    spec = s.workload["spec"]
    match action.kind:
        case Kind.ROLLBACK:
            if len(s.releases) < 2:
                raise ProviderError(f"{s.name} has no earlier release")
            current, earlier = s.releases[:2]
            return Edit(_run(earlier), {"replicaset": current["metadata"]["name"]})
        case Kind.SCALE:
            if s.autoscaled:
                raise ProviderError(f"an autoscaler sets the replicas of {s.name}")
            return Edit(_replicas(action.replicas or 0), {"replicas": spec.get("replicas", 1)})
        case Kind.RESTART:
            notes = ("spec", "template", "metadata", "annotations")
            at = datetime.fromtimestamp(now, UTC).isoformat(timespec="seconds")
            ops: list[Json] = [{"op": "add", "path": pointer(*notes, RESTARTED), "value": at}]
            if not spec["template"]["metadata"].get("annotations"):
                ops.insert(0, {"op": "add", "path": pointer(*notes), "value": {}})
            return Edit(ops)
        case Kind.SET_FLAG:
            if action.flag not in s.switches:
                raise ProviderError(f"{s.name} has no flag {action.flag}")
            before = {"enabled": s.switches[action.flag]}
            return Edit(_flag(action.flag, bool(action.enabled)), before, on_flags=True)


def _reversal(action: Action, s: Service, undo: Json) -> Edit:
    match action.kind:
        case Kind.ROLLBACK:
            kept = {rs["metadata"]["name"]: rs for rs in s.history}
            if undo["replicaset"] not in kept:
                raise ProviderError(f"Kubernetes no longer keeps {undo['replicaset']}")
            return Edit(_run(kept[undo["replicaset"]]))
        case Kind.SCALE:
            return Edit(_replicas(undo["replicas"]))
        case Kind.SET_FLAG:
            return Edit(_flag(action.flag or "", undo["enabled"]), on_flags=True)
        case Kind.RESTART:
            return Edit([])


def _run(rs: Json) -> list[Json]:
    """Run what this ReplicaSet runs. This is what ``kubectl rollout undo`` does as well."""
    template = json.loads(json.dumps(rs["spec"]["template"]))
    template["metadata"].get("labels", {}).pop(POD_HASH, None)
    template["metadata"].pop("creationTimestamp", None)
    return [{"op": "replace", "path": "/spec/template", "value": template}]


def _replicas(count: int) -> list[Json]:
    return [{"op": "add", "path": "/spec/replicas", "value": count}]


def _flag(name: str, on: bool) -> list[Json]:
    return [{"op": "replace", "path": pointer("data", name), "value": "true" if on else "false"}]
