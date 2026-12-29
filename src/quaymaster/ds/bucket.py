"""Token bucket: allows short bursts, enforces a long-run rate."""

from __future__ import annotations


class TokenBucket:
    """O(1) per decision and two floats of state per tenant.

    Refill is computed from elapsed time when a request arrives, so there is no background timer.
    """

    __slots__ = ("_tokens", "_updated", "burst", "rate")

    def __init__(self, rate: float, burst: float) -> None:
        if rate <= 0 or burst <= 0:
            raise ValueError("rate and burst must be positive")
        self.rate = rate
        self.burst = burst
        self._tokens = burst
        self._updated: float | None = None

    def take(self, amount: float, now: float) -> float:
        """Take ``amount`` tokens. Returns 0.0 if allowed, otherwise how many seconds to wait."""
        if self._updated is not None:
            elapsed = max(0.0, now - self._updated)
            self._tokens = min(self.burst, self._tokens + elapsed * self.rate)
        self._updated = now
        if amount <= self._tokens:
            self._tokens -= amount
            return 0.0
        return (min(amount, self.burst) - self._tokens) / self.rate
