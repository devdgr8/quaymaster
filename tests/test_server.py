"""The HTTP and MCP doors: who may do what, what is refused, and what survives a restart."""

from __future__ import annotations

import asyncio
import inspect
import json
import random
import re
import threading
import time
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest
import uvicorn

from quaymaster.commitlog import CommitLog
from quaymaster.control import ControlLoop, LoopConfig
from quaymaster.ds.merkle import verify_consistency, verify_inclusion
from quaymaster.policy import Policy
from quaymaster.server.app import STATIC, Limits, create_app
from quaymaster.server.auth import Principal, Role, Tokens, digest
from quaymaster.server.demo import CONFIG, Demo
from quaymaster.server.runtime import Assembler, Busy, Runtime
from quaymaster.sim.provider import SimProvider
from quaymaster.sim.scenarios import SCENARIOS
from quaymaster.sim.shop import build_shop
from quaymaster.store import State, Store
from quaymaster.telemetry import DetectorConfig
from quaymaster.types import Batch, Metric

ASKS = Policy(trusted_agents=frozenset())  # nobody is trusted, so everything waits for a person


class Site:
    """A server in this process, and one client per role."""

    def __init__(
        self, folder: Path | None = None, policy: Policy | None = None, limits: Limits | None = None
    ):
        self.world = build_shop(3)
        self.loop = ControlLoop(SimProvider(self.world), Store(), policy, CONFIG)
        commits = CommitLog(folder) if folder else None
        self.runtime = Runtime(self.loop, commits=commits, queue_limit=8)
        self.tokens = Tokens()
        self.token = {role: self.tokens.issue(f"{role}-1", role) for role in Role}
        self.app = create_app(self.runtime, self.tokens, limits=limits)

    @asynccontextmanager
    async def open(self) -> AsyncIterator[Site]:
        async with self.app.router.lifespan_context(self.app):
            yield self

    async def call(self, role: Role | None, method: str, path: str, **kw: Any) -> httpx.Response:
        headers = {"Content-Type": "application/json"}
        if role:
            headers["Authorization"] = f"Bearer {self.token[role]}"
        transport = httpx.ASGITransport(self.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test", headers=headers) as client:
            return await client.request(method, path, **kw)

    def sail(self, ticks: int) -> None:
        for _ in range(ticks):
            self.runtime.step(self.world.step())

    async def until_held(self) -> str:
        """Break something and wait for the agent's proposal."""
        self.sail(60)
        SCENARIOS["bad-deploy"].inject(self.world, random.Random(1))
        for _ in range(40):
            self.sail(1)
            await asyncio.sleep(0)
            for r in self.loop.records.values():
                if r.state is State.HELD:
                    return r.id
        raise AssertionError("nothing was proposed")


def body(batch: Batch) -> str:
    return batch.model_dump_json()


# ------------------------------------------------------------------ who may do what


def test_every_door_is_locked_and_opens_only_for_the_right_role() -> None:
    readers = {Role.VIEWER, Role.AGENT, Role.OPERATOR}
    doors: list[tuple[str, str, set[Role]]] = [
        ("GET", "/v1/state", readers),
        ("GET", "/v1/trust", readers),
        ("GET", "/v1/audit", readers),
        ("GET", "/v1/audit/inclusion/0", readers),
        ("GET", "/v1/audit/consistency?old=1", readers),
        ("GET", "/v1/me", set(Role)),
        ("POST", "/v1/telemetry", {Role.INGEST}),
        ("POST", "/v1/tools/list_incidents", {Role.AGENT}),
        ("POST", "/v1/actions/x/decision", {Role.OPERATOR}),
        ("POST", "/mcp/", {Role.AGENT}),
    ]

    async def check() -> None:
        async with Site().open() as site:
            listed = {r.path for r in site.app.routes if getattr(r, "path", "").startswith("/v1")}
            assert len(listed) == len([d for d in doors if d[1].startswith("/v1")]) + 1  # plus /v1/events
            for method, path, allowed in doors:
                assert (await site.call(None, method, path, json={})).status_code == 401, path
                for role in Role:
                    status = (await site.call(role, method, path, json={})).status_code
                    assert (status == 403) == (role not in allowed), (role, path, status)

    asyncio.run(check())


def test_a_wrong_token_is_a_wrong_token() -> None:
    tokens = Tokens()
    token = tokens.issue("ci", Role.AGENT)
    assert tokens.find(f"Bearer {token}") == Principal("ci", Role.AGENT)
    for bad in (
        None,
        "",
        "Bearer",
        "Bearer ",
        f"Basic {token}",
        token,
        f"Bearer {token}x",
        f"Bearer {digest(token)}",
    ):
        assert tokens.find(bad) is None


def test_nobody_can_take_a_name_the_gate_trusts() -> None:
    for name in ("playbook", "claude", "quaymaster"):
        with pytest.raises(ValueError, match="belong to the system"):
            Tokens().issue(name, Role.AGENT)
    tokens = Tokens()
    tokens.issue("ci", Role.AGENT)
    with pytest.raises(ValueError, match="share a name"):
        tokens.issue("ci", Role.OPERATOR)


def test_no_handler_runs_on_another_thread() -> None:
    """The control loop has no locks because nothing else runs while it does. A plain ``def`` handler
    would be run by a thread pool and break that without any error."""
    for route in Site().app.routes:
        endpoint = getattr(route, "endpoint", None)
        if endpoint and getattr(route, "path", "").startswith(("/v1", "/metrics", "/readyz", "/healthz")):
            assert inspect.iscoroutinefunction(endpoint), route
            for dependency in route.dependant.dependencies:  # type: ignore[attr-defined]
                assert inspect.iscoroutinefunction(dependency.call), route


def test_every_address_in_the_documentation_is_served() -> None:
    root = Path(__file__).resolve().parents[1]
    served = {re.sub(r"{\w+}", "*", getattr(r, "path", "").rstrip("/")) for r in Site().app.routes}
    pages = [root / "README.md", *(root / "docs").rglob("*.md"), *(root / "deploy").rglob("*.yaml")]
    pattern = re.compile(r"(?<![\w.-])/(?:v1/[\w{}/-]+|healthz|livez|readyz|metrics|mcp)(?![\w-])")
    named = {
        (page.name, re.sub(r"{\w+}", "*", path))
        for page in pages
        for path in pattern.findall(page.read_text())
    }
    assert len(named) > 5
    assert not {(page, path) for page, path in named if path not in served}


def test_words_from_outside_cannot_become_code_in_the_browser() -> None:
    """Agents and log lines write text that operators read. The page never turns text into markup, and
    if it ever did, the browser would still run nothing that does not come from this server."""
    turns_text_into_code = re.compile(
        r"innerHTML|outerHTML|insertAdjacentHTML|document\.write|\beval\(|new Function|srcdoc|javascript:"
    )
    scripts = list(STATIC.glob("*.js"))
    assert scripts
    for script in scripts:
        assert not turns_text_into_code.search(script.read_text()), script.name
    page = asyncio.run(Site().call(None, "GET", "/"))
    allowed = page.headers["content-security-policy"]
    assert "default-src 'none'; script-src 'self';" in allowed
    assert "unsafe" not in allowed


# ------------------------------------------------------------------ people decide


def test_a_person_approves_and_it_is_done() -> None:
    async def check() -> None:
        async with Site(policy=ASKS).open() as site:
            held = await site.until_held()
            path = f"/v1/actions/{held}/decision"
            assert (await site.call(Role.AGENT, "POST", path, json={"approve": True})).status_code == 403
            answer = await site.call(Role.OPERATOR, "POST", path, json={"approve": True})
            assert answer.json()["state"] == "cleared"
            assert answer.json()["decided_by"] == "operator-1"
            again = await site.call(Role.OPERATOR, "POST", path, json={"approve": True})
            assert again.status_code == 409
            site.sail(60)
            assert site.loop.records[held].state is State.KEPT

    asyncio.run(check())


def test_a_person_says_no() -> None:
    async def check() -> None:
        async with Site(policy=ASKS).open() as site:
            held = await site.until_held()
            path = f"/v1/actions/{held}/decision"
            assert (await site.call(Role.OPERATOR, "POST", path, json={"approve": False})).json()[
                "state"
            ] == "denied"
            site.sail(10)
            assert not site.loop.provider.writes  # type: ignore[attr-defined]

    asyncio.run(check())


def test_an_outside_agent_over_plain_http() -> None:
    async def check() -> None:
        async with Site(policy=ASKS).open() as site:
            await site.until_held()

            async def tool(name: str, **args: Any) -> httpx.Response:
                return await site.call(Role.AGENT, "POST", f"/v1/tools/{name}", json=args)

            incident = (await tool("list_incidents")).json()["incidents"][0]["incident"]
            suspects = (await tool("rank_causes", incident=incident)).json()["suspects"]
            assert suspects[0]["service"] == "payments"
            assert (await tool("inspect_service", incident=incident)).status_code == 422
            assert (await tool("rank_causes", incident="inc-0")).status_code == 422
            change = {"kind": "scale", "service": "payments", "replicas": 900}
            evidence = [suspects[0]["evidence_id"]]
            wild = await tool("propose_action", incident=incident, reason="", evidence=evidence, **change)
            assert wild.json()["verdict"] == "refused"
            assert [r.agent for r in site.loop.records.values()][-1] == "agent-1"  # from the token

    asyncio.run(check())


@pytest.mark.parametrize(
    ("tool", "args", "says"),
    [
        ("search_memory", {"query": 5}, "query has to be of type string"),
        ("search_memory", {"query": "x" * 2001}, "longer than 2000"),
        ("search_memory", {"query": "x", "limit": 10**9}, "no argument called limit"),
        ("inspect_service", {"service": ["web"]}, "service has to be of type string"),
        ("propose_action", {"kind": "scale", "service": "web", "replicas": True}, "replicas has to be"),
        ("propose_action", {"kind": "restart", "service": "web", "evidence": ["x" * 999]}, "evidence.0"),
        ("propose_action", {"kind": "restart", "service": "web", "evidence": [["E1"]]}, "evidence.0"),
        ("sudo", {}, "no tool called sudo"),
    ],
)
def test_a_mistake_is_answered_with_what_is_wrong(tool: str, args: dict[str, Any], says: str) -> None:
    """Nobody else checks what an outside agent sends."""

    async def check() -> None:
        async with Site(policy=ASKS).open() as site:
            await site.until_held()
            incident = site.loop.desk.open[0].id
            filled = {"reason": "", "evidence": [], **args} if tool == "propose_action" else args
            answer = await site.call(
                Role.AGENT, "POST", f"/v1/tools/{tool}", json={"incident": incident, **filled}
            )
            assert answer.status_code == 422
            assert says in answer.json()["detail"]

    asyncio.run(check())


def test_an_agent_that_never_stops_is_stopped() -> None:
    """Whatever an agent looks up stays with the incident, so an endless one would slow down the watch."""

    async def check() -> None:
        async with Site(policy=ASKS.model_copy(update={"calls_per_incident": 10})).open() as site:
            await site.until_held()
            incident = site.loop.desk.open[0]
            other = site.tokens.issue("another-agent", Role.AGENT)

            async def ask(tool: str, **args: Any) -> int:
                path, args = f"/v1/tools/{tool}", {"incident": incident.id, **args}
                return (await site.call(Role.AGENT, "POST", path, json=args)).status_code

            assert [await ask("rank_causes") for _ in range(12)] == [200] * 10 + [422] * 2
            assert await ask("read_incident") == 200  # how it goes on may always be asked
            assert sum(e.kind == "agent.step" for e in incident.events) == 10
            site.token[Role.AGENT] = other
            assert await ask("rank_causes") == 200

    asyncio.run(check())


def test_nobody_can_keep_the_only_thread_busy() -> None:
    async def check() -> None:
        async with Site(limits=Limits(requests_per_second=1, request_burst=5)).open() as site:
            answers = [await site.call(Role.VIEWER, "GET", "/v1/state") for _ in range(7)]
            assert [a.status_code for a in answers] == [200] * 5 + [429] * 2
            assert int(answers[-1].headers["Retry-After"]) >= 1
            assert (await site.call(Role.OPERATOR, "GET", "/v1/state")).status_code == 200
            flood = [(await site.call(Role.AGENT, "POST", "/mcp/", json={})).status_code for _ in range(7)]
            assert flood[-2:] == [429] * 2

    asyncio.run(check())


# ------------------------------------------------------------------ telemetry in


def test_telemetry_is_stored_before_it_is_acknowledged_and_survives_a_restart(tmp_path: Path) -> None:
    async def first() -> list[Batch]:
        sent = []
        async with Site(tmp_path).open() as site:
            for _ in range(80):
                sent.append(site.world.step())
                answer = await site.call(Role.INGEST, "POST", "/v1/telemetry", content=body(sent[-1]))
                assert answer.status_code == 202, answer.text
            assert answer.json() == {"offset": 79}
        return sent

    async def second(sent: list[Batch]) -> None:
        site = Site(tmp_path)
        async with site.open():
            t = site.loop.telemetry
            assert t.normal("payments", "latency") is not None  # type: ignore[arg-type]
            assert site.loop.now == sent[-2].ts  # the last interval waits for its other half
            assert not site.loop.records

    asyncio.run(second(asyncio.run(first())))


def test_a_long_log_is_not_read_from_the_beginning(tmp_path: Path) -> None:
    commits = CommitLog(tmp_path, segment_bytes=50_000)
    for n in range(5000):  # seven hours
        batch = Batch(ts=1e6 + 5 * n, samples=[("web", Metric.LOAD, 1.0)])
        commits.append([batch.model_dump_json().encode()])
    commits.sync()
    loop = ControlLoop(SimProvider(build_shop(0)), Store(), cfg=LoopConfig(DetectorConfig(interval=5)))
    seen: list[float] = []
    loop.replay = lambda batch: seen.append(batch.ts)  # type: ignore[method-assign]
    Runtime(loop, commits=commits)._catch_up()
    assert seen == sorted(seen)
    assert 3600 <= seen[-1] - seen[0] <= 3620  # the hour that somebody may still ask about


def test_rubbish_is_refused(tmp_path: Path) -> None:
    good = {"ts": 1e6, "samples": [["web", "errors", 0.1]]}
    bad: list[Any] = [
        {**good, "extra": 1},
        {"ts": -1},
        {"ts": 1e6, "samples": [["../etc/passwd", "errors", 0.1]]},
        {"ts": 1e6, "samples": [["web", "no-such-metric", 0.1]]},
        {"ts": 1e6, "logs": [["web", "x" * 5000]]},
        {"ts": 1e6, "calls": [["web", "cart", 1]]},
        [],
    ]

    async def check() -> None:
        async with Site(limits=Limits(body_bytes=20_000)).open() as site:
            for payload in bad:
                answer = await site.call(Role.INGEST, "POST", "/v1/telemetry", json=payload)
                assert answer.status_code == 422, payload
                assert '"input"' not in answer.text  # what was sent is not repeated back
            for raw in ('{"ts": 1e6, "samples": [["web", "errors", NaN]]}', "{", ""):
                answer = await site.call(Role.INGEST, "POST", "/v1/telemetry", content=raw)
                assert answer.status_code == 422, raw
            big = await site.call(Role.INGEST, "POST", "/v1/telemetry", content=b" " * 30_000)
            assert big.status_code == 413
            assert (await site.call(Role.INGEST, "POST", "/v1/telemetry", json=good)).status_code == 202

    asyncio.run(check())


def test_a_message_from_the_future_is_refused_and_forgotten(tmp_path: Path) -> None:
    """Milliseconds instead of seconds is an easy mistake. Time only moves forward here, so a single such
    message used to blind the watch, and since it was in the log, a restart did not help."""

    async def check() -> None:
        now = time.time()
        async with Site(tmp_path).open() as site:
            wrong = {"ts": now * 1000, "samples": [["web", "errors", 0.1]]}
            answer = await site.call(Role.INGEST, "POST", "/v1/telemetry", json=wrong)
            assert answer.status_code == 422
            assert "seconds since 1970" in answer.json()["detail"]
            for i in range(20):
                await site.runtime.submit(Batch(ts=now - 100 + 5 * i, samples=[("web", Metric.LOAD, 100)]))
            await site.runtime.submit(Batch(ts=now * 1000))  # our own clock was wrong for a moment
            await asyncio.sleep(0.05)
        async with Site(tmp_path).open() as site:
            assert now - 10 <= site.loop.now <= now + 10

    asyncio.run(check())


def test_what_varies_in_a_log_line_is_never_stored(tmp_path: Path) -> None:
    async def check() -> None:
        async with Site(tmp_path).open() as site:
            line = "payment 4711 of asha@example.com from 10.1.2.3 failed: card declined"
            batch = {"ts": 1e6, "logs": [["payments", line]]}
            assert (await site.call(Role.INGEST, "POST", "/v1/telemetry", json=batch)).status_code == 202
        stored = b"".join(p.read_bytes() for p in tmp_path.iterdir())
        assert b"card declined" in stored
        assert not re.search(rb"4711|asha|10\.1", stored)

    asyncio.run(check())


def test_a_loud_sender_is_slowed_down_and_others_are_not() -> None:
    async def check() -> None:
        async with Site(limits=Limits(points_per_second=1, burst=3)).open() as site:
            other = site.tokens.issue("second", Role.INGEST)
            load = {"ts": 1e6, "samples": [["web", "errors", 0.1]] * 2}
            codes = [
                (await site.call(Role.INGEST, "POST", "/v1/telemetry", json={**load, "ts": 1e6 + i}))
                for i in range(3)
            ]
            assert [c.status_code for c in codes] == [202, 429, 429]
            assert int(codes[1].headers["Retry-After"]) >= 1
            site.token[Role.INGEST] = other
            assert (await site.call(Role.INGEST, "POST", "/v1/telemetry", json=load)).status_code == 202

    asyncio.run(check())


def test_a_full_queue_says_so_instead_of_growing() -> None:
    async def check() -> None:
        site = Site()  # not opened, so nothing drains the queue
        for i in range(8):
            await site.runtime.submit(Batch(ts=1e6 + i))
        with pytest.raises(Busy):
            await site.runtime.submit(Batch(ts=2e6))
        answer = await site.call(Role.INGEST, "POST", "/v1/telemetry", json={"ts": 1e6})
        assert (answer.status_code, answer.headers["Retry-After"]) == (503, "5")
        assert "quaymaster_turned_away_total 2" in (await site.call(None, "GET", "/metrics")).text

    asyncio.run(check())


def test_parts_of_one_interval_are_joined() -> None:
    a = Assembler(5.0)
    assert not list(a.add(Batch(ts=100, samples=[("web", "errors", 0.1)])))  # type: ignore[list-item]
    assert not list(a.add(Batch(ts=104, samples=[("cart", "errors", 0.2)])))  # type: ignore[list-item]
    (whole,) = a.add(Batch(ts=105, samples=[("web", "errors", 0.3)]))  # type: ignore[list-item]
    assert [s for s, *_ in whole.samples] == ["web", "cart"]
    assert not list(a.add(Batch(ts=101, samples=[("web", "errors", 0.9)])))  # type: ignore[list-item]
    (last,) = a.flush()
    assert [v for *_, v in last.samples] == [0.3]  # the late number is not mixed in


def test_what_arrives_too_late_loses_its_numbers_but_not_its_news() -> None:
    a = Assembler(5.0)
    list(a.add(Batch(ts=100, samples=[("web", "errors", 0.1)])))  # type: ignore[list-item]
    assert a.pending
    list(a.flush())  # nothing more came for a moment, so the interval was given out
    assert not a.pending
    late = Batch(ts=101, samples=[("cart", "errors", 0.2)], logs=[("cart", "boom")])  # type: ignore[list-item]
    assert not list(a.add(late))
    (rest,) = a.flush()
    assert (rest.samples, rest.logs) == ([], [("cart", "boom")])


# ------------------------------------------------------------------ the audit log


def test_an_auditor_can_check_the_log_without_trusting_the_server() -> None:
    async def check() -> None:
        async with Site(policy=ASKS).open() as site:
            held = await site.until_held()
            before = (await site.call(Role.VIEWER, "GET", "/v1/audit")).json()
            await site.call(Role.OPERATOR, "POST", f"/v1/actions/{held}/decision", json={"approve": True})
            site.sail(40)
            now = (await site.call(Role.VIEWER, "GET", "/v1/audit")).json()
            assert now["size"] > before["size"]
            for index, entry in now["entries"]:
                proof = (await site.call(Role.VIEWER, "GET", f"/v1/audit/inclusion/{index}")).json()
                path = [bytes.fromhex(h) for h in proof["path"]]
                assert verify_inclusion(entry.encode(), index, now["size"], path, bytes.fromhex(now["root"]))
            proof = (
                await site.call(Role.VIEWER, "GET", f"/v1/audit/consistency?old={before['size']}")
            ).json()
            old_root, root = bytes.fromhex(before["root"]), bytes.fromhex(now["root"])
            path = [bytes.fromhex(h) for h in proof["path"]]
            assert verify_consistency(before["size"], now["size"], old_root, root, path)
            assert (await site.call(Role.VIEWER, "GET", "/v1/audit/inclusion/9999")).status_code == 404

    asyncio.run(check())


# ------------------------------------------------------------------ staying up


def test_one_bad_round_does_not_stop_the_watch() -> None:
    async def check() -> None:
        async with Site().open() as site:
            site.sail(5)
            tick, site.loop.tick = site.loop.tick, lambda _: 1 / 0  # type: ignore[method-assign,assignment,return-value]
            site.sail(3)
            assert (await site.call(None, "GET", "/readyz")).status_code == 503
            assert (await site.call(None, "GET", "/healthz")).status_code == 200
            site.loop.tick = tick  # type: ignore[method-assign]
            site.sail(1)
            assert (await site.call(None, "GET", "/readyz")).json() == {"ready": True, "problem": ""}

    asyncio.run(check())


def test_a_slow_viewer_skips_frames_and_never_holds_anyone_up() -> None:
    async def check() -> None:
        async with Site().open() as site:
            stream = site.runtime.watch()
            first = json.loads(await anext(stream))
            site.sail(50)  # the viewer is not reading
            latest = json.loads(await anext(stream))
            assert latest["now"] == site.loop.now > first["now"]
            await stream.aclose()
            assert site.runtime.viewers == 0

    asyncio.run(check())


# ------------------------------------------------------------------ a real socket


@pytest.fixture(scope="module")
def live() -> Iterator[tuple[str, Demo, dict[Role, str]]]:
    demo = Demo(lambda p, s, c: ControlLoop(p, s, None, c), speed=60)
    tokens = Tokens()
    issued = {role: tokens.issue(f"{role}-1", role) for role in Role}
    config = uvicorn.Config(
        create_app(demo.runtime, tokens, demo=demo), port=0, log_level="error", timeout_graceful_shutdown=1
    )
    server = uvicorn.Server(config)
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.02)
    port = server.servers[0].sockets[0].getsockname()[1]
    yield f"http://127.0.0.1:{port}", demo, issued
    server.should_exit = True
    thread.join(5)


def test_the_live_stream_and_an_mcp_client_end_to_end(live: tuple[str, Demo, dict[Role, str]]) -> None:
    from mcp import Client
    from mcp.client.streamable_http import streamable_http_client

    url, _, tokens = live
    person = {"Authorization": f"Bearer {tokens[Role.OPERATOR]}"}
    assert httpx.post(f"{url}/v1/demo/ask-first/true", headers=person).json() == {"ask_first": True}
    assert httpx.post(f"{url}/v1/demo/break/bad-deploy", headers=person).status_code == 200
    assert httpx.post(f"{url}/v1/demo/break/nonsense", headers=person).status_code == 404

    waiting: dict[str, Any] = {}
    with httpx.stream("GET", f"{url}/v1/events", headers=person, timeout=20) as stream:
        assert stream.headers["content-type"].startswith("text/event-stream")
        deadline = time.monotonic() + 20
        for line in stream.iter_lines():
            assert time.monotonic() < deadline, "nothing was held"
            if line.startswith("data: "):
                frame = json.loads(line[6:])
                actions = [a for i in frame["incidents"] for a in i["actions"] if a["state"] == "held"]
                if actions:
                    waiting = actions[0]
                    break
    assert waiting["what"] == "roll back payments"

    async def visit() -> None:
        import httpx2

        headers = {"Authorization": f"Bearer {tokens[Role.AGENT]}"}
        async with (
            httpx2.AsyncClient(headers=headers) as http,
            Client(streamable_http_client(f"{url}/mcp/", http_client=http)) as client,
        ):
            tools = {t.name: t for t in (await client.list_tools()).tools}
            assert set(tools) >= {"list_incidents", "rank_causes", "propose_action"}
            assert tools["propose_action"].annotations.destructive_hint  # type: ignore[union-attr]
            found = await client.call_tool("list_incidents", {})
            incident = found.structured_content["incidents"][0]["incident"]  # type: ignore[index]
            causes = await client.call_tool("rank_causes", {"incident": incident})
            evidence = causes.structured_content["suspects"][0]["evidence_id"]  # type: ignore[index]
            args = {"incident": incident, "kind": "restart", "service": "postgres", "reason": "x"}
            answer = await client.call_tool("propose_action", {**args, "evidence": [evidence]})
            assert answer.structured_content["verdict"] in ("held", "refused")  # type: ignore[index]

    asyncio.run(visit())
