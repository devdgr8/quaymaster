from __future__ import annotations

import itertools
import random

import pytest

from quaymaster.incidents import IncidentDesk
from quaymaster.rca.engine import rank
from quaymaster.slo import SloConfig, SloTracker
from quaymaster.telemetry import OWN_ERRORS, OWN_LATENCY, SILENT, DetectorConfig, Telemetry
from quaymaster.types import Batch, Change, ChangeKind, Metric

CFG = DetectorConfig(interval=5.0)


def feed(t: Telemetry, n: int, start: float = 0.0, **levels: float) -> float:
    """api calls db. Values are steady apart from 2% noise."""
    rng = random.Random(1)
    level = {"load": 100.0, "api_ms": 60.0, "db_ms": 20.0, "api_err": 0.0, "db_err": 0.0, **levels}
    for i in range(n):
        ts = start + (i + 1) * 5
        wobble = rng.gauss(1, 0.02)
        t.apply(
            Batch(
                ts=ts,
                samples=[
                    ("api", Metric.LOAD, level["load"]),
                    ("api", Metric.LATENCY, level["api_ms"] * wobble),
                    ("api", Metric.ERRORS, level["api_err"]),
                    ("db", Metric.LOAD, 2 * level["load"]),
                    ("db", Metric.LATENCY, level["db_ms"] * wobble),
                    ("db", Metric.ERRORS, level["db_err"]),
                ],
                calls=[("api", "db", 2 * level["load"], level["db_err"])],
            )
        )
    return start + n * 5


def test_a_slow_callee_is_not_blamed_on_its_caller() -> None:
    t = Telemetry(CFG)
    end = feed(t, 40)
    feed(t, 6, end, db_ms=120, api_ms=260)
    unwell = {(s.service, s.metric) for s in t.signals() if s.score > 0}
    assert ("db", OWN_LATENCY) in unwell
    assert ("api", Metric.LATENCY) in unwell
    assert ("api", OWN_LATENCY) not in unwell


def test_failures_that_come_from_a_callee_are_inherited_not_owned() -> None:
    t = Telemetry(CFG)
    end = feed(t, 40)
    feed(t, 6, end, db_err=0.3, api_err=0.3)
    assert t.score("db", OWN_ERRORS) > 10
    assert t.score("api", OWN_ERRORS) == 0


def test_nobody_has_to_watch_first_to_know_that_failing_is_wrong() -> None:
    t = Telemetry(CFG)
    feed(t, 3, db_err=0.3, api_err=0.3)
    assert t.score("db", OWN_ERRORS) > 10
    assert t.score("api", OWN_ERRORS) == 0


@pytest.mark.parametrize(("calm", "db_ms", "unwell"), [(40, 40, True), (9, 40, False), (9, 300, True)])
def test_the_less_it_has_seen_the_further_a_number_has_to_move(calm: int, db_ms: float, unwell: bool) -> None:
    t = Telemetry(CFG)
    end = feed(t, calm)
    feed(t, 4, end, db_ms=db_ms)
    assert any(s.metric == OWN_LATENCY and s.score > 0 for s in t.signals("db")) is unwell


@pytest.mark.parametrize("calm", [8, 40])  # also if there was hardly any calm to learn from
def test_a_long_incident_never_becomes_the_new_normal(calm: int) -> None:
    t = Telemetry(CFG)
    end = feed(t, calm)
    rng = random.Random(0)
    for i in range(300):
        ts = end + (i + 1) * 5
        t.apply(Batch(ts=ts, samples=[("api", Metric.LATENCY, 300 + rng.random())]), frozen={"api"})
    normal = t.normal("api", Metric.LATENCY)
    assert normal is not None
    assert 55 < normal < 65


def test_one_spike_is_not_a_signal() -> None:
    t = Telemetry(CFG)
    end = feed(t, 40)
    end = feed(t, 1, end, api_ms=5000)
    feed(t, 3, end)
    assert not [s for s in t.signals() if s.metric == Metric.LATENCY]


def test_silence_is_a_signal_but_only_when_others_still_speak() -> None:
    t = Telemetry(CFG)
    end = feed(t, 40)
    for i in range(6):
        t.apply(Batch(ts=end + 5 * i, samples=[("api", Metric.LOAD, 100.0)]))
    assert [s.metric for s in t.signals("db")] == [SILENT]
    assert not t.blind
    t.apply(Batch(ts=end + 200))
    assert t.blind


def test_what_kubernetes_says_about_a_service_is_no_sign_of_life() -> None:
    """All pods in a crash loop: restart counts and CPU keep coming, answers do not."""
    t = Telemetry(CFG)
    end = feed(t, 40)
    for i in range(6):
        still = [("api", Metric.LOAD, 100.0), ("db", Metric.RESTARTS, float(i)), ("db", Metric.CPU, 0.9)]
        t.apply(Batch(ts=end + 5 * i, samples=still))
    assert t.is_silent("db")
    assert not t.is_silent("api")


def test_calls_that_fail_unnoticed_speak_against_the_callee() -> None:
    """The database hangs. Its own numbers are fine, because it never hears of the requests that fail."""
    t = Telemetry(CFG)
    end = feed(t, 40)
    for i in range(4):
        samples = [("api", Metric.LOAD, 100.0), ("api", Metric.ERRORS, 0.5), ("api", Metric.LATENCY, 60.0)]
        samples += [("db", Metric.LOAD, 100.0), ("db", Metric.ERRORS, 0.0), ("db", Metric.LATENCY, 20.0)]
        t.apply(Batch(ts=end + 5 * (i + 1), samples=samples, calls=[("api", "db", 200.0, 0.5)]))
    first, *others = rank(t, {"api": 1.0}, end)
    assert first.service == "db"
    assert first.reasons[0] == "cannot be reached: 50% of the calls to it fail, and it reports 0%"
    assert not others


def test_losing_some_numbers_is_not_silence() -> None:
    """Monitoring under stress drops samples. As long as any of them arrive, the service is alive."""
    t = Telemetry(CFG)
    end = feed(t, 40)
    for i in range(6):
        t.apply(Batch(ts=end + 5 * i, samples=[("api", Metric.LOAD, 100.0), ("db", Metric.LATENCY, 5.0)]))
    assert not t.is_silent("db")


def test_a_filling_disk_is_seen_coming_and_a_full_cache_is_not_an_alarm() -> None:
    t = Telemetry(CFG)
    for i in range(60):
        leak, cache = 0.4 + 0.005 * i, min(0.45, 0.1 + 0.02 * i)
        t.apply(Batch(ts=5.0 * (i + 1), samples=[("a", Metric.MEM, leak), ("b", Metric.MEM, cache)]))
        if i < 15:  # everything uses more and more memory while it starts
            assert t.seconds_until_full("a") is None
    left = t.seconds_until_full("a")
    assert left is not None
    assert 250 < left < 350  # 0.305 left at 0.001 per second
    assert t.seconds_until_full("b") is None


def test_changes_are_kept_in_order_even_if_they_arrive_late() -> None:
    t = Telemetry(CFG)
    for ts in (30.0, 10.0, 20.0):
        t.apply(Batch(ts=100, changes=[Change(ts=ts, service="a", kind=ChangeKind.DEPLOY)]))
    assert [c.ts for c in t.recent_changes(0)] == [10, 20, 30]
    assert [c.ts for c in t.recent_changes(15)] == [20, 30]


def test_logs_become_patterns_and_the_unusual_ones_come_first() -> None:
    t = Telemetry(CFG)
    for i in range(60):
        logs = [("api", f"INFO served request {i}{n} in {n}ms") for n in range(5)]
        if i > 55:
            logs.append(("api", f"ERROR cannot charge order {i}: amount is undefined"))
        t.apply(Batch(ts=5.0 * (i + 1), logs=logs))
    first = t.log_patterns("api")[0]
    assert first.text.startswith("ERROR cannot charge order <*>")
    assert first.recent == 4
    assert first.before == 0


class TestSlo:
    def test_pages_on_a_real_outage_and_not_on_a_blip(self) -> None:
        cfg = SloConfig(short=60, long=300)
        slo = SloTracker(cfg, 5.0)
        for i in range(60):
            slo.observe("web", 5.0 * i, 100, 0.0002)
        assert not slo.paging(295)
        slo.observe("web", 300, 100, 0.2)  # five bad seconds
        assert slo.burn("web", cfg.short, 300) > cfg.page_at
        assert not slo.paging(300)
        for i in range(61, 70):
            slo.observe("web", 5.0 * i, 100, 0.2)
        assert "web" in slo.paging(345)

    @pytest.mark.parametrize(("failing", "seconds"), [(1.0, 60), (0.3, 180), (0.05, 1050)])
    def test_how_long_it_takes_to_notice_with_the_defaults(self, failing: float, seconds: float) -> None:
        """docs/BENCHMARKS.md promises these numbers for production."""
        slo, now = SloTracker(SloConfig(), 15.0), 0.0
        for _ in range(300):
            slo.observe("web", now := now + 15, 100, 0.0)
        began = now
        while not slo.paging(now):
            slo.observe("web", now := now + 15, 100, failing)
        assert now - began == seconds

    def test_weighs_by_traffic(self) -> None:
        slo = SloTracker(SloConfig(short=60, long=300), 5.0)
        slo.observe("web", 5, 990, 0.0)
        slo.observe("web", 10, 10, 1.0)
        assert abs(slo.bad_share("web", 60, 10) - 0.01) < 1e-9


def test_an_alert_storm_is_one_incident() -> None:
    """Twenty services in a chain all go bad at once because the last one did."""
    t, slo = Telemetry(CFG), SloTracker(SloConfig(short=60, long=300), 5.0)
    desk = IncidentDesk(t, slo, iter("abc").__next__)
    names = [f"s{i}" for i in range(20)]
    for i in range(60):
        bad = 0.5 if i > 50 else 0.0
        samples = [(n, m, v) for n in names for m, v in ((Metric.LOAD, 100.0), (Metric.ERRORS, bad))]
        calls = [(a, b, 100.0, bad) for a, b in itertools.pairwise(names)]
        t.apply(Batch(ts=5.0 * (i + 1), samples=samples, calls=calls))
        slo.observe("s0", t.now, 100, bad)
        desk.tick()
    assert len(t.signals()) >= 20
    assert len(desk.incidents) == 1
    assert next(iter(desk.incidents.values())).services == set(names)
