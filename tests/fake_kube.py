"""An API server in memory. It behaves like the real one in the ways the adapter relies on: versions,
generations, dry runs, JSON Patch, and ReplicaSets that a rollback brings back to life.

e2e/ runs the same expectations against a real cluster, which is what keeps this file honest.
"""

from __future__ import annotations

import copy
import itertools
import json
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

from quaymaster.infra.base import Unavailable
from quaymaster.infra.kube import ApiError
from quaymaster.infra.workload import DOMAIN, FLAGS_FOR, MANAGED, POD_HASH, REVISION

Json = dict[str, Any]
APPS = "/apis/apps/v1/namespaces/shop"
CORE = "/api/v1/namespaces/shop"
COLLECTIONS = {"deployments", "statefulsets", "replicasets", "configmaps", "pods", "horizontalpodautoscalers"}


class FakeCluster:
    def __init__(self) -> None:
        self.objects: dict[str, Json] = {}
        self.time = 1_800_000_000.0
        self.writes: list[str] = []  # real changes; dry runs do not count
        self.before_write: Callable[[str], None] = lambda path: None  # to slip something in between
        self.admission: Callable[[Json], str] = lambda thing: ""  # a reason to refuse, or nothing
        self.lose_answers = 0  # do the next writes, then drop the connection
        self._numbers = itertools.count(100)

    # ------------------------------------------------------------------ the API

    def __call__(
        self, method: str, path: str, body: Any = None, *, query: dict[str, str] | None = None
    ) -> Json:
        query = query or {}
        if method == "GET":
            if path in self.objects:
                return copy.deepcopy(self.objects[path])
            if path.rsplit("/", 1)[-1] in COLLECTIONS:
                return {"items": self._list(path, query.get("labelSelector", ""))}
            raise ApiError(404, "not found")
        if method == "POST":
            path = f"{path}/{body['metadata']['name']}"
            if path in self.objects:
                raise ApiError(409, "already exists")
            return self._store(path, copy.deepcopy(body), {})
        if query.get("dryRun") != "All":
            self.before_write(path)
        old = self.objects.get(path)
        if old is None:
            raise ApiError(404, "not found")
        new = patched(old, body) if method == "PATCH" else copy.deepcopy(body)
        if new["metadata"]["resourceVersion"] != old["metadata"]["resourceVersion"]:
            raise ApiError(409, "the object has been modified")
        if reason := self.admission(new):
            raise ApiError(403, reason)
        if query.get("dryRun") == "All":
            return _next_generation(old, new)
        stored = self._store(path, new, old)
        if "/leases/" not in path:
            self.writes.append(path)
        if self.lose_answers:
            self.lose_answers -= 1
            raise Unavailable("the connection was lost")
        return stored

    def _list(self, path: str, selector: str) -> list[Json]:
        key, _, value = selector.partition("=")
        found = []
        for where, thing in self.objects.items():
            labels = thing["metadata"].get("labels") or {}
            if where.rsplit("/", 1)[0] == path and (
                not key or (key in labels and value in ("", labels[key]))
            ):
                found.append(copy.deepcopy(thing))
        return found

    def _store(self, path: str, new: Json, old: Json) -> Json:
        new = _next_generation(old, new)
        new["metadata"].setdefault("uid", f"{next(self._numbers):08d}-uid")
        new["metadata"].setdefault("creationTimestamp", self._stamp())
        new["metadata"]["resourceVersion"] = str(next(self._numbers))
        self.objects[path] = new
        if "/deployments/" in path:
            self._make_replicaset(new)
        return copy.deepcopy(new)

    def _stamp(self) -> str:
        return datetime.fromtimestamp(self.time, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _make_replicaset(self, deployment: Json) -> None:
        """What the deployment controller does: bring back the ReplicaSet with this template, or make one."""
        name, uid = deployment["metadata"]["name"], deployment["metadata"]["uid"]
        mine = [rs for rs in self._list(f"{APPS}/replicasets", "") if rs["metadata"]["name"].startswith(name)]
        newest = max((int(rs["metadata"]["annotations"][REVISION]) for rs in mine), default=0)
        for rs in mine:
            template = copy.deepcopy(rs["spec"]["template"])
            template["metadata"]["labels"].pop(POD_HASH)
            if template == deployment["spec"]["template"]:
                if int(rs["metadata"]["annotations"][REVISION]) < newest:
                    path = f"{APPS}/replicasets/{rs['metadata']['name']}"
                    self.objects[path]["metadata"]["annotations"][REVISION] = str(newest + 1)
                return
        digest = f"{next(self._numbers):x}"
        template = copy.deepcopy(deployment["spec"]["template"])
        template["metadata"]["labels"][POD_HASH] = digest
        self.objects[f"{APPS}/replicasets/{name}-{digest}"] = {
            "metadata": {
                "name": f"{name}-{digest}",
                "uid": f"rs-{digest}",
                "creationTimestamp": self._stamp(),
                "annotations": {REVISION: str(newest + 1)},
                "ownerReferences": [{"uid": uid, "controller": True}],
            },
            "spec": {"template": template},
        }

    # ------------------------------------------------------------------ what people do

    def create(self, name: str, image: str, replicas: int = 2, **wishes: str) -> None:
        notes = {f"{DOMAIN}/{k.replace('_', '-')}": v for k, v in wishes.items()}
        container = {"name": name, "image": image,
                     "resources": {"limits": {"cpu": "500m", "memory": "128Mi"}}}  # fmt: skip
        self._store(
            f"{APPS}/deployments/{name}",
            {
                "metadata": {"name": name, "labels": {MANAGED: "true"}, "annotations": notes},
                "spec": {
                    "replicas": replicas,
                    "template": {"metadata": {"labels": {"app": name}}, "spec": {"containers": [container]}},
                },
            },
            {},
        )
        self.settle(name)

    def edit(self, name: str, change: Callable[[Json], None]) -> None:
        path = f"{APPS}/deployments/{name}"
        new = copy.deepcopy(self.objects[path])
        change(new)
        self._store(path, new, self.objects[path])

    def deploy(self, name: str, image: str) -> None:
        self.time += 60
        self.edit(name, lambda d: d["spec"]["template"]["spec"]["containers"][0].__setitem__("image", image))

    def touch_status(self, name: str) -> None:
        """A pod became ready: the resourceVersion moves, the generation does not."""
        self.objects[f"{APPS}/deployments/{name}"]["metadata"]["resourceVersion"] = str(next(self._numbers))

    def settle(self, name: str) -> None:
        d = self.objects[f"{APPS}/deployments/{name}"]
        n = d["spec"]["replicas"]
        d["status"] = {"observedGeneration": d["metadata"]["generation"], "replicas": n,
                       "updatedReplicas": n, "availableReplicas": n,
                       "conditions": [{"type": "Progressing", "lastUpdateTime": self._stamp()}]}  # fmt: skip

    def flags(self, name: str, **flags: str) -> None:
        self._store(
            f"{CORE}/configmaps/{name}-flags",
            {"metadata": {"name": f"{name}-flags", "labels": {FLAGS_FOR: name}},
             "data": {k.replace("_", "-"): v for k, v in flags.items()}},
            self.objects.get(f"{CORE}/configmaps/{name}-flags", {}),
        )  # fmt: skip

    def pod(self, name: str, service: str, restarts: int) -> None:
        rs = next(o for p, o in self.objects.items() if f"/replicasets/{service}-" in p)
        self.objects[f"{CORE}/pods/{name}"] = {
            "metadata": {"name": name, "uid": name, "creationTimestamp": self._stamp(),
                         "ownerReferences": [{"uid": rs["metadata"]["uid"], "controller": True}]},
            "status": {"containerStatuses": [{"restartCount": restarts}]},
        }  # fmt: skip

    def image(self, name: str) -> str:
        found: str = self.objects[f"{APPS}/deployments/{name}"]["spec"]["template"]["spec"]["containers"][0][
            "image"
        ]
        return found


def _next_generation(old: Json, new: Json) -> Json:
    """A Deployment's generation moves with its spec and its annotations, never with its status."""
    new = copy.deepcopy(new)
    was = old.get("metadata", {}).get("generation", 0)
    same = old.get("spec") == new.get("spec") and old.get("metadata", {}).get("annotations") == new[
        "metadata"
    ].get("annotations")
    new["metadata"]["generation"] = was if old and same else was + 1
    return new


def patched(thing: Json, ops: list[Json]) -> Json:
    """RFC 6902, as far as it is used here. A missing parent or member is an error, as in the RFC."""
    out: Json = json.loads(json.dumps(thing))
    for op in ops:
        parts = [p.replace("~1", "/").replace("~0", "~") for p in op["path"].split("/")[1:]]
        at: Any = out
        for p in parts[:-1]:
            if p not in at:
                raise ApiError(422, f"the path {op['path']} does not exist")
            at = at[p]
        if op["op"] == "replace" and parts[-1] not in at:
            raise ApiError(422, f"{op['path']} does not exist")
        assert op["op"] in ("add", "replace")
        at[parts[-1]] = copy.deepcopy(op["value"])
    return out
