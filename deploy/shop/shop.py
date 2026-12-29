"""One small service that can play any part in a shop. Its part is set by environment variables.

    SERVICE=checkout CALLS=payments,inventory:0.5 python shop.py     # a service
    TARGETS=web=12,search=4 python shop.py   # the shoppers

It exists to be broken on a real cluster: FAIL=0.5 is a bad release, SLOW_MS=900 a slow one, LEAK_KB=40
one that leaks. The metrics have the usual OpenTelemetry names, so nothing about it is a special case.
"""

from __future__ import annotations

import http.client
import os
import random
import signal
import sys
import threading
import time
from collections import Counter
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ENV = os.environ
SERVICE = ENV.get("SERVICE", "web")
FAIL, SLOW_MS, WORK_MS, LEAK_KB = (float(ENV.get(k, d)) for k, d in
                                   (("FAIL", 0), ("SLOW_MS", 0), ("WORK_MS", 2), ("LEAK_KB", 0)))  # fmt: skip
FLAGS = Path(ENV.get("FLAGS_DIR", "/flags"))
BUCKETS = (0.05, 0.1, 0.25, 0.5, 1.0, 2.5, float("inf"))

numbers: Counter[str] = Counter()
lock = threading.Lock()
leaked: list[bytes] = []


def calls() -> list[tuple[str, float]]:
    """Who is called, and for which share of requests. "a|flag" is skipped once the flag is on."""
    found = []
    for part in filter(None, ENV.get("CALLS", "").split(",")):
        name, _, share = part.partition(":")
        name, _, unless = name.partition("|")
        if not (unless and flag(unless)):
            found.append((name, float(share or 1)))
    return found


def flag(name: str) -> bool:
    try:
        return (FLAGS / name).read_text().strip() == "true"
    except OSError:
        return False


def record(name: str, labels: str, seconds: float) -> None:
    with lock:
        numbers[f"{name}_count{{{labels}}}"] += 1
        numbers[f"{name}_sum{{{labels}}}"] += seconds
        for edge in BUCKETS:
            le = "+Inf" if edge == float("inf") else f"{edge:g}"
            numbers[f'{name}_bucket{{{labels},le="{le}"}}'] += seconds <= edge


def fetch(address: str, path: str = "/work") -> int:
    host, _, port = address.partition(":")
    connection = http.client.HTTPConnection(host, int(port or 8080), timeout=2)
    try:
        connection.request("GET", path)
        answer = connection.getresponse()
        answer.read()
        return answer.status
    except OSError:
        return 0
    finally:
        connection.close()


def call(name: str) -> bool:
    started = time.perf_counter()
    status = fetch(name)
    error = "" if status == 200 else str(status or "connection_error")
    labels = f'server_address="{name}",http_response_status_code="{status or ""}",error_type="{error}"'
    record("http_client_request_duration_seconds", labels, time.perf_counter() - started)
    return status == 200


def work() -> int:
    end = time.thread_time() + WORK_MS / 1000 * random.uniform(0.7, 1.3)
    while time.thread_time() < end:
        sum(range(200))
    if SLOW_MS:
        time.sleep(SLOW_MS / 1000 * random.uniform(0.7, 1.3))
    if LEAK_KB:
        leaked.append(random.randbytes(int(LEAK_KB * 1024)))
    if random.random() < FAIL:
        print(f"ERROR {SERVICE}: null reference in handler order={random.randrange(10**6)}", flush=True)
        return 500
    answers = [call(name) for name, share in calls() if random.random() < share]
    return 200 if all(answers) else 502


def exposition() -> str:
    usage = os.times()
    try:
        pages = int(Path("/proc/self/statm").read_text().split()[1])
    except OSError:
        pages = 0
    with lock:
        lines = [f"{name} {value:g}" for name, value in sorted(numbers.items())]
    lines.append(f"process_cpu_seconds_total {usage.user + usage.system:g}")
    lines.append(f"process_resident_memory_bytes {pages * os.sysconf('SC_PAGE_SIZE')}")
    return "\n".join(lines) + "\n"


class Handler(BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        started, status, body = time.perf_counter(), 200, ""
        if self.path == "/work":
            status = work()
            labels = f'http_response_status_code="{status}"'
            record("http_server_request_duration_seconds", labels, time.perf_counter() - started)
        elif self.path == "/metrics":
            body = exposition()
        self.send_response(status)
        self.send_header("Content-Type", "text/plain; version=0.0.4")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body.encode())

    def log_message(self, *_: object) -> None:
        pass


def shoppers(targets: str) -> None:
    def shop(address: str, rate: float) -> None:
        while True:
            time.sleep(random.expovariate(rate))
            threading.Thread(target=fetch, args=(address,), daemon=True).start()

    for target in targets.split(","):
        address, _, rate = target.rpartition("=")
        threading.Thread(target=shop, args=(address, float(rate)), daemon=True).start()
    signal.pause()


def main() -> None:
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    if targets := ENV.get("TARGETS"):
        return shoppers(targets)
    ThreadingHTTPServer.request_queue_size = 128
    ThreadingHTTPServer(("", 8080), Handler).serve_forever()
    return None


if __name__ == "__main__":
    main()
