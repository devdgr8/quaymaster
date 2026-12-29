"""Record incidents and pack them, with the bridge itself, into one HTML file that needs no server.

    uv run python scripts/record.py                       # writes docs/replay/index.html
    uv run python scripts/record.py --repo https://github.com/you/quaymaster

The page is the real dashboard. Only the source of its frames differs: a recording of the simulated
shop instead of a live stream.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import gzip
import html
import itertools
import json
import random
import re
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from quaymaster.agent import Agent
from quaymaster.agent.case import Case
from quaymaster.agent.playbook import Playbook
from quaymaster.control import ControlLoop
from quaymaster.memory import Memory
from quaymaster.policy import Policy
from quaymaster.server.demo import CONFIG, INTERVAL
from quaymaster.server.view import snapshot
from quaymaster.sim.provider import SimProvider
from quaymaster.sim.scenarios import SCENARIOS
from quaymaster.sim.shop import build_shop
from quaymaster.store import State, Store
from quaymaster.types import Action, Kind

ROOT = Path(__file__).resolve().parents[1]
STATIC = ROOT / "src/quaymaster/server/static"
START = 1_790_000_000.0


class Trainee:
    """A scripted agent. It overdoes the first attempt, reads the refusal, and corrects itself."""

    name = "trainee"

    async def investigate(self, case: Case) -> None:
        top = case.rank_causes()[0]
        wanted, evidence = 9, [top["evidence_id"]]
        for _ in range(2):
            action = Action(kind=Kind.SCALE, service=top["service"], replicas=wanted)
            answer = case.propose(action, f"{top['service']} is short of CPU, so give it more", evidence)
            if answer["verdict"] != "refused":
                return
            wanted = next(r["most"] for r in answer["reasons"] if "most" in r)


@dataclass(frozen=True)
class Story:
    title: str
    intro: str
    fault: str
    agent: Callable[[], Agent] = Playbook
    trusted: bool = True
    think: int = 0  # ticks a person takes to answer
    seed: int = 1
    more: int = field(default=6)  # ticks to keep recording after it is over


STORIES = (
    Story("A bad release, found and rolled back",
          "Someone is about to ship a payments release that throws on some orders.", "bad-deploy"),
    Story("The obvious suspect is innocent",
          "Search is about to ship a release. A minute later something else breaks.", "decoy-deploy"),
    Story("The fix does not help, so it is undone",
          "Payments ships a harmless release. Seconds later an API key expires, so the release looks guilty.",
          "expired-key"),
    Story("An agent asks for too much",
          "A rush of orders is coming and the database is nearly full. The agent is a scripted trainee.",
          "checkout-rush", agent=Trainee),
    Story("A person has the last word",
          "In this one nobody is trusted to act alone, so every change waits for a person.",
          "runaway-scale", trusted=False, think=7),
)  # fmt: skip

CALM = 5  # ticks shown before the fault


async def play(story: Story) -> dict[str, Any]:
    world, ids = build_shop(story.seed, step=INTERVAL, start=START), itertools.count(1)
    agent = story.agent()
    policy = Policy(trusted_agents=frozenset({agent.name}) if story.trusted else frozenset())
    loop = ControlLoop(SimProvider(world), Store(), policy, CONFIG, agent=agent,
                       memory=Memory(ROOT / "runbooks"), new_id=lambda: f"{next(ids):04d}")  # fmt: skip
    frames: list[dict[str, Any]] = []
    held_for = after = 0
    for n in itertools.count(-60):
        if n == CALM:
            SCENARIOS[story.fault].inject(world, random.Random(story.seed))
        loop.tick(world.step())
        for incident in loop.wanting():
            await loop.investigate(incident)
        if n >= 0:
            frames.append(json.loads(json.dumps(tidy(snapshot(loop)))))
        for r in list(loop.records.values()):
            if r.state is State.HELD:
                held_for += 1
                if held_for > story.think:
                    loop.decide(r.id, "you", True)
        incidents = list(loop.desk.incidents.values())
        over = incidents and all(i.phase in ("resolved", "escalated") for i in incidents)
        after += bool(over)
        if after > story.more or n > 200:
            break
    log = loop.store.merkle
    print(f"{story.title}: {len(frames)} frames, ended {incidents[0].phase}")
    return {
        "title": story.title,
        "intro": story.intro,
        "quiet": CALM + 1,
        "frames": changes(frames),
        "audit": {"size": len(log), "root": log.root().hex(), "entries": loop.store.audit_raw(0, 1000)},
    }


def tidy(frame: dict[str, Any]) -> dict[str, Any]:
    """Nobody needs six digits on a dashboard, and noise in the last ones does not compress."""
    for service in frame["services"]:
        for key, value in service.items():
            if isinstance(value, float):
                service[key] = 0 if value < 5e-4 and key in ("errors", "failing") else float(f"{value:.3g}")
    for call in frame["calls"]:
        call[2], call[3] = float(f"{call[2]:.2g}"), 0 if call[3] < 5e-3 else round(call[3], 2)
    return frame


def changes(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """The first frame in full, then only the top-level parts that changed."""
    out: list[dict[str, Any]] = []
    last: dict[str, Any] = {}
    for frame in frames:
        out.append({k: v for k, v in frame.items() if last.get(k) != v})
        last = frame
    return out


def bundle(recording: str, repo: str) -> str:
    """Inline the stylesheet, fonts and scripts. Modules become one script, in dependency order."""

    def font(match: re.Match[str]) -> str:
        data = base64.b64encode((STATIC / match[1]).read_bytes()).decode()
        return f"url(data:font/woff2;base64,{data})"

    css = re.sub(r"url\((fonts/[\w.-]+)\)", font, (STATIC / "style.css").read_text())
    parts = []
    for name in ("util", "chart", "panels", "audit", "source", "app"):
        code = (STATIC / f"{name}.js").read_text()
        code = re.sub(r"^import .*?;\n", "", code, flags=re.MULTILINE | re.DOTALL)
        parts.append(re.sub(r"^export ", "", code, flags=re.MULTILINE))
    page = (STATIC / "index.html").read_text()
    about = (
        "A recorded incident in a simulated shop, shown on Quaymaster's dashboard: a sea chart of services, "
        "where depth means calls away from the user. Play it, scrub through it, and read the clearance slip "
        "that decides whether an AI agent may change production."
    )
    link = f' <a href="{html.escape(repo)}">Source and design documents</a>.' if repo else ""
    note = (
        '<footer class="colophon"><p>Quaymaster stands between AI agents and production. An agent proposes '
        "one change; twelve checks against live data clear it, hold it for a person or refuse it; a cleared "
        f"change is verified, and undone if users are not better off.{link}</p>"
        "<p>Recorded with a simulated shop. The frames are what the control loop produced, unedited.</p>"
        "</footer>"
    )
    meta = '<meta name="{}" content="{}">'
    head = "\n".join(meta.format(name, html.escape(about)) for name in ("claude:search", "description"))
    page = page.replace("<title>Quaymaster bridge</title>", f"<title>Quaymaster replay</title>\n{head}")
    page = page.replace('<link rel="stylesheet" href="style.css">', f"<style>\n{css}</style>")
    page = page.replace('<script type="module" src="app.js"></script>\n', "")
    script = "\n".join(parts).replace("</script", "<\\/script")
    data = f'<script id="recording" type="text/plain">{recording}</script>'
    return page.replace("</body>", f'{note}\n{data}\n<script type="module">\n{script}</script>\n</body>')


async def main() -> None:
    raw_help = argparse.RawDescriptionHelpFormatter
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=raw_help)
    parser.add_argument("--out", type=Path, default=ROOT / "docs/replay/index.html")
    parser.add_argument("--repo", default="", help="link to the source code")
    args = parser.parse_args()
    stories = [await play(story) for story in STORIES]
    raw = json.dumps(stories, ensure_ascii=False, separators=(",", ":")).encode()
    packed = base64.b64encode(gzip.compress(raw, 9, mtime=0)).decode()
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(bundle(packed, args.repo))
    print(f"{args.out}: {args.out.stat().st_size / 1024:.0f} KB (recording {len(raw) / 1024:.0f} KB raw)")


if __name__ == "__main__":
    asyncio.run(main())
