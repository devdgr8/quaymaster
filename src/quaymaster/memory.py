"""What was learned before: runbooks written by people, and incidents that were resolved."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from .ds.bm25 import SearchIndex
from .incidents import Incident
from .store import ActionRecord, State


class Memory:
    def __init__(self, runbooks: Path | None = None) -> None:
        self._index = SearchIndex()
        self._entries: dict[str, dict[str, Any]] = {}
        for path in sorted(runbooks.glob("*.md")) if runbooks else ():
            text = path.read_text()
            title = text.splitlines()[0].lstrip("# ") if text else path.stem
            self._add(f"runbook/{path.stem}", title, text)

    def __len__(self) -> int:
        return len(self._entries)

    def _add(self, key: str, title: str, text: str) -> None:
        self._entries[key] = {"source": key, "title": title, "text": text[:3000]}
        self._index.add(key, f"{title}\n{text}")

    def remember(self, incident: Incident, actions: list[ActionRecord]) -> None:
        """File a resolved incident, so that the next similar one starts with an answer."""
        worked = [r for r in actions if r.state is State.KEPT]
        failed = [r for r in actions if r.state is State.UNDONE]
        lines = [
            f"Users of {', '.join(sorted(incident.journeys)) or 'nothing yet'} were affected.",
            f"Suspects: {', '.join(incident.suspects[:3])}.",
            *(e.text for e in incident.evidence if e.kind in ("cause", "change")),
            *(f"Worked: {r.action}. {r.note}." for r in worked),
            *(f"Did not work: {r.action}. {r.note}." for r in failed),
        ]
        cause = worked[0].action.service if worked else (incident.suspects or ["unknown"])[0]
        self._add(incident.id, f"Past incident {incident.id}, cause {cause}", "\n".join(lines[:20]))

    def search(self, query: str, limit: int = 3) -> list[dict[str, Any]]:
        return [self._entries[key] for key, _ in self._index.search(query, limit)]
