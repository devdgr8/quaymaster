"""The durable record: actions, incidents, leases and the audit trail, in one SQLite file.

One file on purpose. A state change and its audit entry commit in the same transaction, so there is
no moment at which something happened but is missing from the record. Two separate stores could not
promise that without a distributed transaction.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Any

from .ds.merkle import MerkleLog
from .incidents import Incident
from .infra.base import Receipt
from .types import Action


class State(StrEnum):
    REFUSED = "refused"
    HELD = "held"
    DENIED = "denied"
    EXPIRED = "expired"
    CLEARED = "cleared"
    APPLYING = "applying"  # the intent is on disk; production may or may not have changed
    VERIFYING = "verifying"
    KEPT = "kept"
    UNDOING = "undoing"
    UNDONE = "undone"
    STALE = "stale"  # someone else changed the target first; nothing was done
    FAILED = "failed"  # needs a person: the platform refused, or an undo was not possible


NEXT: dict[State, frozenset[State]] = {
    State.HELD: frozenset({State.CLEARED, State.DENIED, State.EXPIRED, State.REFUSED}),
    State.CLEARED: frozenset({State.APPLYING}),
    State.APPLYING: frozenset({State.VERIFYING, State.STALE, State.FAILED}),
    State.VERIFYING: frozenset({State.KEPT, State.UNDOING, State.FAILED}),
    State.UNDOING: frozenset({State.UNDONE, State.FAILED}),
}
RUNNING = frozenset({State.CLEARED, State.APPLYING, State.VERIFYING, State.UNDOING})


class IllegalMove(Exception):
    pass


@dataclass(slots=True)
class ActionRecord:
    id: str
    incident: str
    agent: str
    action: Action
    reason: str
    evidence: list[str]
    state: State
    created: float
    clearance: dict[str, Any]
    expect: str = ""
    updated: float = 0.0
    decided_by: str = ""  # the person who approved or denied it
    receipt: Receipt | None = None
    before: dict[str, float] = field(default_factory=dict)  # journey -> share of bad requests
    applied_at: float | None = None
    settled_at: float | None = None
    note: str = ""

    @property
    def is_running(self) -> bool:
        return self.state in RUNNING

    @property
    def is_final(self) -> bool:
        return self.state not in NEXT

    def as_dict(self) -> dict[str, Any]:
        raw = {f: getattr(self, f) for f in self.__slots__}
        raw["action"] = self.action.model_dump(mode="json", exclude_none=True)
        raw["state"] = self.state.value
        raw["receipt"] = asdict(self.receipt) if self.receipt else None
        return raw

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> ActionRecord:
        receipt = Receipt(**raw["receipt"]) if raw["receipt"] else None
        fixed = {"action": Action.model_validate(raw["action"]), "state": State(raw["state"])}
        return cls(**{**raw, **fixed, "receipt": receipt})


def canonical(value: Any) -> str:
    """The same data always gives the same bytes, or hashes of it would mean nothing."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True, allow_nan=False)


SCHEMA = """
CREATE TABLE IF NOT EXISTS actions(id TEXT PRIMARY KEY, state TEXT NOT NULL, body TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS incidents(id TEXT PRIMARY KEY, open INTEGER NOT NULL, body TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS audit(idx INTEGER PRIMARY KEY, entry TEXT NOT NULL) STRICT;
CREATE TABLE IF NOT EXISTS leases(name TEXT PRIMARY KEY, holder TEXT NOT NULL, epoch INTEGER NOT NULL,
                                  expires REAL NOT NULL) STRICT;
"""


class Store:
    def __init__(self, path: Path | str = ":memory:") -> None:
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=FULL")  # a commit that returned survives a power cut
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.executescript(SCHEMA)
        self.merkle = MerkleLog()
        self._depth = 0
        for (entry,) in self._db.execute("SELECT entry FROM audit ORDER BY idx"):
            self.merkle.append(entry.encode())

    def close(self) -> None:
        self._db.close()

    @contextmanager
    def transaction(self) -> Iterator[None]:
        """All or nothing. Nested uses join the outer one."""
        if self._depth:
            yield
            return
        self._db.execute("BEGIN IMMEDIATE")
        size = len(self.merkle)
        self._depth += 1
        try:
            yield
        except BaseException:
            self._db.execute("ROLLBACK")
            self.merkle.truncate(size)
            raise
        else:
            self._db.execute("COMMIT")
        finally:
            self._depth -= 1

    # ------------------------------------------------------------------ actions

    def add_action(self, record: ActionRecord) -> None:
        with self.transaction():
            self._db.execute(
                "INSERT INTO actions VALUES (?, ?, ?)",
                (record.id, record.state.value, canonical(record.as_dict())),
            )
            self.audit(record.created, f"action.{record.state}", self._essentials(record))

    def move(self, record: ActionRecord, to: State, ts: float, **changes: Any) -> None:
        """Change state, along an allowed edge only."""
        if to not in NEXT.get(record.state, frozenset()):
            raise IllegalMove(f"{record.id}: {record.state} -> {to}")
        self._write(record, to, ts, f"action.{to}", changes)

    def ask_again(self, record: ActionRecord, ts: float, **changes: Any) -> None:
        """The question stays open, but there are new reasons to think twice."""
        self._write(record, record.state, ts, "action.asked_again", changes)

    def _write(self, record: ActionRecord, to: State, ts: float, kind: str, changes: dict[str, Any]) -> None:
        """On disk first, in memory second.

        The update is conditional on the state we believe we are leaving, so two processes that both
        think they own an action cannot both move it.
        """
        body = {**record.as_dict(), "state": to.value, "updated": ts}
        for name, value in changes.items():
            body[name] = asdict(value) if isinstance(value, Receipt) else value
        with self.transaction():
            moved = self._db.execute(
                "UPDATE actions SET state = ?, body = ? WHERE id = ? AND state = ?",
                (to.value, canonical(body), record.id, record.state.value),
            )
            if moved.rowcount != 1:
                raise IllegalMove(f"{record.id} is no longer {record.state}")
            detail = {k: v for k, v in body.items() if k in changes and k != "clearance"}
            self.audit(ts, kind, {"id": record.id, "incident": record.incident, **detail})
        record.state, record.updated = to, ts
        for name, value in changes.items():
            setattr(record, name, value)

    @staticmethod
    def _essentials(record: ActionRecord) -> dict[str, Any]:
        raw = record.as_dict()
        keep = ("id", "incident", "agent", "action", "reason", "evidence", "clearance")
        return {k: raw[k] for k in keep}

    def actions(self) -> list[ActionRecord]:
        rows = self._db.execute("SELECT body FROM actions ORDER BY rowid")
        return [ActionRecord.from_dict(json.loads(body)) for (body,) in rows]

    # ------------------------------------------------------------------ incidents

    def save_incident(self, incident: Incident) -> None:
        self._db.execute(
            "INSERT INTO incidents VALUES (?, ?, ?) "
            "ON CONFLICT(id) DO UPDATE SET open = excluded.open, body = excluded.body",
            (incident.id, incident.is_open, canonical(incident.as_dict())),
        )

    def incidents(self) -> list[Incident]:
        rows = self._db.execute("SELECT body FROM incidents ORDER BY rowid")
        return [Incident.from_dict(json.loads(body)) for (body,) in rows]

    # ------------------------------------------------------------------ audit

    def audit(self, ts: float, kind: str, data: dict[str, Any]) -> None:
        with self.transaction():
            entry = canonical({"ts": ts, "kind": kind, "data": data})
            self._db.execute("INSERT INTO audit VALUES (?, ?)", (len(self.merkle), entry))
            self.merkle.append(entry.encode())

    def audit_raw(self, start: int = 0, limit: int = 200) -> list[tuple[int, str]]:
        """Entries as the exact text that was hashed."""
        rows = self._db.execute(
            "SELECT idx, entry FROM audit WHERE idx >= ? ORDER BY idx LIMIT ?", (start, limit)
        )
        return [(idx, entry) for idx, entry in rows]

    def audit_entries(self, start: int = 0, limit: int = 200) -> list[tuple[int, dict[str, Any]]]:
        return [(idx, json.loads(entry)) for idx, entry in self.audit_raw(start, limit)]

    # ------------------------------------------------------------------ leadership

    def lease(self, name: str, holder: str, now: float, ttl: float) -> int | None:
        """Take or renew a lease. Returns its epoch, or None while someone else holds it.

        The epoch grows every time the holder changes. It travels with every write to production, so a
        leader that was paused and wakes up late is recognised and refused.
        """
        with self.transaction():
            row = self._db.execute(
                "SELECT holder, epoch, expires FROM leases WHERE name = ?", (name,)
            ).fetchone()
            if row and row[0] != holder and row[2] > now:
                return None
            epoch = 1 if row is None else row[1] + (row[0] != holder)
            self._db.execute(
                "INSERT INTO leases VALUES (?, ?, ?, ?) ON CONFLICT(name) DO UPDATE "
                "SET holder = excluded.holder, epoch = excluded.epoch, expires = excluded.expires",
                (name, holder, epoch, now + ttl),
            )
            return int(epoch)
