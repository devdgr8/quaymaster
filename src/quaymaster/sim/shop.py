"""A quick-commerce shop: 16 services, 3 user journeys, 2 outside parties."""

from __future__ import annotations

from .world import Link, Service, World


def build_shop(seed: int = 0, *, step: float = 5.0, start: float = 1e6) -> World:

    def soft(per_request: float) -> Link:
        """A call whose caller copes without it."""
        return Link(per_request, critical=False)

    return World(
        [
            # ---- where users arrive. importance is what the business loses, not request volume.
            Service("web", 6, 4, 4, journey_rps=400, importance=0.4, objective_ms=150,
                    calls={"catalog": Link(1), "recommend": soft(0.5), "cart": Link(0.3)}),
            Service("search", 18, 12, 3, cores=2, journey_rps=150, importance=0.2, objective_ms=150,
                    calls={"catalog": Link(0.6)},
                    flags={"semantic-ranking": False}, kill_switches=frozenset({"semantic-ranking"})),
            Service("checkout", 9, 8, 2, journey_rps=60, importance=0.4, objective_ms=1500,
                    calls={"cart": Link(1), "inventory": Link(1), "payments": Link(1), "orders": Link(1)}),
            # ---- behind them
            Service("catalog", 5, 3, 4, pools={"postgres": 10},
                    calls={"redis": soft(1), "postgres": Link(0.1, cached_by="redis"), "pricing": Link(1)}),
            Service("recommend", 22, 8, 3, calls={"catalog": Link(1)}),
            Service("pricing", 2, 1.2, 2, calls={"redis": soft(1)}),
            Service("cart", 4, 3.5, 2, calls={"redis": Link(1.5), "inventory": Link(0.6)}),
            Service("inventory", 5, 4, 2, pools={"postgres": 8}, calls={"postgres": Link(1.2)}),
            Service("payments", 12, 10, 2, pools={"postgres": 6},
                    calls={"upi": Link(1), "postgres": Link(1)},
                    flags={"upi-failover": False}, kill_switches=frozenset({"upi-failover"}),
                    reroutes={"upi-failover": "upi"}),
            Service("orders", 8, 8, 2, pools={"postgres": 8},
                    calls={"postgres": Link(2), "notify": soft(1), "delivery": Link(1)}),
            Service("delivery", 10, 6, 2, pools={"postgres": 4}, calls={"postgres": Link(0.5)}),
            Service("notify", 4, 2, 1, calls={"sms": soft(1)}),
            # ---- data
            Service("redis", 0.6, 0.15, 1, max_replicas=1),
            Service("postgres", 2.5, 1.6, 1, cores=4, stateful=True, protected=True, max_replicas=1,
                    max_connections=100, mem_base=0.6),
            # ---- run by someone else
            Service("upi", 180, 0, 1, external=True),
            Service("sms", 90, 0, 1, external=True),
        ],
        seed=seed, step=step, start=start,
    )  # fmt: skip
