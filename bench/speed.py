"""How fast are the parts that have to be fast? About a minute, on a machine that is otherwise idle.

    uv run --all-extras python bench/speed.py --json bench/results/speed.json

Three questions. How many services can one process look after? What does "stored before it is
acknowledged" cost? And is each data structure worth its lines, compared with the obvious way?
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import platform
import random
import re
import resource
import sys
import tempfile
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
from string import ascii_lowercase
from typing import Any

import numpy as np
import uvicorn

from quaymaster.commitlog import CommitLog
from quaymaster.control import ControlLoop, LoopConfig
from quaymaster.ds.bm25 import SearchIndex, words
from quaymaster.ds.ddsketch import DDSketch
from quaymaster.ds.merkle import MerkleLog
from quaymaster.ds.sliding import SlidingQuantile
from quaymaster.ds.templates import TemplateMiner
from quaymaster.infra.base import Receipt
from quaymaster.rca.engine import rank
from quaymaster.server.app import Limits, create_app
from quaymaster.server.auth import Role, Tokens
from quaymaster.server.runtime import Runtime
from quaymaster.slo import SloConfig
from quaymaster.store import Store
from quaymaster.telemetry import DetectorConfig
from quaymaster.types import Action, Batch, Inventory, Metric, Revision, ServiceState

Row = dict[str, Any]


def timed(work: Callable[[], object], *, rounds: int = 5, times: int = 1) -> float:
    """Seconds per call: the best of several rounds, which is the one least disturbed by others."""
    best = float("inf")
    for _ in range(rounds):
        started = time.perf_counter()
        for _ in range(times):
            work()
        best = min(best, time.perf_counter() - started)
    return best / times


def pick(values: Iterable[float], q: float) -> float:
    return float(np.quantile(list(values), q))


def most_memory() -> float:
    """The most memory this process has ever used, in MB. The two systems count in different units."""
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (2**20 if sys.platform == "darwin" else 2**10)


# --------------------------------------------------------------------------- one round


class Fleet:
    """``size`` services in layers, each calling three in the next one. A platform to be looked after."""

    def __init__(self, size: int, seed: int = 1) -> None:
        self.rng = random.Random(seed)
        layers = 6
        self.names = [f"svc-{n}" for n in range(size)]
        width = max(1, size // layers)
        self.calls = [
            (self.names[n], self.names[min(size - 1, (n // width + 1) * width + self.rng.randrange(width))])
            for n in range(size - width)
            for _ in range(3)
        ]
        self.calls = sorted({(a, b) for a, b in self.calls if a != b})
        self.broken = ""
        doors = max(1, min(8, width))
        self.state = {
            name: ServiceState(
                name=name, replicas=3, ready=3, version="1", entry_share=1 / doors if n < doors else 0.0,
                revisions=(Revision("v2", 1.0), Revision("v1", 0.0)),
            )
            for n, name in enumerate(self.names)
        }  # fmt: skip

    def inventory(self) -> Inventory:
        return self.state

    def settled(self, service: str) -> bool:
        return True

    def apply(self, action_id: str, action: Action, *, epoch: int, expect: str) -> Receipt:
        return Receipt("2")

    def undo(self, action_id: str, action: Action, receipt: Receipt, *, epoch: int) -> None:
        return None

    def batch(self, ts: float) -> Batch:
        g = self.rng.gauss
        samples = []
        for name in self.names:
            bad = name == self.broken
            samples += [
                (name, Metric.LOAD, 100 + g(0, 3)), (name, Metric.ERRORS, 0.4 if bad else 0.0),
                (name, Metric.LATENCY, 20 + g(0, 1)), (name, Metric.SLOW, 0.0),
                (name, Metric.CPU, 0.4 + g(0, 0.01)), (name, Metric.MEM, 0.5 + g(0, 0.01)),
            ]  # fmt: skip
        calls = [(a, b, 50.0, 0.4 if b == self.broken else 0.0) for a, b in self.calls]
        return Batch.model_construct(ts=ts, samples=samples, calls=calls, changes=[], logs=[])


def one_round(size: int) -> Row:
    fleet = Fleet(size)
    cfg = LoopConfig(DetectorConfig(interval=5), SloConfig(short=60, long=300))
    loop = ControlLoop(fleet, Store(), cfg=cfg)
    ts, took = 1e6, []
    for n in range(110):
        batch = fleet.batch(ts := ts + 5)
        started = time.perf_counter()
        loop.tick(batch)
        if n >= 80:  # every window is full by now
            took.append(time.perf_counter() - started)
    fleet.broken = fleet.names[-1]
    for _ in range(3):
        loop.tick(fleet.batch(ts := ts + 5))
    doors = {n: 1.0 for n, s in fleet.state.items() if s.entry_share}
    graph, entries = loop.telemetry.graph, {n: fleet.state[n].entry_share for n in doors}
    ranked = rank(loop.telemetry, doors, ts - 10)
    return {
        "services": size, "calls": len(fleet.calls),
        "round_p50_ms": 1000 * pick(took, 0.5), "round_p99_ms": 1000 * pick(took, 0.99),
        "rank_ms": 1000 * timed(lambda: rank(loop.telemetry, doors, ts - 10), rounds=3),
        "blast_radius_ms": 1000 * timed(lambda: graph.exposure(fleet.broken, entries), rounds=3),
        "memory_mb": most_memory(), "found": ranked[0].service == fleet.broken if ranked else False,
    }  # fmt: skip


# --------------------------------------------------------------------------- taking telemetry in


def storm(port: int, token: str, senders: int, points: int, seconds: float) -> tuple[list[float], float]:
    """As many senders as asked for, each waiting for its answer before it sends the next batch.

    They run in a process of their own and speak plain HTTP, because sharing Python's lock with the
    server would measure the senders. All batches belong to one interval, so no round gets in the way.
    """
    samples = [[f"svc-{n % 20}", str(m), 0.5] for n, m in enumerate(list(Metric) * points)][:points]
    body = json.dumps({"ts": 1e6, "samples": samples})
    lines = (
        "POST /v1/telemetry HTTP/1.1", f"Host: 127.0.0.1:{port}", f"Authorization: Bearer {token}",
        "Content-Type: application/json", f"Content-Length: {len(body)}", "", body,
    )  # fmt: skip
    request = "\r\n".join(lines).encode()
    took: list[float] = []

    async def send(until: float) -> None:
        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        while (started := time.perf_counter()) < until:
            writer.write(request)
            answer = await reader.readuntil(b"\r\n\r\n")
            stored = re.search(rb"^HTTP/1.1 202.*content-length: (\d+)", answer, re.DOTALL | re.IGNORECASE)
            assert stored, answer
            await reader.readexactly(int(stored[1]))
            took.append(time.perf_counter() - started)
        writer.close()

    async def everyone() -> float:
        began = time.perf_counter()
        await asyncio.gather(*(send(began + seconds) for _ in range(senders)))
        return time.perf_counter() - began

    return took, asyncio.run(everyone())


def ingest(folder: Path, senders: int, seconds: float = 3.0, points: int = 100) -> Row:
    """Real HTTP requests to a real server, each acknowledged only once it is on disk."""
    loop = ControlLoop(Fleet(20), Store(), cfg=LoopConfig(DetectorConfig(interval=5)))
    runtime = Runtime(loop, commits=CommitLog(folder), queue_limit=100_000)
    tokens = Tokens()
    token = tokens.issue("bench", Role.INGEST)
    free = Limits(points_per_second=1e9, burst=1e9, requests_per_second=1e9, request_burst=1e9)
    app = create_app(runtime, tokens, limits=free)
    server = uvicorn.Server(uvicorn.Config(app, port=0, log_level="error", timeout_graceful_shutdown=1))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    with ProcessPoolExecutor(1) as another:
        took, lasted = another.submit(storm, port, token, senders, points, seconds).result()
    flushes = runtime._group.flushes if runtime._group else 0
    server.should_exit = True
    thread.join(5)
    return {
        "senders": senders, "batches_per_s": len(took) / lasted, "points_per_s": points * len(took) / lasted,
        "p50_ms": 1000 * pick(took, 0.5), "p99_ms": 1000 * pick(took, 0.99),
        "batches_per_flush": len(took) / max(1, flushes),
    }  # fmt: skip


def flush_each(folder: Path, seconds: float = 1.5) -> float:
    """Batches per second if every one of them waited for a flush of its own."""
    log, count, payload = CommitLog(folder), 0, b"x" * 4000
    end = time.perf_counter() + seconds
    while time.perf_counter() < end:
        log.append([payload])
        log.sync()
        count += 1
    log.close()
    return count / seconds


# --------------------------------------------------------------------------- structures


def structures(folder: Path) -> list[Row]:
    rng, rows = random.Random(1), []

    def compare(what: str, size: str, plain: str, slow: float, fast: float) -> None:
        rows.append({"what": what, "size": size, "instead_of": plain, "plain_us": 1e6 * slow,
                     "ours_us": 1e6 * fast, "times": slow / fast})  # fmt: skip

    window: deque[float] = deque((rng.random() for _ in range(240)), maxlen=240)
    ours = SlidingQuantile(240)
    for v in window:
        ours.push(v)

    def plain_quantiles() -> None:
        window.append(rng.random())
        s = sorted(window)
        _ = s[60], s[120], s[180]

    def our_quantiles() -> None:
        ours.push(rng.random())
        _ = ours.quantile(0.25), ours.median(), ours.quantile(0.75)

    compare("three quantiles of a moving window", "240 values", "sorting it every time",
            timed(plain_quantiles, times=2000), timed(our_quantiles, times=2000))  # fmt: skip

    entries = [f"entry {n}".encode() for n in range(100_000)]
    tree = MerkleLog()
    for e in entries:
        tree.append(e)

    def replay_chain() -> None:
        link = b""
        for e in entries:
            link = hashlib.sha256(link + e).digest()

    compare("prove that an entry is in the audit log", "100,000 entries", "replaying a hash chain",
            timed(replay_chain, rounds=2), timed(lambda: tree.inclusion(54_321), times=500))  # fmt: skip
    rows[-1]["proof_hashes"] = len(tree.inclusion(54_321))

    vocabulary = ["".join(rng.choices(ascii_lowercase, k=7)) for _ in range(5000)]
    docs = {f"d{n}": " ".join(rng.choices(vocabulary, k=120)) for n in range(5000)}
    index = SearchIndex()
    for name, text in docs.items():
        index.add(name, text)
    query = " ".join(vocabulary[n] for n in (17, 4711, 99))

    def scan() -> None:
        wanted = set(words(query))
        _ = sorted(docs, key=lambda d: -sum(w in wanted for w in words(docs[d])))[:5]

    compare("search runbooks and past incidents", "5,000 texts", "reading them all",
            timed(scan, rounds=2), timed(lambda: index.search(query), times=200))  # fmt: skip

    log = CommitLog(folder / "seek", segment_bytes=4 * 2**20)
    log.append([b"x" * 400 for _ in range(100_000)])
    log.sync()

    def from_the_start() -> None:
        next(r for r in log.read(0) if r[0] == 90_000)

    compare("find a record in the telemetry log", f"{log.bytes_on_disk / 2**20:.0f} MB on disk",
            "reading from the start", timed(from_the_start, rounds=2),
            timed(lambda: next(log.read(90_000)), times=200))  # fmt: skip
    log.close()

    levels = ("DEBUG", "INFO", "WARN", "ERROR")
    lines = [
        " ".join([rng.choice(levels), *rng.choices(vocabulary, k=rng.randrange(4, 14)), "took 120 ms"])
        for _ in range(800)
    ]
    miner = TemplateMiner()
    for line in lines:
        miner.add(line)
    known = [t.tokens for _, t in miner._recent.values()]

    def compare_with_all() -> None:
        tokens = lines[0].split()
        max(sum(a == b for a, b in zip(t, tokens, strict=False)) for t in known)

    compare("recognise the pattern of a log line", f"{len(miner)} patterns", "comparing with every pattern",
            timed(compare_with_all, times=50), timed(lambda: miner.add(lines[0]), times=2000))  # fmt: skip
    return rows


def sketch() -> Row:
    values = np.random.default_rng(1).lognormal(3, 1, 1_000_000)
    parts = [DDSketch() for _ in range(4)]
    for part, chunk in zip(parts, np.split(values, 4), strict=True):
        part.extend(chunk.tolist())
    whole = parts[0]
    for part in parts[1:]:
        whole.merge(part)
    errors = [abs(whole.quantile(q) / float(np.quantile(values, q)) - 1) for q in (0.5, 0.9, 0.99, 0.999)]
    return {"values": len(values), "buckets": len(whole), "worst_error": max(errors)}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--json", type=Path)
    args = parser.parse_args()
    system, cores = f"{platform.system()} {platform.machine()}", os.cpu_count()
    machine = f"{system}, {cores} cores, Python {platform.python_version()}"
    print(f"{machine}\n\none round of the control loop, on one core")
    heads = f"{'services':>9}{'calls':>8}{'p50':>10}{'p99':>10}{'ranking':>10}"
    print(f"{heads}{'blast radius':>14}{'memory':>10}   found")
    rounds = [one_round(n) for n in (10, 100, 1000)]
    for r in rounds:
        print(
            f"{r['services']:>9}{r['calls']:>8}{r['round_p50_ms']:>7.2f} ms{r['round_p99_ms']:>7.2f} ms"
            f"{r['rank_ms']:>7.2f} ms{r['blast_radius_ms']:>11.2f} ms{r['memory_mb']:>7.0f} MB"
            f"   {'yes' if r['found'] else 'NO'}"
        )
    with tempfile.TemporaryDirectory() as tmp:
        folder = Path(tmp)
        alone = flush_each(folder / "each")
        print(f"\ntelemetry over HTTP, 100 points a batch, on disk before it is acknowledged"
              f"\n(one flush per batch would allow {alone:.0f} batches/s)")  # fmt: skip
        print(
            f"{'senders':>9}{'batches/s':>11}{'points/s':>10}{'p50':>10}{'p99':>10}{'batches per flush':>19}"
        )
        taken = [ingest(folder / str(n), n) for n in (1, 16, 64)]
        for r in taken:
            print(
                f"{r['senders']:>9}{r['batches_per_s']:>11.0f}{r['points_per_s']:>10.0f}"
                f"{r['p50_ms']:>7.1f} ms{r['p99_ms']:>7.1f} ms{r['batches_per_flush']:>19.1f}"
            )
        made = structures(folder)
    print(f"\n{'structure':<42}{'':<20}{'obvious way':>14}{'ours':>12}")
    for r in made:
        print(
            f"{r['what']:<42}{r['size']:<20}{r['plain_us']:>11.1f} us{r['ours_us']:>9.1f} us"
            f"{r['times']:>8.0f}x  than {r['instead_of']}"
        )
    s = sketch()
    print(f"\n1,000,000 latencies from 4 pods, merged: {s['buckets']} buckets, "
          f"at most {s['worst_error']:.2%} off at p50 to p99.9")  # fmt: skip
    if args.json:
        found = {"machine": machine, "rounds": rounds, "flush_each_per_s": alone, "ingest": taken,
                 "structures": made, "sketch": s}  # fmt: skip
        args.json.parent.mkdir(parents=True, exist_ok=True)
        args.json.write_text(json.dumps(found, indent=1) + "\n")


if __name__ == "__main__":
    main()
