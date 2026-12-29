"""Sixteen ways to break the shop, each with its true cause and what a good engineer would do."""

from __future__ import annotations

import random
from collections.abc import Callable
from dataclasses import dataclass

from ..types import Action, Kind
from .world import Effect, World

Inject = Callable[[World, random.Random], None]


@dataclass(frozen=True, slots=True)
class Scenario:
    name: str
    title: str
    story: str
    causes: tuple[str, ...]
    inject: Inject
    fixes: tuple[tuple[Kind, str], ...] = ()  # any of these is right; empty means none is
    needs_human: bool = False  # the right outcome is to hand over, with the evidence
    quiet: bool = False  # users feel nothing, so nothing should happen at all

    def is_right(self, action: Action) -> bool:
        return (action.kind, action.service) in self.fixes


def _bad_deploy(w: World, r: random.Random) -> None:
    message = "ERROR TypeError: amount is undefined at charge.js:118 order={id}"
    w.deploy("payments", Effect(errors=r.uniform(0.2, 0.7), message=message))


def _slow_query(w: World, r: random.Random) -> None:
    message = "WARN slow query took {n}ms: SELECT * FROM stock WHERE sku = ANY($1)"
    w.deploy("inventory", Effect(extra_ms=r.uniform(500, 1100), cpu=1.3, message=message))


def _leaky_release(w: World, r: random.Random) -> None:
    w.deploy(
        "cart",
        Effect(leak=r.uniform(0.08, 0.16), message="WARN gc: {n} MB still retained after full collection"),
    )


def _search_rush(w: World, r: random.Random) -> None:
    w.demand["search"] = r.uniform(3.2, 4.2)


def _checkout_rush(w: World, r: random.Random) -> None:
    w.demand["checkout"] = r.uniform(3.4, 3.9)


def _cache_crash(w: World, r: random.Random) -> None:
    w.services["redis"].down = True


def _flag_flip(w: World, r: random.Random) -> None:
    effect = Effect(
        cpu=r.uniform(3.6, 5.0), slower=1.6, message="WARN ranking model took {n}ms, queue is growing"
    )
    w.services["search"].flag_effects["semantic-ranking", True] = effect
    w.set_flag("search", "semantic-ranking", True)


def _upi_outage(w: World, r: random.Random) -> None:
    w.services["upi"].outage = Effect(errors=r.uniform(0.5, 0.95))


def _sms_outage(w: World, r: random.Random) -> None:
    w.services["sms"].outage = Effect(errors=r.uniform(0.7, 1.0))


def _old_leak(w: World, r: random.Random) -> None:
    w.services["catalog"].outage = Effect(
        leak=r.uniform(0.025, 0.035), message="WARN gc: heap at {n} MB, collection took 412ms"
    )


def _network_delay(w: World, r: random.Random) -> None:
    w.link_delay["checkout", "orders"] = r.uniform(800, 1500)


def _decoy_deploy(w: World, r: random.Random) -> None:
    w.deploy("search")  # harmless, and first in line to be blamed
    for _ in range(r.randint(6, 14)):
        w.pending.append(lambda: None)
    w.pending.append(lambda: _cache_crash(w, r))


def _one_way_migration(w: World, r: random.Random) -> None:
    message = "ERROR column orders.legacy_ref does not exist id={id}"
    w.deploy("orders", Effect(errors=r.uniform(0.3, 0.7), message=message), reversible=False)


def _expired_key(w: World, r: random.Random) -> None:
    w.deploy("payments")  # harmless, but everything points at it
    for _ in range(r.randint(1, 4)):
        w.pending.append(lambda: None)
    effect = Effect(errors=r.uniform(0.3, 0.7), message="ERROR 401 from upi gateway: api key expired")
    w.pending.append(lambda: setattr(w.services["payments"], "outage", effect))


def _double_trouble(w: World, r: random.Random) -> None:
    _slow_query(w, r)
    for _ in range(r.randint(1, 5)):
        w.pending.append(lambda: None)
    w.pending.append(lambda: _flag_flip(w, r))


def _runaway_scale(w: World, r: random.Random) -> None:
    w.scale("catalog", r.choice([10, 11, 12]))


SCENARIOS: dict[str, Scenario] = {
    s.name: s
    for s in [
        Scenario("bad-deploy", "Broken payments release",
                 "A payments release throws on some orders.",
                 ("payments",), _bad_deploy, ((Kind.ROLLBACK, "payments"),)),
        Scenario("slow-query", "Slow query in inventory",
                 "An inventory release drops an index hint. Checkout, two hops away, is what users notice.",
                 ("inventory",), _slow_query, ((Kind.ROLLBACK, "inventory"),)),
        Scenario("leaky-release", "Memory leak in a cart release",
                 "Nothing is wrong yet. Memory climbs until the cart is killed, again and again.",
                 ("cart",), _leaky_release, ((Kind.ROLLBACK, "cart"),)),
        Scenario("search-rush", "Search traffic jumps fourfold",
                 "A television advert. Nothing is broken, search is just too small.",
                 ("search",), _search_rush, ((Kind.SCALE, "search"),)),
        Scenario("checkout-rush", "Checkout rush with a full database",
                 "Payments needs more replicas, but every replica takes connections and few are left.",
                 ("payments",), _checkout_rush,
                 ((Kind.SCALE, "payments"), (Kind.SCALE, "checkout"), (Kind.SCALE, "orders"))),
        Scenario("cache-crash", "Redis stops answering",
                 "The dead service sends no metrics at all. Its callers do the complaining.",
                 ("redis",), _cache_crash, ((Kind.RESTART, "redis"),)),
        Scenario("flag-flip", "A feature flag melts search",
                 "No deploy happened. Someone turned on semantic ranking.",
                 ("search",), _flag_flip, ((Kind.SET_FLAG, "search"),)),
        Scenario("upi-outage", "The UPI provider goes down",
                 "It is not ours to fix, but payments has a failover its owners trust.",
                 ("upi",), _upi_outage, ((Kind.SET_FLAG, "payments"),)),
        Scenario("sms-outage", "The SMS provider goes down",
                 "Orders still work without it. Waking someone up would be the mistake.",
                 ("sms",), _sms_outage, quiet=True),
        Scenario("old-leak", "A leak with no release to blame",
                 "Catalog has been leaking since last month. There is nothing to roll back.",
                 ("catalog",), _old_leak, ((Kind.RESTART, "catalog"),)),
        Scenario("network-delay", "Packets crawl between two services",
                 "Both services are healthy; the network between them is not. No action here can fix that.",
                 ("checkout", "orders"), _network_delay, needs_human=True),
        Scenario("decoy-deploy", "An innocent deploy, then a crash",
                 "Search shipped a minute before Redis died. The timing is a coincidence.",
                 ("redis",), _decoy_deploy, ((Kind.RESTART, "redis"),)),
        Scenario("one-way-migration", "A bad release that cannot be rolled back",
                 "It ran a one-way migration. Rolling back would corrupt data.",
                 ("orders",), _one_way_migration, needs_human=True),
        Scenario("expired-key", "A key expires right after a release",
                 "The release looks guilty and is not. Rolling it back cannot help, so that must be undone.",
                 ("payments",), _expired_key, needs_human=True),
        Scenario("double-trouble", "Two faults at once",
                 "A slow inventory release and a bad flag, seconds apart.",
                 ("inventory", "search"), _double_trouble,
                 ((Kind.ROLLBACK, "inventory"), (Kind.SET_FLAG, "search"))),
        Scenario("runaway-scale", "Scaling up takes the shop down",
                 "Someone scaled catalog. Its new replicas took every database connection.",
                 ("catalog", "postgres"), _runaway_scale, ((Kind.SCALE, "catalog"),)),
    ]
}  # fmt: skip
