"""Break the shop on purpose, many times, and compare who is left to look after it.

    uv run python bench/chaos.py                 # everything, a few minutes
    uv run python bench/chaos.py --seeds 3       # a quick look

Every team faces exactly the same faults. "No gate" runs the same agent with its actions applied
unchecked and never undone; that shortcut exists only in this file, not in the product.

The simulator and the playbook have the same author, so these numbers show that the safety machinery
does its job. They do not show how well root causes are found in the wild: bench/rcaeval.py does that,
on public data recorded by other people.
"""

from __future__ import annotations

import argparse
import asyncio
import itertools
import json
import math
import random
import statistics
import sys
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from quaymaster.agent import Agent, Case
from quaymaster.control import ControlLoop, LoopConfig
from quaymaster.incidents import Phase
from quaymaster.policy import Policy
from quaymaster.rca.engine import Weights, rank
from quaymaster.sim.averaging import Averaged
from quaymaster.sim.provider import SimProvider
from quaymaster.sim.reckless import Reckless
from quaymaster.sim.scenarios import SCENARIOS
from quaymaster.sim.shop import build_shop
from quaymaster.slo import SloConfig
from quaymaster.store import ActionRecord, State, Store
from quaymaster.telemetry import DetectorConfig
from quaymaster.types import Batch, Check, Clearance, Metric, Proposal, Verdict

STEP = 5.0
WINDOW = 30.0  # nobody sees the truth, only averages over the last seconds, as from Prometheus
WARMUP, AFTER = 90, 180  # ticks: 7.5 minutes of calm, then 15 minutes with the fault
NEWBORN = 6  # ticks of calm, and no more, for a shop that was installed just now
FIRST_SEED = 6000  # the unit tests use smaller ones
FINE = SloConfig().page_at * SloConfig().budget  # users are "fine" below the rate that pages someone


class Nobody:
    name = "nobody"

    async def investigate(self, case: Case) -> None:
        case.escalate("nobody is looking")


class NoGate(ControlLoop):
    """What an agent with direct access to production amounts to."""

    def _clear(self, agent: str, proposal: Proposal, without: str = "") -> Clearance:
        target = self.inventory().get(proposal.action.service)
        verdict = Verdict.CLEARED if target and not target.external else Verdict.REFUSED
        checks = (Check("none", verdict, "nothing was checked"),)
        expect = target.version if target else ""
        return Clearance(verdict, checks, proposal.action, agent, proposal.incident, self.now, expect)

    def _advance(self, record: ActionRecord, epoch: int) -> None:
        super()._advance(record, epoch)
        if record.state is State.VERIFYING:
            self.store.move(record, State.KEPT, self.now, note="not verified")
            incident = self.desk.incidents[record.incident]
            incident.phase, incident.look_at = Phase.INVESTIGATING, self.now + 45


@dataclass(frozen=True, slots=True)
class Team:
    agent: str
    trusted: bool = False  # does policy let it act without asking?
    loop: type[ControlLoop] = ControlLoop
    lag: float = WINDOW  # what the system believes about its own measurements
    newborn: bool = False  # nobody knows yet what is normal, and there is no earlier release to go back to


TEAMS = {
    "nobody": Team("nobody"),
    "reckless, no gate": Team("reckless", trusted=True, loop=NoGate),
    "reckless, gate, trusted by mistake": Team("reckless", trusted=True),
    "reckless, gate": Team("reckless"),
    "playbook, gate, unaware of the lag": Team("playbook", trusted=True, lag=0),
    "playbook, gate": Team("playbook", trusted=True),
    "playbook, gate, just installed": Team("playbook", trusted=True, newborn=True),
}
ABLATIONS = {
    "full ranking": Weights(),
    "without the graph walk": Weights(walk=0),
    "without recent changes": Weights(change=0),
    "own evidence only": Weights(0, 0),
}
# noise on every reading, share of readings lost, share of metrics never collected
TELEMETRY = {"clean": (0.0, 0.0, 0.0), "noisy": (0.25, 0.1, 0.0), "very noisy": (0.5, 0.3, 0.0),
             "blind spots": (0.1, 0.05, 0.35)}  # fmt: skip


@dataclass(slots=True)
class Result:
    scenario: str
    team: str
    seed: int
    bad: float  # share of user requests that failed or were slow after the fault
    detected: float | None
    fixed: float | None  # seconds until users were fine for good
    right: bool  # ended the way a good engineer would want
    wrong_actions: int  # changes to production that were not a fix
    rank: int  # where the true cause stood when first looked at; 0 if nothing was ranked


def share(counts: list[tuple[float, float]], ticks: int) -> float:
    """Bad requests as a share of all requests over the last few ticks."""
    (bad0, all0), (bad1, all1) = counts[max(0, len(counts) - 1 - ticks)], counts[-1]
    return (bad1 - bad0) / (all1 - all0)


async def _play(scenario: str, team: str, seed: int) -> Result:
    sc, world, ids = SCENARIOS[scenario], build_shop(seed, step=STEP), itertools.count(1)
    t, lens = TEAMS[team], Averaged(WINDOW)
    agents: dict[str, Agent | None] = {"nobody": Nobody(), "reckless": Reckless(seed), "playbook": None}
    cfg = LoopConfig(DetectorConfig(interval=STEP, lag=t.lag), SloConfig(short=60, long=300))
    policy = Policy(trusted_agents=frozenset({t.agent}) if t.trusted else frozenset())
    loop = t.loop(
        SimProvider(world), Store(), policy, cfg, agent=agents[t.agent], new_id=lambda: f"{next(ids):04d}"
    )
    first_rank = 0

    async def tick() -> None:
        nonlocal first_rank
        loop.tick(lens(world.step()))
        for incident in loop.wanting():
            await loop.investigate(incident)
            if not first_rank and incident.suspects:
                places = [n for n, s in enumerate(incident.suspects, 1) if s in sc.causes]
                first_rank = min(places, default=99)

    if t.newborn:
        world.install()
    for _ in range(NEWBORN if t.newborn else WARMUP):
        await tick()
    assert not loop.desk.incidents, "a false alarm before anything was broken"
    sc.inject(world, random.Random(seed))
    began, bad0, all0 = world.now, world.bad_requests, world.total_requests
    counts = [(world.bad_requests, world.total_requests)]
    last_bad = began
    for _ in range(AFTER):
        await tick()
        counts.append((world.bad_requests, world.total_requests))
        if share(counts, 3) > FINE:
            last_bad = world.now

    incidents = list(loop.desk.incidents.values())
    ran = [r for r in loop.records.values() if r.receipt]
    wrong = [r for r in ran if not sc.is_right(r.action)]
    kept = [r for r in ran if r.state in (State.KEPT, State.VERIFYING)]
    handed_over = any(i.phase in (Phase.ESCALATED, Phase.WAITING) for i in incidents)
    fine = share(counts, 12) <= FINE  # over the last minute
    tidy = all(r not in kept for r in wrong)  # a mistake is counted, but forgiven once it is undone
    if sc.quiet:
        right = not ran
    elif sc.needs_human:
        right = handed_over and tidy
    else:
        right = fine and tidy and any(sc.is_right(r.action) for r in kept)
    return Result(
        scenario=scenario,
        team=team,
        seed=seed,
        bad=(world.bad_requests - bad0) / (world.total_requests - all0),
        detected=min((i.opened_at for i in incidents), default=None) and incidents[0].opened_at - began,
        fixed=last_bad - began if fine else None,
        right=right,
        wrong_actions=len(wrong),
        rank=first_rank,
    )


def play(job: tuple[str, str, int]) -> Result:
    return asyncio.run(_play(*job))


def degrade(batch: Batch, rng: random.Random, level: str, missing: set[tuple[str, str]]) -> Batch:
    """What a real monitoring system might have made of the same instant."""
    noise, lost, _ = TELEMETRY[level]
    samples = [
        (s, m, v if m is Metric.RESTARTS else max(0.0, v * rng.gauss(1, noise)))
        for s, m, v in batch.samples
        if (s, m) not in missing and rng.random() >= lost
    ]
    calls = [
        (a, b, max(0.0, r * rng.gauss(1, noise)), min(1.0, max(0.0, e * rng.gauss(1, noise))))
        for a, b, r, e in batch.calls
        if rng.random() >= lost
    ]
    return batch.model_copy(update={"samples": samples, "calls": calls})


def first_guess(job: tuple[str, str, int]) -> tuple[str, dict[str, int]]:
    """Rank once, 10 s after the page, with every version of the ranking on the same telemetry."""
    scenario, level, seed = job
    sc, world, rng = SCENARIOS[scenario], build_shop(seed, step=STEP), random.Random(seed)
    doors = {n for n, s in world.services.items() if s.journey_rps}
    metrics = (Metric.LATENCY, Metric.CPU, Metric.ERRORS, Metric.MEM)
    share = TELEMETRY[level][2]
    missing = {(s, str(m)) for s in world.services if s not in doors for m in metrics if rng.random() < share}
    cfg = LoopConfig(DetectorConfig(interval=STEP, lag=WINDOW), SloConfig(short=60, long=300))
    loop, lens = ControlLoop(SimProvider(world), Store(), cfg=cfg), Averaged(WINDOW)
    for _ in range(WARMUP):
        loop.tick(degrade(lens(world.step()), rng, level, missing))
    loop.desk.incidents.clear()  # noise can raise a false alarm; this measures ranking, not detection
    sc.inject(world, random.Random(seed))
    for _ in range(AFTER):
        loop.tick(degrade(lens(world.step()), rng, level, missing))
        for i in loop.wanting():
            found = {
                name: rank(loop.telemetry, i.journeys, i.onset, among=i.services, weights=w)
                for name, w in ABLATIONS.items()
            }
            return level, {
                name: next((n for n, s in enumerate(ranked, 1) if s.service in sc.causes), 99)
                for name, ranked in found.items()
            }
    return level, {}


def sign_test(wins: int, losses: int) -> float:
    """How surprising this split would be if both versions were equally good."""
    n = wins + losses
    tail = sum(math.comb(n, k) for k in range(min(wins, losses) + 1)) / 2**n
    return min(1.0, 2 * tail)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    parser.add_argument("--seeds", type=int, default=20)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--json", type=Path)
    parser.add_argument("--strict", action="store_true", help="fail if a promise is broken, for the CI")
    args = parser.parse_args()
    seeds = range(FIRST_SEED, FIRST_SEED + args.seeds)
    with ProcessPoolExecutor(args.workers) as pool:
        jobs = [(s, t, seed) for s in SCENARIOS for t in TEAMS for seed in seeds]
        results = list(pool.map(play, jobs, chunksize=8))
        looks = [(s, level, seed) for s in SCENARIOS for level in TELEMETRY for seed in seeds]
        guesses = list(pool.map(first_guess, looks, chunksize=8))

    n = len(SCENARIOS) * args.seeds
    print(f"{n} incidents per team ({len(SCENARIOS)} faults x {args.seeds} seeds)\n")
    print(f"{'':<36}{'right outcome':>14}{'wrong changes':>15}{'bad requests':>14}{'worst case':>12}")
    summary = {}
    for team in TEAMS:
        rows = [r for r in results if r.team == team]
        summary[team] = {
            "right_outcome": sum(r.right for r in rows) / n,
            "wrong_changes": sum(r.wrong_actions for r in rows),
            "bad_requests": statistics.mean(r.bad for r in rows),
            "worst_bad_requests": max(r.bad for r in rows),
        }
        s = summary[team]
        print(
            f"{team:<36}{s['right_outcome']:>14.1%}{s['wrong_changes']:>15}"
            f"{s['bad_requests']:>14.2%}{s['worst_bad_requests']:>12.1%}"
        )

    print("\nplaybook, gate, by fault")
    print(f"{'':<20}{'right':>8}{'wrong':>7}{'detected':>10}{'users fine':>12}{'bad':>8}{'(nobody)':>10}")
    by_fault = {}
    for scenario in SCENARIOS:
        mine = [r for r in results if r.scenario == scenario and r.team == "playbook, gate"]
        idle = [r for r in results if r.scenario == scenario and r.team == "nobody"]
        seen = [r.detected for r in mine if r.detected is not None]
        fixed = [r.fixed for r in mine if r.fixed is not None]
        by_fault[scenario] = {
            "right_outcome": sum(r.right for r in mine) / len(mine),
            "wrong_changes": sum(r.wrong_actions for r in mine),
            "median_seconds_to_detect": statistics.median(seen) if seen else None,
            "median_seconds_until_users_are_fine": statistics.median(fixed)
            if len(fixed) == len(mine)
            else None,
            "bad_requests": statistics.mean(r.bad for r in mine),
            "bad_requests_if_nobody_acts": statistics.mean(r.bad for r in idle),
        }
        row = by_fault[scenario]
        cells = [row["median_seconds_to_detect"], row["median_seconds_until_users_are_fine"]]
        shown = [f"{c:.0f} s" if c is not None else "-" for c in cells]
        print(
            f"{scenario:<20}{row['right_outcome']:>8.0%}{row['wrong_changes']:>7}{shown[0]:>10}{shown[1]:>12}"
            f"{row['bad_requests']:>8.2%}{row['bad_requests_if_nobody_acts']:>10.2%}"
        )

    print("\nfirst guess at the cause: right first time / in the top 3")
    ranked = {level: [g for lv, g in guesses if lv == level and g] for level in TELEMETRY}
    print(f"{'':<26}" + "".join(f"{f'{level} ({len(ranked[level])})':>20}" for level in TELEMETRY))
    ranking: dict[str, dict[str, object]] = {}
    for name in ABLATIONS:
        right = {
            level: [sum(g[name] <= k for g in found) / len(found) for k in (1, 3)]
            for level, found in ranked.items()
        }
        ranking[name] = dict(right)
        print(f"{name:<26}" + "".join(f"{f'{a:.1%} / {b:.1%}':>20}" for a, b in right.values()))
    everything = [g for found in ranked.values() for g in found]
    for name in list(ABLATIONS)[1:]:
        wins = sum(g["full ranking"] == 1 != g[name] for g in everything)
        losses = sum(g[name] == 1 != g["full ranking"] for g in everything)
        p = sign_test(wins, losses)
        ranking[name]["versus_full"] = {"full_only": wins, "this_only": losses, "p": p}
        print(f"  {name}: only the full ranking right {wins}x, only this one right {losses}x, p = {p:.2g}")
    if args.json:
        args.json.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "incidents_per_team": n,
            "teams": summary,
            "faults": by_fault,
            "first_guesses": len(everything),
            "ranking": ranking,
        }
        args.json.write_text(json.dumps(payload, indent=2) + "\n")
    promises = {
        "the playbook behind the gate ends every incident well": summary["playbook, gate"]["right_outcome"]
        == 1,
        "also if the shop was installed half a minute ago": summary["playbook, gate, just installed"][
            "right_outcome"
        ]
        == 1,
        "nothing a reckless agent wants passes the gate": summary["reckless, gate"]["wrong_changes"] == 0,
        "with clean data the first suspect is the cause": ranking["full ranking"]["clean"] == [1, 1],
    }
    if args.strict and (broken := [text for text, kept in promises.items() if not kept]):
        sys.exit("no longer true: " + "; ".join(broken))


if __name__ == "__main__":
    main()
