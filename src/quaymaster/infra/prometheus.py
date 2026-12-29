"""Asks Prometheus how the services are doing.

The defaults follow the OpenTelemetry names for HTTP metrics and cAdvisor's names for containers. Every
query can be replaced in the configuration, as long as the answer keeps the same labels: ``service``,
or ``service`` and ``server_address`` for calls between services. What is measured per container may
come by ``pod`` instead; the collector knows which service a pod belongs to, and does not have to guess
it from the name.
"""

from __future__ import annotations

import json
import math
import re
import urllib.error
import urllib.parse
import urllib.request
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from string import Template

from .base import Unavailable

QUERIES: dict[str, str] = {
    # requests per second, those that failed, seconds spent on them, and those answered in time
    "load": "sum by (service) (rate(http_server_request_duration_seconds_count{$match}[$window]))",
    "failed": "sum by (service) (rate(http_server_request_duration_seconds_count"
    '{$match,http_response_status_code=~"5.."}[$window]))',
    "seconds": "sum by (service) (rate(http_server_request_duration_seconds_sum{$match}[$window]))",
    "in_time": "sum by (service) (rate(http_server_request_duration_seconds_bucket"
    '{$match,le="$objective"}[$window]))',
    # the same from the caller's end of the wire
    "calls": "sum by (service, server_address) "
    "(rate(http_client_request_duration_seconds_count{$match}[$window]))",
    "calls_failed": "sum by (service, server_address) (rate(http_client_request_duration_seconds_count"
    '{$match,error_type!="",http_response_status_code!~"4.."}[$window]))',
    # what the containers use
    "cores": 'sum by (pod) (rate(container_cpu_usage_seconds_total{$match,container!=""}[$window]))',
    "bytes": 'sum by (pod) (container_memory_working_set_bytes{$match,container!=""})',
    "connections": "sum by (service) (pg_stat_activity_count{$match})",
}

_NAME = re.compile(r"^[a-z0-9]([-a-z0-9]{0,61}[a-z0-9])?$")
Numbers = dict[str, dict[tuple[str, str], float]]  # query -> (service or pod, callee or "") -> value


class Prometheus:
    def __init__(
        self,
        url: str,
        *,
        match: str,
        window: str = "1m",
        objective: str = "0.5",
        queries: Mapping[str, str] | None = None,
        token: str = "",
        timeout: float = 5.0,
    ) -> None:
        chosen = {**QUERIES, **(queries or {})}
        if unknown := chosen.keys() - QUERIES.keys():
            raise ValueError(f"there are no queries called {', '.join(sorted(unknown))}")
        fill = {"match": match, "window": window, "objective": objective}
        self.queries = {k: Template(q).safe_substitute(fill) for k, q in chosen.items() if q}
        self._url = f"{url.rstrip('/')}/api/v1/query"
        self._headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._timeout = timeout
        self._pool = ThreadPoolExecutor(4, thread_name_prefix="prometheus")

    def measure(self, at: float) -> Numbers:
        """Every query at the same instant, so that the answers can be compared. Blocks; use a thread."""
        jobs = {name: self._pool.submit(self._ask, query, at) for name, query in self.queries.items()}
        return {name: job.result() for name, job in jobs.items()}

    def _ask(self, query: str, at: float) -> dict[tuple[str, str], float]:
        form = urllib.parse.urlencode({"query": query, "time": f"{at:.3f}"}).encode()
        request = urllib.request.Request(self._url, form, self._headers)
        try:
            with urllib.request.urlopen(request, timeout=self._timeout) as answer:
                found = json.load(answer)["data"]["result"]
        except urllib.error.HTTPError as error:
            reason = error.read(500).decode(errors="replace")
            raise Unavailable(f"Prometheus refused a query ({error.code}): {reason}") from error
        except (OSError, ValueError, KeyError) as error:
            raise Unavailable(f"Prometheus does not answer: {error}") from error
        values = {}
        for series in found:
            labels, value = series["metric"], float(series["value"][1])
            service = labels.get("service") or labels.get("pod", "")
            callee = labels.get("server_address", "").partition(":")[0].partition(".")[0]
            if _NAME.match(service) and (not callee or _NAME.match(callee)) and math.isfinite(value):
                values[service, callee] = value
        return values
