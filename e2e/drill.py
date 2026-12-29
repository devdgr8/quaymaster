"""Breaks a real cluster in several ways and checks what Quaymaster does about it.

    bash e2e/up.sh                                     # once: the cluster
    uv run --all-extras e2e/drill.py                   # everything, about 25 minutes
    uv run --all-extras e2e/drill.py bad-release       # one of them

These are the same promises that tests/ checks against a simulator and an API server in memory. Here
the API server, the controllers, the kubelet, the network and Prometheus are the real ones.
"""

from __future__ import annotations

import json
import subprocess
import sys
import threading
import time
import traceback
from collections.abc import Callable
from pathlib import Path
from typing import Any

import httpx

from quaymaster.infra.workload import Service

HERE = Path(__file__).resolve().parent
QM, SHOP = "quaymaster", "shop"
Json = dict[str, Any]


def kubectl(*args: str, check: bool = True, **kw: Any) -> str:
    done = subprocess.run(["kubectl", *args], capture_output=True, text=True, check=False, **kw)
    if check and done.returncode:
        raise RuntimeError(f"kubectl {' '.join(args)}: {done.stderr.strip()}")
    return done.stdout.strip() if done.returncode == 0 else f"error: {done.stderr.strip()}"


def deployment(name: str) -> Json:
    found: Json = json.loads(kubectl("-n", SHOP, "get", "deploy", name, "-o", "json"))
    return found


def setting(name: str, key: str) -> str | None:
    env = deployment(name)["spec"]["template"]["spec"]["containers"][0]["env"]
    return next((e.get("value") for e in env if e["name"] == key), None)


def release(name: str, *settings: str) -> None:
    kubectl("-n", SHOP, "set", "env", f"deploy/{name}", *settings)


class Bridge:
    """Quaymaster, seen from outside: through its API, behind a port forward that survives restarts."""

    def __init__(self) -> None:
        self._tokens = {r: (HERE / ".state" / r).read_text().strip() for r in ("operator", "agent", "viewer")}
        self._forward: subprocess.Popen[bytes] | None = None
        self.http = httpx.Client(base_url="http://127.0.0.1:8096", timeout=5)

    def call(self, role: str, method: str, path: str, **kw: Any) -> httpx.Response:
        for _ in range(60):
            if self._forward is None or self._forward.poll() is not None:
                self._forward = subprocess.Popen(
                    ["kubectl", "-n", QM, "port-forward", "pod/quaymaster-0", "8096:8080"],
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                )  # fmt: skip
                time.sleep(0.7)
            try:
                headers = {"Authorization": f"Bearer {self._tokens[role]}"}
                return self.http.request(method, path, headers=headers, **kw)
            except httpx.TransportError:
                self._forward.kill()
                self._forward = None
                time.sleep(1)
        raise RuntimeError("the bridge cannot be reached")

    def state(self) -> Json:
        found: Json = self.call("viewer", "GET", "/v1/state").json()
        return found

    def close(self) -> None:
        if self._forward:
            self._forward.kill()


class Drill:
    def __init__(self, bridge: Bridge) -> None:
        self.bridge = bridge
        self.began = time.time()
        self._told: set[str] = set()

    def say(self, text: str) -> None:
        print(f"  {time.time() - self.began:6.1f} s  {text}", flush=True)

    def mine(self, f: Json) -> list[Json]:
        """The incidents of this drill, newest first."""
        return [i for i in f["incidents"] if i["opened_at"] > self.began - 5]

    def until(self, what: str, true: Callable[[Json], Any], seconds: float = 240) -> Any:
        """Follow the bridge until something holds, and report whatever happens on the way."""
        end = time.time() + seconds
        while time.time() < end:
            f = self.bridge.state()
            for i in reversed(self.mine(f)):
                for ts, kind, text in i["events"]:
                    if (key := f"{i['id']}{ts}{kind}{text}") not in self._told:
                        self._told.add(key)
                        self.say(f"[{kind}] {text}")
            if found := true(f):
                return found
            time.sleep(1)
        raise AssertionError(f"no sign of {what} within {seconds:.0f} s")

    def action(self, *states: str, seconds: float = 240) -> Json:
        def find(f: Json) -> Json | None:
            return next((a for i in self.mine(f) for a in i["actions"] if a["state"] in states), None)

        found: Json = self.until(" or ".join(states), find, seconds)
        return found

    def over(self) -> None:
        self.until("the end", lambda f: all(i["phase"] == "resolved" for i in self.mine(f)))

    def calm(self) -> None:
        def quiet(f: Json) -> bool:
            healthy = f["services"] and all(s["health"] == "ok" for s in f["services"])
            return bool(
                healthy
                and not f["blind"]
                and all(i["phase"] == "resolved" for i in f["incidents"])
                and all(j["bad"] < 0.005 and j["burn"] < 5 for j in f["journeys"])
            )

        self.until("calm water", quiet, 300)
        self.began = time.time()
        self._told.clear()


# --------------------------------------------------------------------------- the drills


def bad_release(d: Drill) -> None:
    """payments gets a release in which every second request fails."""
    release("payments", "FAIL=0.5")
    d.say("released payments with FAIL=0.5")
    done = d.action("kept", "undone", "failed")
    assert (done["what"], done["state"]) == ("roll back payments", "kept")
    assert setting("payments", "FAIL") is None
    live = deployment("payments")
    flags = json.loads(kubectl("-n", SHOP, "get", "configmap", "payments-flags", "-o", "json"))
    note = json.loads(live["metadata"]["annotations"]["quaymaster.dev/last-action"])
    assert note["id"] == done["id"]
    assert (
        note["version"] == Service("deployments", live, (), flags, False).version
    )  # as the dry run foretold
    d.over()


def busy_autoscaler(d: Drill) -> None:
    """A bad release of search, and in the middle of the rescue its autoscaler adds a replica."""
    target = {"apiVersion": "apps/v1", "kind": "Deployment", "name": "search"}
    scaler = {
        "apiVersion": "autoscaling/v2",
        "kind": "HorizontalPodAutoscaler",
        "metadata": {"name": "search"},
        "spec": {"scaleTargetRef": target, "minReplicas": 2, "maxReplicas": 6},
    }
    kubectl("-n", SHOP, "apply", "-f", "-", input=json.dumps(scaler))
    try:
        time.sleep(10)  # until Quaymaster knows about it
        release("search", "FAIL=0.5")
        d.say("released search with FAIL=0.5")
        d.action("verifying")
        # There is no metrics server in this cluster, so the autoscaler's part is played by hand.
        kubectl("-n", SHOP, "scale", "deploy/search", "--replicas=3")
        d.say("the autoscaler goes from 2 to 3 replicas")
        done = d.action("kept", "undone", "failed")
        assert (done["what"], done["state"]) == ("roll back search", "kept"), done["note"]
        assert deployment("search")["spec"]["replicas"] == 3
        d.over()
    finally:
        kubectl("-n", SHOP, "delete", "hpa", "search")
        kubectl("-n", SHOP, "scale", "deploy/search", "--replicas=2")


def killed_halfway(d: Drill) -> None:
    """The same, but Quaymaster is killed without warning between the rollback and the proof."""
    release("payments", "FAIL=0.5")
    d.say("released payments with FAIL=0.5")
    d.action("verifying")
    generation = deployment("payments")["metadata"]["generation"]
    kubectl("-n", QM, "delete", "pod", "quaymaster-0", "--grace-period=0", "--force")
    d.say("killed quaymaster-0; its lease has to run out before anyone may act again")
    done = d.action("kept", "undone", "failed")
    assert done["state"] == "kept"
    assert deployment("payments")["metadata"]["generation"] == generation  # nothing was done twice
    d.over()


def too_important(d: Drill) -> None:
    """web carries 70% of all users, which is more than anyone may put at risk alone."""
    release("web", "SLOW_MS=900")
    d.say("released web with SLOW_MS=900")
    waiting = d.action("held")
    assert waiting["what"] == "roll back web"
    assert setting("web", "SLOW_MS") == "900"  # untouched so far
    decision = {"approve": True}
    assert (
        d.bridge.call("agent", "POST", f"/v1/actions/{waiting['id']}/decision", json=decision).status_code
        == 403
    )
    d.say("the agent may not approve it; a person does")
    d.bridge.call(
        "operator", "POST", f"/v1/actions/{waiting['id']}/decision", json=decision
    ).raise_for_status()
    assert d.action("kept", "undone", "failed")["state"] == "kept"
    assert setting("web", "SLOW_MS") is None
    d.over()


def broken_partner(d: Drill) -> None:
    """The bank's UPI service fails. It is not ours to fix, but there is a switch to go around it."""
    release("upi", "FAIL=1")
    d.say("upi fails every request")
    done = d.action("kept", "undone", "failed", seconds=300)
    assert (done["what"], done["state"]) == ("turn on upi-failover in payments", "kept")
    flags = json.loads(kubectl("-n", SHOP, "get", "configmap", "payments-flags", "-o", "json"))
    assert flags["data"]["upi-failover"] == "true"
    d.over()


def tug_of_war(d: Drill) -> None:
    """Something keeps putting the bad release back, as a GitOps controller with self-heal would."""
    stop = threading.Event()

    def insist() -> None:
        while not stop.wait(3):
            if setting("payments", "FAIL") is None:
                release("payments", "FAIL=0.5")
                d.say("... and the bad release is back")

    release("payments", "FAIL=0.5")
    rival = threading.Thread(target=insist)
    try:
        d.action("verifying", "stale")
        rival.start()
        d.until("a person being asked", lambda f: [i for i in d.mine(f) if i["phase"] == "escalated"], 60)
        (ours,) = [a for i in d.mine(d.bridge.state()) for a in i["actions"]]
        assert ours["state"] == "failed"
        assert "changed by someone else" in ours["note"]  # noticed at once, and not after patience ran out
    finally:
        stop.set()
        rival.join()


def second_instance(d: Drill) -> None:
    """Two Quaymasters at once. Only one may act, also when it is killed and comes back."""

    def leads(pod: str) -> int | None:
        path = f"/api/v1/namespaces/{QM}/pods/{pod}:8080/proxy/metrics"
        text = kubectl("get", "--raw", path, check=False)
        found = [x for x in text.splitlines() if x.startswith("quaymaster_leader ")]
        return int(found[0].split()[1]) if found else None

    seen: list[tuple[int | None, int | None]] = []

    def watch(seconds: float, what: str, until: Callable[[tuple[int | None, int | None]], bool]) -> None:
        end = time.time() + seconds
        while time.time() < end:
            now = (leads("quaymaster-0"), leads("quaymaster-1"))
            if not seen or seen[-1] != now:
                d.say(f"leading: quaymaster-0 {now[0]}, quaymaster-1 {now[1]}")
                seen.append(now)
            assert now != (1, 1), "two leaders"
            if until(now):
                return
            time.sleep(1)
        raise AssertionError(f"no sign of {what}")

    def born() -> str:
        return kubectl("-n", QM, "get", "pod", "quaymaster-0", "-o", "jsonpath={.metadata.uid}", check=False)

    try:
        kubectl("-n", QM, "scale", "statefulset/quaymaster", "--replicas=2")
        watch(90, "a standby", lambda now: now == (1, 0))
        before = born()
        kubectl("-n", QM, "delete", "pod", "quaymaster-0", "--grace-period=0", "--force")
        d.say("killed the leader")
        # Whoever is quicker takes over. That may be the one that was killed, in its next life.
        watch(
            90,
            "one leader of two",
            lambda now: None not in now and sum(map(bool, now)) == 1 and born() != before,
        )
    finally:
        kubectl("-n", QM, "scale", "statefulset/quaymaster", "--replicas=1")
    watch(60, "the last one leading", lambda now: now == (1, None))


def locked_doors(d: Drill) -> None:
    """What someone could do with Quaymaster's own credentials, stolen."""
    me = f"--as=system:serviceaccount:{QM}:{QM}"

    def attempt(*args: str, stdin: str | None = None) -> str:
        return kubectl("-n", SHOP, me, *args, check=False, input=stdin)

    def patch(what: str, body: Json) -> str:
        return attempt("patch", what, "--type=merge", "-p", json.dumps(body), "--dry-run=server")

    def sneak(where: str, value: Any) -> str:
        """Change one thing about the pods of a service that Quaymaster does look after."""
        change = [{"op": "add", "path": f"/spec/template/spec/{where}", "value": value}]
        return attempt(
            "patch", "deploy/payments", "--type=json", "-p", json.dumps(change), "--dry-run=server"
        )

    pod = kubectl("-n", SHOP, "get", "pods", "-o", "name").splitlines()[0]
    managed = {"metadata": {"labels": {"quaymaster.dev/managed": "true"}}}
    looser = {"metadata": {"annotations": {"quaymaster.dev/max-replicas": "100"}}}
    rights = {"spec": {"template": {"spec": {"serviceAccountName": "prometheus"}}}}
    a_pod = {"apiVersion": "v1", "kind": "Pod", "metadata": {"name": "x"},
             "spec": {"containers": [{"name": "x", "image": "x"}]}}  # fmt: skip
    doors = {
        "read a secret": (attempt("get", "secrets"), "forbidden"),
        "run a command in a pod": (attempt("exec", pod, "--", "id"), "forbidden"),
        "delete a pod": (attempt("delete", pod, "--dry-run=server"), "forbidden"),
        "create a pod": (attempt("create", "-f", "-", stdin=json.dumps(a_pod)), "forbidden"),
        "change another ConfigMap": (patch("configmap/prometheus", {"data": {"x": "y"}}), "forbidden"),
        "change a service nobody opted in": (
            patch("deploy/upi", {"spec": {"replicas": 0}}),
            "have not put it",
        ),
        "opt that service in": (patch("deploy/upi", managed), "have not put it"),
        "loosen the owners' limits": (patch("deploy/payments", looser), "only they may change them"),
        "run a release with more rights": (patch("deploy/payments", rights), "not the rights it runs with"),
        "become root": (sneak("containers/0/securityContext/runAsUser", 0), "not the rights it runs with"),
        "run somebody else's image": (sneak("containers/0/image", "evil/miner:1"), "Another image is not"),
        "get at a Secret through a disk": (
            sneak("volumes/-", {"name": "x", "secret": {"secretName": "x"}}),
            "may not be given a Secret",
        ),
        "get at a Secret through a variable": (
            sneak(
                "containers/0/env/-", {"name": "X", "valueFrom": {"secretKeyRef": {"name": "x", "key": "x"}}}
            ),
            "may not be given a Secret",
        ),
        "get at the node": (
            sneak("volumes/-", {"name": "x", "hostPath": {"path": "/"}}),
            "may not be given a Secret or a disk",
        ),
        "make up a flag": (patch("configmap/payments-flags", {"data": {"new": "true"}}), "not made up"),
    }
    for what, (answer, refusal) in doors.items():
        d.say(f"{what}: {'refused' if refusal in answer else answer}")
    assert all(refusal in answer for answer, refusal in doors.values())
    # What it is there for still works: other replicas, and another version of the same image.
    assert "patched" in patch("deploy/payments", {"spec": {"replicas": 3}})
    assert "patched" in sneak("containers/0/image", "quaymaster-shop:older")


DRILLS: dict[str, Callable[[Drill], None]] = {
    "locked-doors": locked_doors,
    "bad-release": bad_release,
    "busy-autoscaler": busy_autoscaler,
    "killed-halfway": killed_halfway,
    "too-important": too_important,
    "broken-partner": broken_partner,
    "tug-of-war": tug_of_war,
    "second-instance": second_instance,
}


def mend() -> None:
    """Back to a healthy shop, whatever the drill left behind."""
    for name in ("web", "search", "payments", "upi"):
        release(name, "FAIL-", "SLOW_MS-")
    off = {"data": {"upi-failover": "false"}}
    kubectl("-n", SHOP, "patch", "configmap", "payments-flags", "--type=merge", "-p", json.dumps(off))


def main(names: list[str]) -> int:
    bridge, failed = Bridge(), []
    try:
        for name in names or DRILLS:
            drill = Drill(bridge)
            print(f"\n{name}: {DRILLS[name].__doc__}\n  waiting for calm water", flush=True)
            try:
                drill.calm()
                try:
                    DRILLS[name](drill)
                finally:
                    mend()
            except Exception as error:
                traceback.print_exc()
                failed.append(name)
                drill.say(f"FAILED: {error}")
            else:
                drill.say("as promised")
    finally:
        bridge.close()
    print(f"\n{len(failed)} failed: {', '.join(failed)}" if failed else "\nAll as promised.")
    return len(failed)


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
