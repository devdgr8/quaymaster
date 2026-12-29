"""The contract between the executor and whatever runs the services."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..types import Action, Inventory


class Stale(Exception):
    """The target is no longer what it was when the action was cleared. Someone else is at work."""


class NotLeader(Exception):
    """A newer leader has already acted on this target; this process must stop."""


class ProviderError(Exception):
    """The platform said no. Nothing changed."""


class Unavailable(Exception):
    """No answer. The change may or may not have happened; ask again with the same action id."""


@dataclass(frozen=True, slots=True)
class Receipt:
    """Proof of what was done, holding everything needed to undo it."""

    version: str  # version of the target right after the change
    undo: dict[str, Any] = field(default_factory=dict)


class Provider(Protocol):
    """Every method must be safe to repeat.

    A process can die between changing production and writing down that it did. After a restart it
    calls :meth:`apply` again with the same ``action_id``, so the provider has to notice that the
    change is already there and answer with the original receipt. The way to do that is to store the
    id on the target in the same atomic write as the change.
    """

    def inventory(self) -> Inventory: ...

    def apply(self, action_id: str, action: Action, *, epoch: int, expect: str) -> Receipt:
        """Make the change, once. Raises Stale if the target's version is not ``expect``."""
        ...

    def undo(self, action_id: str, action: Action, receipt: Receipt, *, epoch: int) -> None:
        """Put things back, once. Raises Stale if anyone has touched the target since."""
        ...

    def settled(self, service: str) -> bool:
        """True once the rollout has finished and every replica is ready."""
        ...
