"""Leader election on a Kubernetes Lease, with a number that only ever goes up.

The rules are those of Kubernetes' own controllers. Clocks of different machines are never compared: a
challenger waits until it has itself watched the same record stand still for the whole lease time, and
a leader stops, by its own clock, well before that.

A process that is paused at the wrong moment can still wake up believing that it leads. That is what
the epoch is for: it is written onto everything a leader changes, and a lower one is refused there.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from datetime import UTC, datetime

from .kube import Api, ApiError
from .workload import Json


class KubeLease:
    def __init__(
        self,
        api: Api,
        namespace: str,
        name: str,
        holder: str,
        *,
        ttl: float = 30.0,
        floor: Callable[[], int] = lambda: 0,
        clock: Callable[[], float] = time.monotonic,
        now: Callable[[], float] = time.time,
    ) -> None:
        self._api, self._name, self.holder, self.ttl = api, name, holder, ttl
        self._path = f"/apis/coordination.k8s.io/v1/namespaces/{namespace}/leases"
        self._floor = floor  # the highest epoch found on anything in the cluster
        self._clock, self._now = clock, now
        self._held: tuple[int, float] | None = None  # epoch, and when it was last confirmed
        self._seen: tuple[object, ...] = ()
        self._seen_at = 0.0

    def epoch(self, _: float = 0.0) -> int | None:
        """Our number while we lead, else nothing. Asked by the control loop before it does anything."""
        held = self._held
        return held[0] if held and self._clock() - held[1] < self.ttl * 2 / 3 else None

    def poll(self) -> None:
        """Renew what is ours, or see whether it is free. Runs on another thread every few seconds."""
        started = self._clock()
        try:
            lease = self._api("GET", f"{self._path}/{self._name}")
        except ApiError as error:
            if error.status != 404:
                raise
            # Nobody has led yet, or somebody deleted the Lease. The count must not start again.
            self._write("POST", self._path, {}, self._floor() + 1, started)
            return
        spec = lease.get("spec") or {}
        number, floor = spec.get("leaseTransitions") or 0, self._floor()
        if spec.get("holderIdentity") == self.holder:
            number = number if number >= floor else floor + 1
        elif self._is_free(spec, started):
            number = max(number, floor) + 1
        else:
            self._held = None
            return
        self._write("PUT", f"{self._path}/{self._name}", lease, number, started)

    def _is_free(self, spec: Json, now: float) -> bool:
        record = (spec.get("holderIdentity"), spec.get("renewTime"), spec.get("leaseTransitions"))
        if record != self._seen:
            self._seen, self._seen_at = record, now
        return not record[0] or now - self._seen_at > (spec.get("leaseDurationSeconds") or self.ttl)

    def _write(self, method: str, path: str, lease: Json, number: int, started: float) -> None:
        at = datetime.fromtimestamp(self._now(), UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        old = lease.get("spec") or {}
        ours = old.get("holderIdentity") == self.holder
        body = {
            "apiVersion": "coordination.k8s.io/v1",
            "kind": "Lease",
            "metadata": lease.get("metadata") or {"name": self._name},  # its resourceVersion guards the PUT
            "spec": {
                "holderIdentity": self.holder,
                "leaseDurationSeconds": round(self.ttl),
                "acquireTime": old.get("acquireTime", at) if ours else at,
                "renewTime": at,
                "leaseTransitions": number,
            },
        }
        try:
            self._api(method, path, body)
        except ApiError as error:
            self._held = None
            if error.status != 409:  # 409: somebody else was quicker, which is fine
                raise
        else:
            self._held = (number, started)

    def release(self) -> None:
        """Hand over at once on a clean shutdown, instead of making the next one wait."""
        held, self._held = self._held, None
        if held:
            lease = self._api("GET", f"{self._path}/{self._name}")
            if lease["spec"].get("holderIdentity") == self.holder:
                lease["spec"]["holderIdentity"] = ""
                self._api("PUT", f"{self._path}/{self._name}", lease)
