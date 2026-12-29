"""Writes the numbers in the documentation, straight from the results, so that the two cannot disagree.

    uv run python bench/report.py        # after running a benchmark

A block between ``<!-- measured: NAME -->`` and ``<!-- /measured -->`` belongs to this script. A test
fails if somebody edits one by hand, or forgets to run this after a new measurement.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
RESULTS = ROOT / "bench" / "results"
PAGES = [ROOT / "README.md", *(ROOT / "docs" / f"{n}.md" for n in ("DESIGN", "DSA", "BENCHMARKS"))]
BLOCK = re.compile(r"(<!-- measured: ([\w-]+) -->\n).*?(<!-- /measured -->)", re.DOTALL)


def results(name: str) -> Any:
    return json.loads((RESULTS / f"{name}.json").read_text())


def table(head: Iterable[str], rows: Iterable[Iterable[str]]) -> str:
    """The first column is text, the others are numbers."""
    head = list(head)
    lines = [head, ["---", *("---:" for _ in head[1:])], *rows]
    return "".join(f"| {' | '.join(line)} |\n" for line in lines)


def _as_text(text: str) -> str:
    """The same table, with every column aligned to the left."""
    return text.replace("---:", "---")


def seconds(x: float | None) -> str:
    return "–" if x is None else f"{x:.0f} s"


def short(ms: float) -> str:
    return f"{ms:.1f} ms" if ms < 10 else f"{ms:.0f} ms"


# --------------------------------------------------------------------------- the simulated shop


def teams() -> str:
    names = {
        "nobody": "Nobody acts",
        "reckless, no gate": "Reckless agent, no gate",
        "reckless, gate, trusted by mistake": "Reckless agent, gate, trusted by mistake",
        "reckless, gate": "Reckless agent, gate",
        "playbook, gate, unaware of the lag": "Playbook, gate, not told that numbers lag",
        "playbook, gate": "**Playbook, gate**",
        "playbook, gate, just installed": "Playbook, gate, half a minute after the installation",
    }
    found = results("chaos")["teams"]
    return table(
        ("", "Ended well", "Wrong changes", "Requests that failed", "Worst incident"),
        (
            (
                text,
                f"{found[name]['right_outcome']:.0%}",
                f"{found[name]['wrong_changes']:,}",
                f"{found[name]['bad_requests']:.1%}",
                f"{found[name]['worst_bad_requests']:.1%}",
            )
            for name, text in names.items()
        ),
    )


def faults() -> str:
    rows = results("chaos")["faults"]
    return table(
        ("Fault", "Ended well", "Wrong, undone", "Noticed", "Users fine", "Failed", "If nobody acts"),
        (
            (
                f"`{name}`",
                f"{r['right_outcome']:.0%}",
                str(r["wrong_changes"]),
                seconds(r["median_seconds_to_detect"]),
                seconds(r["median_seconds_until_users_are_fine"]),
                f"{r['bad_requests']:.2%}",
                f"{r['bad_requests_if_nobody_acts']:.2%}",
            )
            for name, r in rows.items()
        ),
    )


def ranking() -> str:
    rows = results("chaos")["ranking"]
    levels = ("clean", "noisy", "very noisy", "blind spots")
    out = table(
        ("First suspect is the cause", *(level.capitalize() for level in levels), "Against the full ranking"),
        (
            (
                name.capitalize(),
                *(f"{r[level][0]:.1%}" for level in levels),
                f"{v['full_only']} to {v['this_only']}, p = {v['p']:.2g}"
                if (v := r.get("versus_full"))
                else "",
            )
            for name, r in rows.items()
        ),
    )
    return out


def walk() -> str:
    rows = results("chaos")["ranking"]["without the graph walk"]["versus_full"]
    n = results("chaos")["first_guesses"]
    return (
        f"In {n:,} simulated incidents the ranking *with* the walk was right {rows['full_only']} times when "
        f"the one without it was wrong. The reverse happened {_times(rows['this_only'])}.\n"
    )


def _times(n: int) -> str:
    return {0: "never", 1: "once"}.get(n, f"{n} times")


# --------------------------------------------------------------------------- recorded faults: RCAEval


def rcaeval() -> str:
    found = results("rcaeval_re1")["systems"]
    names = {
        "OB": "Online Boutique (tuned on)",
        "SS": "Sock Shop (held out)",
        "TT": "Train Ticket (held out)",
    }
    methods = {
        "chance": "Any order",
        "prior": "Knows which services ever break, reads no data",
        "maxdev": "Largest deviation first",
        "baro": "BARO (FSE'24), reimplemented",
        "quaymaster": "**Quaymaster**",
    }
    head = [""]
    for system, title in names.items():
        head += [f"{title}, {found[system]['candidates']:.0f} services: AC@1", "Avg@5"]
    return table(
        head,
        (
            (text, *(f"{found[system][method][k]:.3f}" for system in names for k in ("ac1", "avg5")))
            for method, text in methods.items()
        ),
    )


def lead() -> str:
    held = results("rcaeval_re1")["held_out"]
    one, (low, high) = 100 * held["ac1"]["lead"], (100 * x for x in held["ac1"]["ci95"])
    avg, (least, most) = held["avg5"]["lead"], held["avg5"]["ci95"]
    return (
        f"Over the {held['cases']} held-out cases Quaymaster's first suspect is right {one:.1f} percentage "
        f"points more often than BARO's (95% interval of a paired bootstrap: {low:.1f} to {high:.1f}). "
        f"For Avg@5 the lead is {avg:.3f} ({least:.3f} to {most:.3f}).\n"
    )


# --------------------------------------------------------------------------- a real cluster


def _drills() -> dict[str, tuple[str, list[tuple[float, str]]]]:
    """name -> (what was broken, [(seconds, what happened)]), from the output of e2e/drill.py."""
    found: dict[str, tuple[str, list[tuple[float, str]]]] = {}
    log: list[tuple[float, str]] = []
    for line in (RESULTS / "drills.txt").read_text().splitlines():
        if head := re.match(r"^([a-z-]+): (.+)$", line):
            log = []
            found[head[1]] = (head[2], log)
        elif event := re.match(r"^ +([\d.]+) s  (.+)$", line):
            log.append((float(event[1]), event[2]))
    return found


def drills() -> str:
    def when(log: list[tuple[float, str]], *kinds: str) -> str:
        at = [t for t, text in log if text.startswith(tuple(f"[{k}]" for k in kinds))]
        return seconds(at[0]) if at else "–"

    def verdict(log: list[tuple[float, str]]) -> str:
        texts = [x for _, x in log if x.startswith(("[action.kept]", "[action.failed]", "[action.undone]"))]
        if not texts:
            refused = sum(x.endswith(": refused") for _, x in log)
            return f"{refused} of {refused} attempts refused" if refused else "never two leaders at once"
        kind, _, rest = texts[0].partition("] ")
        return f"{kind.removeprefix('[action.')}: {rest.partition(': ')[2]}"

    return table(
        ("Drill", "What happens", "Noticed", "Changed", "Verdict after", "Verdict"),
        (
            (
                f"`{name}`",
                story,
                when(log, "opened"),
                when(log, "action.verifying"),
                when(log, "action.kept", "action.failed", "action.undone"),
                verdict(log),
            )
            for name, (story, log) in _drills().items()
        ),
    ).replace("| --- | ---: | ---: | ---: | ---: | ---: |", "| --- | --- | ---: | ---: | ---: | --- |")


# --------------------------------------------------------------------------- speed


def rounds() -> str:
    s = results("speed")
    out = f"**Measured** on one core ({s['machine']}):\n\n"
    out += table(
        ("Services", "Calls", "One round, p50", "p99", "Rank the causes", "Blast radius", "Memory"),
        (
            (
                f"{r['services']:,}",
                f"{r['calls']:,}",
                short(r["round_p50_ms"]),
                short(r["round_p99_ms"]),
                short(r["rank_ms"]),
                short(r["blast_radius_ms"]),
                f"{r['memory_mb']:.0f} MB",
            )
            for r in s["rounds"]
        ),
    )
    size, share = s["rounds"][-1]["services"], s["rounds"][-1]["round_p99_ms"] / 15_000
    return f"{out}\nWith {size:,} services a round takes {share:.1%} of the 15 seconds until the next one.\n"


def ingest() -> str:
    s = results("speed")
    return table(
        ("Senders at once", "Batches/s", "Measurements/s", "p50", "p99", "Batches per flush"),
        (
            (
                str(r["senders"]),
                f"{r['batches_per_s']:,.0f}",
                f"{r['points_per_s']:,.0f}",
                short(r["p50_ms"]),
                short(r["p99_ms"]),
                f"{r['batches_per_flush']:.1f}",
            )
            for r in s["ingest"]
        ),
    )


def micro(x: float) -> str:
    return f"{x:.1f} µs" if x < 10 else f"{x:.0f} µs" if x < 1000 else f"{x / 1000:.0f} ms"


def structures() -> str:
    return table(
        ("Task", "Size", "The obvious way", "", "Here", "Faster"),
        (
            (
                r["what"],
                r["size"],
                r["instead_of"],
                micro(r["plain_us"]),
                micro(r["ours_us"]),
                f"{r['times']:,.0f}×",
            )
            for r in results("speed")["structures"]
        ),
    )


def _against(n: int) -> Callable[[], str]:
    def text() -> str:
        r = results("speed")["structures"][n]
        ours, plain = micro(r["ours_us"]), micro(r["plain_us"])
        return f"**Measured:** {ours} with {r['size']}. {r['instead_of'].capitalize()} takes {plain}.\n"

    return text


def sketch() -> str:
    s = results("speed")["sketch"]
    n, buckets, error = s["values"], s["buckets"], s["worst_error"]
    return (
        f"**Measured:** {n:,} latencies, split over four pods and merged again, fit into {buckets} buckets. "
        f"The worst error from p50 to p99.9 is {error:.2%}.\n"
    )


def group_commit() -> str:
    s = results("speed")
    most, alone = s["ingest"][-1], s["flush_each_per_s"]
    shared, rate = most["batches_per_flush"], most["batches_per_s"]
    return (
        f"**Measured:** with {most['senders']} senders at once, {shared:.0f} batches share a flush, and "
        f"{rate:,.0f} batches a second are on disk before they are acknowledged. "
        f"One flush for each would allow {alone:,.0f}.\n"
    )


# --------------------------------------------------------------------------- the front page


def headline() -> str:
    chaos, rca, speed = results("chaos"), results("rcaeval_re1"), results("speed")
    teams, incidents, cases = chaos["teams"], chaos["incidents_per_team"], rca["held_out"]["cases"]
    ours, wild, idle = teams["playbook, gate"], teams["reckless, no gate"], teams["nobody"]
    tamed, kinds, largest = teams["reckless, gate"], len(chaos["faults"]), speed["rounds"][-1]

    def first_right(method: str) -> str:
        return f"{sum(rca['systems'][s][method]['ac1'] for s in ('SS', 'TT')) / 2:.0%}"

    def drill(kind: str) -> str:
        return next(seconds(t) for t, text in _drills()["bad-release"][1] if text.startswith(kind))

    rcaeval = "[RCAEval](https://github.com/phamquiluan/RCAEval)"
    rows = [
        (
            f"Incidents that end the way a good engineer would want ({incidents} simulated, {kinds} kinds)",
            f"**{ours['right_outcome']:.0%}**",
            f"{idle['right_outcome']:.0%} if nobody acts, {wild['right_outcome']:.0%} without the gate",
        ),
        (
            "User requests that fail during those incidents",
            f"**{ours['bad_requests']:.1%}**",
            f"{idle['bad_requests']:.1%} if nobody acts",
        ),
        (
            "Wrong changes by an agent that proposes anything at all",
            f"**{tamed['wrong_changes']}** with the gate",
            f"{wild['wrong_changes']:,} without it",
        ),
        (
            f"First suspect is the true cause ({cases} recorded faults in two systems it was never tuned on, "
            f"{rcaeval})",
            f"**{first_right('quaymaster')}**",
            f"{first_right('baro')} for BARO (FSE'24)",
        ),
        (
            "Broken release on a real Kubernetes cluster: noticed, and the fix proven ([fast settings]"
            "(docs/BENCHMARKS.md#3-does-it-work-on-a-real-cluster))",
            f"**{drill('[opened]')}**, **{drill('[action.kept]')}**",
            "",
        ),
        (
            f"One round of decisions for {largest['services']:,} services, p99, on one core",
            f"**{short(largest['round_p99_ms'])}**",
            "every 15 s",
        ),
    ]
    return _as_text(table(("", "Quaymaster", "For comparison"), rows))


BLOCKS: dict[str, Callable[[], str]] = {
    "headline": headline,
    "teams": teams,
    "faults": faults,
    "ranking": ranking,
    "walk": walk,
    "rcaeval": rcaeval,
    "lead": lead,
    "drills": drills,
    "rounds": rounds,
    "ingest": ingest,
    "structures": structures,
    "sliding": _against(0),
    "merkle": _against(1),
    "bm25": _against(2),
    "seek": _against(3),
    "templates": _against(4),
    "ddsketch": sketch,
    "group-commit": group_commit,
}


def filled(text: str) -> str:
    return BLOCK.sub(lambda m: f"{m[1]}{BLOCKS[m[2]]()}{m[3]}", text)


if __name__ == "__main__":
    for page in PAGES:
        before = page.read_text()
        page.write_text(after := filled(before))
        note = "" if before == after else ", updated"
        print(f"{page.relative_to(ROOT)}: {len(BLOCK.findall(before))} blocks{note}")
