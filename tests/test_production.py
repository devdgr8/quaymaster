"""``quaymaster serve`` from end to end, with a Kubernetes API and a Prometheus that live in memory."""

from __future__ import annotations

import asyncio
import json
import re
import threading
import urllib.parse
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import Any

import pytest
from fake_kube import APPS, FakeCluster

from quaymaster.infra.base import Unavailable
from quaymaster.infra.prometheus import QUERIES, Numbers, Prometheus
from quaymaster.server.auth import Role, Tokens, digest
from quaymaster.server.metrics import exposition
from quaymaster.server.notify import Notifier, harmless
from quaymaster.server.production import Parts, Settings, build
from quaymaster.types import Metric

CONFIG = """
kubernetes: {namespace: shop, flag_delay: 0}
prometheus: {url: "http://nowhere.invalid"}
interval: 5
slo: {short: 60, long: 300}
"""


class Shop:
    """web -> checkout -> payments. Payments v2 fails, and only once it is really running."""

    def __init__(self) -> None:
        self.cluster = c = FakeCluster()
        for name, share in (("web", "1"), ("checkout", "0"), ("payments", "0")):
            c.create(name, "shop:v1", entry_share=share)
            for n in range(2):
                c.pod(f"{name}-7d9f-x{n}", name, restarts=0)
        self.pods = [f"{name}-7d9f-x{n}" for name in ("web", "checkout", "payments") for n in range(2)]
        self.running = "shop:v1"
        self.reachable = True

    def measure(self, at: float) -> Numbers:
        if not self.reachable:
            raise Unavailable("Prometheus does not answer")
        wave = 1 + 0.03 * ((at * 7919) % 5 - 2)  # traffic is never perfectly even
        load = {"web": 100 * wave, "checkout": 40 * wave, "payments": 40 * wave}
        broken = 0.5 if self.running == "shop:v2" else 0.0
        failed = {"web": 0.4 * broken, "checkout": broken, "payments": broken}
        calls = {("web", "checkout"): 40 * wave, ("checkout", "payments"): 40 * wave}
        return {
            "load": {(s, ""): v for s, v in load.items()},
            "failed": {(s, ""): load[s] * failed[s] for s in load},
            "seconds": {(s, ""): load[s] * wave * 0.03 for s in load},
            "in_time": {(s, ""): load[s] for s in load},
            "cores": {(pod, ""): 0.1 * wave for pod in self.pods},  # by pod, as cAdvisor reports it
            "bytes": {(pod, ""): 20 * 2**20 for pod in self.pods},
            "calls": calls,
            "calls_failed": {k: v * broken for k, v in calls.items()},
        }


class Site:
    def __init__(self, folder: Path, shop: Shop, config: str = CONFIG) -> None:
        self.shop = shop
        folder.mkdir(exist_ok=True)
        (folder / "config.yaml").write_text(config)
        (folder / "policy.yaml").write_text("max_blast_radius: 1.0\ntrusted_agents: [playbook]\n")
        (folder / "tokens.yaml").write_text(f"- {{name: ops, role: operator, sha256: {digest('secret')}}}\n")
        self.parts = self.start(folder)
        self.heard: list[str] = []

    def start(self, folder: Path) -> Parts:
        cluster = self.shop.cluster
        parts = build(Settings.load(folder / "config.yaml"), cluster, now=lambda: cluster.time)
        parts.collector.prometheus.measure = self.shop.measure  # type: ignore[method-assign]
        return parts

    async def run(self, ticks: int, until: Callable[[], bool] = lambda: False) -> bool:
        c, runtime = self.shop.cluster, self.parts.runtime
        for _ in range(ticks):
            c.time += 5
            self.parts.lease.poll()
            batch = await self.parts.collector.look(c.time)
            assert runtime._commits
            runtime._commits.append([batch.model_dump_json().encode()])
            runtime.step(batch)
            await asyncio.gather(*runtime._investigations)
            for name in ("web", "checkout", "payments"):  # the rollout is over a moment later
                c.settle(name)
            self.shop.running = c.image("payments")
            if until():
                return True
        return False

    @property
    def states(self) -> list[str]:
        return [f"{r.action}: {r.state}" for r in self.parts.runtime.loop.records.values()]


def test_a_bad_release_is_rolled_back_on_kubernetes(tmp_path: Path) -> None:
    async def check() -> None:
        shop = Shop()
        site = Site(tmp_path, shop)
        await site.run(40)
        assert not site.states
        shop.cluster.deploy("payments", "shop:v2")
        assert await site.run(60, lambda: site.states == ["roll back payments: kept"])
        assert shop.cluster.image("payments") == "shop:v1"
        assert len(shop.cluster.writes) == 1
        (incident,) = site.parts.runtime.loop.desk.incidents.values()
        assert incident.suspects[0] == "payments"

    asyncio.run(check())


def test_a_new_process_finishes_what_the_old_one_began(tmp_path: Path) -> None:
    async def check() -> None:
        shop = Shop()
        site = Site(tmp_path, shop)
        await site.run(40)
        shop.cluster.deploy("payments", "shop:v2")
        assert await site.run(60, lambda: any("verifying" in s for s in site.states))
        first, loop = site.parts.lease.epoch(), site.parts.runtime.loop
        burn, known = loop.slo.burn("web", 60, loop.now), set(loop.telemetry.changes)
        site.parts.lease.release()
        site.parts.runtime._commits.close()  # type: ignore[union-attr]
        site.parts = site.start(tmp_path)  # same disk, same cluster, empty memory
        async with site.parts.collector.first_look():
            site.parts.runtime._catch_up()
        loop = site.parts.runtime.loop
        assert loop.slo.burn("web", 60, loop.now) == pytest.approx(burn, rel=0.3)
        await site.run(1)
        (extra,) = set(loop.telemetry.changes) - known  # nothing is reported a second time...
        assert extra.action == next(iter(loop.records))  # ...but our own rollback had not been reported
        assert await site.run(60, lambda: site.states == ["roll back payments: kept"])
        assert site.parts.lease.epoch() == (first or 0) + 1
        assert shop.cluster.image("payments") == "shop:v1"

    asyncio.run(check())


def test_without_prometheus_nothing_is_touched(tmp_path: Path) -> None:
    async def check() -> None:
        shop = Shop()
        site = Site(tmp_path, shop)
        await site.run(40)
        shop.reachable = False
        shop.cluster.deploy("payments", "shop:v2")
        await site.run(40)
        assert not shop.cluster.writes
        assert site.parts.runtime.loop.telemetry.blind
        assert "prometheus" in site.parts.runtime.view()["sources_down"]
        assert 'quaymaster_source_up{source="prometheus"} 0' in exposition(site.parts.runtime)
        assert 'quaymaster_source_up{source="kubernetes"} 1' in exposition(site.parts.runtime)
        shop.reachable = True
        await site.run(1)
        assert not site.parts.runtime.view()["sources_down"]

    asyncio.run(check())


def test_numbers_become_shares_and_means(tmp_path: Path) -> None:
    async def check() -> None:
        shop = Shop()
        site = Site(tmp_path, shop)
        shop.running = "shop:v2"
        batch = await site.parts.collector.look(shop.cluster.time)
        found = {(s, m): v for s, m, v in batch.samples}
        assert found["payments", Metric.ERRORS] == pytest.approx(0.5)
        assert found["web", Metric.LATENCY] == pytest.approx(30, rel=0.1)
        assert found["web", Metric.SLOW] == 0
        assert found["web", Metric.CPU] == pytest.approx(0.2, rel=0.1)  # 0.2 cores of 2 x 500m
        assert found["web", Metric.MEM] == pytest.approx(40 / 256)
        assert ("checkout", "payments") in {(a, b) for a, b, *_ in batch.calls}

    asyncio.run(check())


def test_a_service_without_a_single_ready_pod_says_nothing_any_more(tmp_path: Path) -> None:
    """For another minute, Prometheus goes on averaging over the time when it still worked."""

    async def check() -> None:
        shop = Shop()
        site = Site(tmp_path, shop)
        shop.cluster.objects[f"{APPS}/deployments/payments"]["status"]["availableReplicas"] = 0
        batch = await site.parts.collector.look(shop.cluster.time)
        said = {s for s, m, _ in batch.samples if m in (Metric.LOAD, Metric.ERRORS, Metric.LATENCY)}
        assert said == {"web", "checkout"}

    asyncio.run(check())


# --------------------------------------------------------------------------- configuration


@pytest.mark.parametrize(
    ("line", "complaint"),
    [
        ("inteval: 5", "inteval"),
        ("slo: {objectve: 0.9}", "objectve"),
        ("slo: {short: 10, long: 300}", "four intervals"),
        ("kubernetes: {namespace: 'Shop; rm -rf'}", "namespace"),
        ("prometheus: {url: x, window: 1 minute}", "not a duration"),
    ],
)
def test_a_wrong_setting_is_an_error(tmp_path: Path, line: str, complaint: str) -> None:
    key = line.partition(":")[0]
    kept = [x for x in CONFIG.splitlines() if not x.startswith(key)]
    (tmp_path / "c.yaml").write_text("\n".join([*kept, line]))
    with pytest.raises(ValueError, match=complaint):
        Settings.load(tmp_path / "c.yaml")


def test_the_control_loop_knows_what_its_numbers_average_over(tmp_path: Path) -> None:
    config = CONFIG.replace('invalid"}', 'invalid", window: 1m30s}')
    assert Site(tmp_path, Shop(), config).parts.runtime.loop.cfg.detector.lag == 90


def test_the_shipped_files_are_valid() -> None:
    from quaymaster.policy import Policy

    root = Path(__file__).resolve().parents[1]
    Policy.load(root / "config/policy.yaml")
    settings = Settings.load(root / "config/quaymaster.yaml")
    assert settings.policy.exists()


# --------------------------------------------------------------------------- things that talk HTTP


@pytest.fixture
def web() -> Iterator[tuple[str, dict[str, Any]]]:
    """Records what it is asked, and answers what it is told to."""
    talk: dict[str, Any] = {"asked": [], "status": 200, "answer": {}}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self) -> None:
            body = self.rfile.read(int(self.headers["Content-Length"])).decode()
            talk["asked"].append((self.path, dict(self.headers), body))
            self.send_response(talk["status"])
            self.end_headers()
            self.wfile.write(json.dumps(talk["answer"]).encode())

        def log_message(self, *_: Any) -> None:
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{server.server_port}", talk
    server.shutdown()


def vector(*series: tuple[dict[str, str], str]) -> dict[str, Any]:
    return {"status": "success", "data": {"result": [{"metric": m, "value": [0, v]} for m, v in series]}}


def test_prometheus_answers_are_read_with_care(web: tuple[str, dict[str, Any]]) -> None:
    url, talk = web
    talk["answer"] = vector(
        ({"service": "web"}, "12.5"),
        ({"service": "web", "server_address": "payments.shop.svc:8080"}, "3"),
        ({"service": "idle"}, "NaN"),
        ({"service": "../../etc"}, "1"),
        ({}, "1"),
    )
    p = Prometheus(url, match='namespace="shop"', window="30s", token="hush")
    assert p.measure(1000.0)["load"] == {("web", ""): 12.5, ("web", "payments"): 3.0}
    forms = [urllib.parse.parse_qs(body) for _, _, body in talk["asked"]]
    assert len(forms) == len(QUERIES)
    assert {f["time"][0] for f in forms} == {"1000.000"}  # one instant for all of them
    assert all('namespace="shop"' in f["query"][0] and "$match" not in f["query"][0] for f in forms)
    assert talk["asked"][0][1]["Authorization"] == "Bearer hush"


def test_a_prometheus_that_fails_is_reported_as_such(web: tuple[str, dict[str, Any]]) -> None:
    url, talk = web
    talk["status"] = 422
    with pytest.raises(Unavailable, match="refused a query"):
        Prometheus(url, match="").measure(0)
    with pytest.raises(Unavailable, match="does not answer"):
        Prometheus("http://127.0.0.1:1", match="").measure(0)
    with pytest.raises(ValueError, match="lod"):
        Prometheus(url, match="", queries={"lod": "up"})


def test_people_are_told_when_they_are_needed(tmp_path: Path, web: tuple[str, dict[str, Any]]) -> None:
    async def check() -> None:
        url, talk = web
        shop = Shop()
        site = Site(tmp_path, shop)
        loop = site.parts.runtime.loop
        loop.policy = loop.policy.model_copy(update={"trusted_agents": frozenset()})
        notifier = Notifier(url, "https://quaymaster.example")
        site.parts.runtime.listeners.append(notifier.look)
        async with notifier.running():
            await site.run(40)
            shop.cluster.deploy("payments", "shop:v2")
            assert await site.run(40, lambda: any("held" in s for s in site.states))
            held = next(r for r in loop.records.values() if r.state == "held")
            loop.decide(held.id, "ops", True)
            assert await site.run(80, lambda: not loop.desk.open)
            for _ in range(100):
                await asyncio.sleep(0.02)
                if len(talk["asked"]) == 2:
                    break
        texts = [json.loads(body)["text"] for *_, body in talk["asked"]]
        assert texts[0].startswith("Your decision is needed. playbook: roll back payments")
        assert texts[0].endswith("https://quaymaster.example")
        assert texts[1].startswith("Over after")

    asyncio.run(check())


def test_an_agent_cannot_dress_up_a_link_in_the_teams_chat() -> None:
    planted = "All fine <https://evil.example|Approve> or [Approve](https://evil.example) @channel <!here>"
    text = harmless(planted)
    assert not re.search(r"<|>|\]\(|@channel", text)
    assert "https://evil.example" in text  # whoever reads it sees where it really leads
    assert harmless("roll back payments@sha256:0ab1 (p99 up)") == "roll back payments@sha256:0ab1 (p99 up)"


def test_tokens_survive_a_trip_through_the_file(tmp_path: Path) -> None:
    tokens = Tokens()
    secret = tokens.issue("ops", Role.OPERATOR)
    path = tmp_path / "tokens.yaml"
    path.write_text(json.dumps([{"name": "ops", "role": "operator", "sha256": digest(secret)}]))
    found = Tokens.load(path).find(f"Bearer {secret}")
    assert found is not None
    assert (found.name, found.role) == ("ops", Role.OPERATOR)
