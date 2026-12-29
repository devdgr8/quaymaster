"""Score root-cause ranking on RCAEval RE1, a public benchmark: 375 faults injected into running systems.

Data   : https://zenodo.org/records/14590730 (Pham et al., WWW'25)
Method : same windowing, column handling and AC@k / Avg@k definitions as the authors' main.py.

Controls are always reported next to our score, because a bare number misleads here:

* chance  - a uniformly random ranking over the same candidates.
* prior   - never reads telemetry. It only knows WHICH services the benchmark ever injects into (5 per
            system, equally often) and orders those five at random. It scores Avg@5 = 0.600, so that,
            not chance, is the floor a real method has to clear. See arXiv:2609.27069.
* maxdev  - mean shift in pre-fault standard deviations, the obvious first attempt.
* baro    - the scoring stage of BARO (Pham et al., FSE'24), reimplemented from its definition.

Protocol, fixed before any score was looked at: the ranker is tuned on Online Boutique (OB) only.
Sock Shop (SS) and Train Ticket (TT) are held-out systems.
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import sys
import time
from collections import defaultdict
from collections.abc import Callable
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import numpy as np

Row = dict[str, Any]
SYSTEMS = {"OB": "RE1-OB", "SS": "RE1-SS", "TT": "RE1-TT"}
HALF_WINDOW = 600  # rows on each side of the injection, as in the authors' harness (length=20)
KS = (1, 2, 3, 4, 5)


@dataclass(slots=True)
class Case:
    system: str
    culprit: str
    fault: str
    repeat: str
    columns: list[str]
    before: np.ndarray  # rows x columns
    after: np.ndarray


def service_of(column: str) -> str:
    """Column -> service, exactly as the authors map it (a database counts as its owner)."""
    return column.split("_", maxsplit=1)[0].replace("-db", "")


def load_case(case_dir: Path) -> Case:
    simple = case_dir / "simple_data.csv"
    path = simple if simple.exists() else case_dir / "data.csv"
    with path.open(newline="") as handle:
        reader = csv.reader(handle)
        header = next(reader)
        rows = [[float(cell) if cell else math.nan for cell in row] for row in reader]
    table = np.asarray(rows, dtype=np.float64)

    # Some OB files repeat the "time" header; it is a timestamp, not a metric.
    time_index = header.index("time")
    keep = [
        i
        for i, name in enumerate(header)
        if name != "time" and not name.startswith("time.") and not name.endswith("_latency-50")
    ]
    stamps = table[:, time_index]
    values = table[:, keep]
    values[~np.isfinite(values)] = np.nan
    # Forward-fill gaps, then zero, as in the reference harness.
    for col in range(values.shape[1]):
        column = values[:, col]
        missing = np.isnan(column)
        if missing.any():
            last = np.where(~missing, np.arange(len(column)), 0)
            np.maximum.accumulate(last, out=last)
            values[:, col] = np.nan_to_num(column[last])
    # The harness reports memory in MB. This matters: a metric whose spread is 0 is scaled by 1, so
    # raw bytes would turn a one-megabyte wobble into a score of a million.
    for col, index in enumerate(keep):
        if header[index].endswith("_mem"):
            values[:, col] /= 1e6

    injected = int((case_dir / "inject_time.txt").read_text().split()[0])
    before = values[stamps < injected][-HALF_WINDOW:]
    after = values[stamps >= injected][:HALF_WINDOW]
    culprit, fault = case_dir.parent.name.rsplit("_", 1)
    names = [header[i].replace("_latency-90", "_latency") for i in keep]
    system = {v: k for k, v in SYSTEMS.items()}[case_dir.parent.parent.name]
    return Case(system, culprit, fault, case_dir.name, names, before, after)


def varying(case: Case) -> np.ndarray:
    """Columns that are not constant on either side; the reference harness drops the others."""
    return np.asarray((np.ptp(case.before, axis=0) > 0) & (np.ptp(case.after, axis=0) > 0))


def candidates(case: Case) -> list[str]:
    return sorted({service_of(c) for c, ok in zip(case.columns, varying(case), strict=True) if ok})


# --------------------------------------------------------------------------- rankers


def by_column_score(case: Case, score: np.ndarray) -> list[str]:
    keep = varying(case)
    order = sorted((i for i in range(len(case.columns)) if keep[i]), key=lambda i: -score[i])
    return list(dict.fromkeys(service_of(case.columns[i]) for i in order))


def rank_baro(case: Case) -> list[str]:
    """Largest robust z-score of any single post-fault sample, per column (BARO's scoring stage)."""
    median = np.median(case.before, axis=0)
    q1, q3 = np.percentile(case.before, [25, 75], axis=0)
    iqr = q3 - q1
    iqr[iqr == 0] = 1.0  # what scikit-learn's RobustScaler does
    return by_column_score(case, ((case.after - median) / iqr).max(axis=0))


def rank_maxdev(case: Case) -> list[str]:
    std = case.before.std(axis=0)
    std[std == 0] = 1.0
    return by_column_score(case, np.abs(case.after.mean(axis=0) - case.before.mean(axis=0)) / std)


def rankers() -> dict[str, Callable[[Case], list[str]]]:
    found: dict[str, Callable[[Case], list[str]]] = {"maxdev": rank_maxdev, "baro": rank_baro}
    try:
        from quaymaster.rca.offline import rank_case
    except ImportError:
        return found
    found["quaymaster"] = lambda c: rank_case(c.columns, c.before, c.after)
    return found


# --------------------------------------------------------------------------- scoring


def accuracy(ranks: list[str], culprit: str) -> list[int]:
    return [int(culprit in ranks[:k]) for k in KS]


def summarise(hits: list[list[float]]) -> dict[str, float]:
    at_k = np.mean(np.asarray(hits, dtype=float), axis=0)
    values = {"ac1": at_k[0], "ac3": at_k[2], "ac5": at_k[4], "avg5": at_k.mean()}
    return {k: round(float(v), 4) for k, v in values.items()}


def score_case(path: str) -> Row:
    case = load_case(Path(path))
    return {
        "system": case.system,
        "culprit": case.culprit,
        "fault": case.fault,
        "repeat": case.repeat,
        "n": len(candidates(case)),
        "hits": {name: accuracy(rank(case), case.culprit) for name, rank in rankers().items()},
    }


def evaluate(data: Path, systems: list[str], workers: int) -> Row:
    paths = [
        str(p)
        for s in systems
        for p in sorted((data / SYSTEMS[s]).glob("*/*"))
        if (p / "inject_time.txt").exists()
    ]
    if not paths:
        raise SystemExit(f"no cases under {data}; download RE1-*.zip from Zenodo record 14590730")
    with ProcessPoolExecutor(workers) as pool:
        cases = list(pool.map(score_case, paths, chunksize=4))

    # Controls that read no telemetry at all.
    injected = {s: len({c["culprit"] for c in cases if c["system"] == s}) for s in systems}
    for c in cases:
        c["hits"]["chance"] = [min(k, c["n"]) / c["n"] for k in KS]
        c["hits"]["prior"] = [min(k, injected[c["system"]]) / injected[c["system"]] for k in KS]

    methods = [m for m in ("chance", "prior", "maxdev", "baro", "quaymaster") if m in cases[0]["hits"]]
    report: Row = {"cases": len(cases), "systems": {}}
    faults: dict[str, Row] = defaultdict(dict)
    for s in systems:
        mine = [c for c in cases if c["system"] == s]
        report["systems"][s] = {
            "cases": len(mine),
            "candidates": round(float(np.mean([c["n"] for c in mine])), 1),
            **{m: summarise([c["hits"][m] for c in mine]) for m in methods},
        }
        for fault in sorted({c["fault"] for c in mine}):
            part = [c for c in mine if c["fault"] == fault]
            faults[s][fault] = {m: summarise([c["hits"][m] for c in part])["avg5"] for m in methods}
    report["by_fault"] = dict(faults)
    held_out = [c for c in cases if c["system"] != "OB"]
    if held_out:
        report["held_out"] = lead([c["hits"] for c in held_out])
    return report


def lead(hits: list[Row], rounds: int = 10_000) -> Row:
    """How far ahead of BARO on cases nobody tuned on, with a paired bootstrap interval.

    Both methods see the same cases, so cases are resampled, not scores: a hard case is hard for both.
    """
    rng = np.random.default_rng(0)
    out: Row = {"cases": len(hits)}
    for name, pick in (("ac1", lambda h: h[0]), ("avg5", lambda h: float(np.mean(h)))):
        gap = np.array([pick(h["quaymaster"]) - pick(h["baro"]) for h in hits], dtype=float)
        means = gap[rng.integers(0, len(gap), (rounds, len(gap)))].mean(axis=1)
        low, high = np.percentile(means, [2.5, 97.5])
        out[name] = {
            "lead": round(float(gap.mean()), 4),
            "ci95": [round(float(low), 4), round(float(high), 4)],
        }
    return out


def show(report: Row) -> None:
    for s, row in report["systems"].items():
        print(f"\n{s}: {row['cases']} cases, {row['candidates']} candidate services on average")
        print(f"  {'method':<12}{'AC@1':>7}{'AC@3':>7}{'AC@5':>7}{'Avg@5':>8}   Avg@5 by fault")
        for m, v in row.items():
            if isinstance(v, dict):
                per = "  ".join(f"{f}={x[m]:.2f}" for f, x in report["by_fault"][s].items())
                print(f"  {m:<12}{v['ac1']:>7.3f}{v['ac3']:>7.3f}{v['ac5']:>7.3f}{v['avg5']:>8.3f}   {per}")
    if "held_out" in report:
        h = report["held_out"]
        print(f"\nlead over BARO on the {h['cases']} held-out cases (95% paired bootstrap)")
        for name, label in (("ac1", "AC@1"), ("avg5", "Avg@5")):
            print(
                f"  {label}: {h[name]['lead']:+.3f}  [{h[name]['ci95'][0]:+.3f}, {h[name]['ci95'][1]:+.3f}]"
            )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--data", type=Path, required=True, help="folder holding RE1-OB, RE1-SS, RE1-TT")
    parser.add_argument("--systems", default="OB,SS,TT")
    parser.add_argument("--workers", type=int, default=4)
    parser.add_argument("--json", type=Path, help="write the report here")
    args = parser.parse_args()
    started = time.perf_counter()
    report = evaluate(args.data, args.systems.split(","), args.workers)
    show(report)
    print(f"\n{report['cases']} cases in {time.perf_counter() - started:.1f}s")
    if args.json:
        args.json.write_text(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
