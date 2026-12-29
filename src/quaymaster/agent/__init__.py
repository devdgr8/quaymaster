"""Agents: whoever looks at an incident and suggests what to do. None of them can touch production."""

from __future__ import annotations

from typing import Protocol

from .case import Case


class AgentFailed(Exception):
    """The agent could not finish. The control loop falls back to the playbook."""


class Agent(Protocol):
    name: str

    async def investigate(self, case: Case) -> None:
        """Look into the case, then propose an action or escalate."""
        ...


__all__ = ["Agent", "AgentFailed", "Case"]
