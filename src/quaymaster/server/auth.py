"""Who is calling, and what they may do."""

from __future__ import annotations

import hashlib
import secrets
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path

import yaml

RESERVED = frozenset({"playbook", "claude", "quaymaster"})


class Role(StrEnum):
    VIEWER = "viewer"
    INGEST = "ingest"  # may send telemetry, and read nothing
    AGENT = "agent"  # may read and propose, never approve
    OPERATOR = "operator"  # a person: may read, approve and deny


@dataclass(frozen=True, slots=True)
class Principal:
    name: str
    role: Role


def digest(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


class Tokens:
    """Bearer tokens, kept as hashes. A leaked token file does not leak a single token.

    Tokens are 256 random bits, so a plain fast hash is enough: there is nothing to guess. And since
    the hash is what gets looked up, timing reveals nothing about the token.
    """

    def __init__(self, entries: dict[str, Principal] | None = None) -> None:
        self._entries = entries or {}
        names = [p.name for p in self._entries.values()]
        if len(names) != len(set(names)):
            raise ValueError("two tokens share a name, so the audit log could not tell them apart")
        # The gate trusts agents by name. An outside agent must not be able to borrow a trusted one.
        if taken := RESERVED & set(names):
            raise ValueError(f"these names belong to the system: {', '.join(sorted(taken))}")

    @classmethod
    def load(cls, path: Path) -> Tokens:
        raw = yaml.safe_load(path.read_text()) or []
        return cls({e["sha256"]: Principal(e["name"], Role(e["role"])) for e in raw})

    def issue(self, name: str, role: Role) -> str:
        token = f"qm_{secrets.token_urlsafe(32)}"
        self.__init__({**self._entries, digest(token): Principal(name, role)})  # type: ignore[misc]
        return token

    def find(self, authorization: str | None) -> Principal | None:
        scheme, _, token = (authorization or "").partition(" ")
        return self._entries.get(digest(token)) if scheme.lower() == "bearer" and token else None
