"""Tells people when they are needed, through any webhook that accepts ``{"text": ...}``.

That covers Slack, Mattermost, Google Chat and Teams' workflows. Only a person's attention is asked for,
so only four things are ever sent: a decision is wanted, someone must take over, a change was undone,
and it is over.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import re
import urllib.request
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager

from ..control import ControlLoop
from ..incidents import Event, Incident

log = logging.getLogger(__name__)


def harmless(text: str) -> str:
    """Text without the markup that chat programs act on.

    An agent's summary ends up in the team's chat. It must not be able to dress up a link as a button
    that says "approve", or to call everybody.
    """
    text = text[:1000].translate({ord("<"): "\u2039", ord(">"): "\u203a"}).replace("](", "] (")
    return re.sub(r"@(?=(?:channel|here|all|everyone)\b)", "@\u200b", text)


class Notifier:
    def __init__(self, url: str, home: str = "") -> None:
        self._url, self._home = url, home
        self._read: dict[str, int] = {}  # incident -> how many of its events were looked at
        self._queue: asyncio.Queue[str] = asyncio.Queue(100)

    def catch_up(self, loop: ControlLoop) -> None:
        """What happened before a restart has been told already."""
        self._read = {i.id: len(i.events) for i in loop.desk.incidents.values()}

    def look(self, loop: ControlLoop) -> None:
        """Called after every change of state. Never waits: news that cannot be queued is dropped."""
        if loop.epoch is None:
            return self.catch_up(loop)  # whoever leads does the talking
        for incident in loop.desk.incidents.values():
            events = incident.events[self._read.get(incident.id, 0) :]
            self._read[incident.id] = len(incident.events)
            for text in self._news(incident, events):
                plain = harmless(text)
                with contextlib.suppress(asyncio.QueueFull):
                    self._queue.put_nowait(f"{plain}\n{self._home}" if self._home else plain)
        return None

    @staticmethod
    def _news(incident: Incident, events: list[Event]) -> Iterator[str]:
        hurt = " and ".join(sorted(incident.journeys)) or "nobody yet"
        for event in events:
            match event.kind:
                case "action.held":
                    yield f"Your decision is needed. {event.text}. Affected: {hurt}."
                case "escalated":
                    yield f"A person has to take over. {event.text} Affected: {hurt}."
                case "action.undone":
                    yield f"Undone: {event.text}."
                case "resolved":
                    minutes = (event.ts - incident.opened_at) / 60
                    yield f"Over after {minutes:.0f} min: {hurt} are fine again."

    @asynccontextmanager
    async def running(self) -> AsyncIterator[None]:
        task = asyncio.create_task(self._send_all())
        try:
            yield
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def _send_all(self) -> None:
        while True:
            text = await self._queue.get()
            for wait in (1, 5, 25, None):
                try:
                    await asyncio.to_thread(self._send, text)
                    break
                except Exception as error:
                    # The URL is a secret, and some error messages contain it.
                    log.warning("a notification could not be delivered: %s", type(error).__name__)
                    if wait:
                        await asyncio.sleep(wait)

    def _send(self, text: str) -> None:
        body = json.dumps({"text": text}).encode()
        request = urllib.request.Request(self._url, body, {"Content-Type": "application/json"})
        with urllib.request.urlopen(request, timeout=10):
            pass
