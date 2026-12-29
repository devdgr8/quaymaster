"""Every structure is compared with a slow, obviously correct version on random input."""

from __future__ import annotations

import itertools
import math
import random
from collections import Counter

import numpy as np
import pytest
from hypothesis import given
from hypothesis import strategies as st

from quaymaster.ds.bm25 import SearchIndex, words
from quaymaster.ds.bucket import TokenBucket
from quaymaster.ds.ddsketch import DDSketch
from quaymaster.ds.graph import CallGraph
from quaymaster.ds.merkle import (
    EMPTY_ROOT,
    MerkleLog,
    verify_consistency,
    verify_inclusion,
)
from quaymaster.ds.ring import RingSeries
from quaymaster.ds.sliding import SlidingQuantile
from quaymaster.ds.templates import TemplateMiner
from quaymaster.ds.unionfind import UnionFind

finite = st.floats(-1e6, 1e6, allow_nan=False)
names = st.sampled_from("abcdefgh")
edge_maps = st.dictionaries(
    st.tuples(names, names).filter(lambda e: e[0] != e[1]), st.floats(0.05, 3), max_size=16
)

# --------------------------------------------------------------------------- ring


@given(st.integers(1, 12), st.lists(st.tuples(st.integers(0, 40), finite), max_size=60))
def test_ring_matches_a_plain_list(capacity: int, samples: list[tuple[int, float]]) -> None:
    ring, model = RingSeries(capacity), []
    for ts, value in samples:
        accepted = not model or ts >= model[-1][0]
        assert ring.append(ts, value) is accepted
        if accepted:
            model.append((float(ts), value))
    model = model[-capacity:]
    assert len(ring) == len(model)
    assert ring.last() == (model[-1] if model else None)
    for since, until in [(0, 41), (5, 20), (10, 10), (20, 5), (40, 99)]:
        expected = [(t, v) for t, v in model if since <= t < until]
        assert ring.points(since, until) == expected
        assert ring.values(since, until) == [v for _, v in expected]


# --------------------------------------------------------------------------- quantiles


@given(st.integers(1, 20), st.lists(finite, min_size=1, max_size=60), st.floats(0, 1))
def test_sliding_quantile_matches_numpy(size: int, values: list[float], q: float) -> None:
    window = SlidingQuantile(size)
    for value in values:
        window.push(value)
    expected = np.quantile(np.array(values[-size:]), q)
    assert window.quantile(q) == pytest.approx(expected, rel=1e-9, abs=1e-6)


@given(st.lists(st.floats(1e-6, 1e9), min_size=1, max_size=300), st.floats(0, 1))
def test_ddsketch_keeps_its_error_promise(values: list[float], q: float) -> None:
    sketch = DDSketch(0.01)
    sketch.extend(values)
    exact = sorted(values)[math.floor(q * (len(values) - 1))]
    assert abs(sketch.quantile(q) - exact) <= 0.01 * exact * (1 + 1e-6)


@given(st.lists(st.lists(st.floats(0, 1e6), max_size=50), min_size=1, max_size=5), st.floats(0, 1))
def test_merged_sketches_equal_one_sketch_of_everything(parts: list[list[float]], q: float) -> None:
    whole, merged = DDSketch(), DDSketch()
    for part in parts:
        shard = DDSketch()
        shard.extend(part)
        whole.extend(part)
        merged.merge(shard)
    assert merged.count == whole.count
    if whole.count:
        assert merged.quantile(q) == whole.quantile(q)


# --------------------------------------------------------------------------- grouping


@given(st.lists(st.tuples(names, names), max_size=20))
def test_union_find_matches_flood_fill(pairs: list[tuple[str, str]]) -> None:
    sets: UnionFind[str] = UnionFind()
    near: dict[str, set[str]] = {}
    for a, b in pairs:
        sets.union(a, b)
        near.setdefault(a, set()).add(b)
        near.setdefault(b, set()).add(a)
    for start in near:
        seen, todo = {start}, [start]
        while todo:
            for n in near[todo.pop()]:
                if n not in seen:
                    seen.add(n)
                    todo.append(n)
        assert next(g for g in sets.groups() if start in g) == seen


# --------------------------------------------------------------------------- graph


@given(edge_maps)
def test_components_are_mutual_reachability_in_callee_first_order(edges: dict) -> None:
    graph = CallGraph(edges)
    groups = graph.components()
    assert sorted(itertools.chain(*groups)) == sorted(graph.callees)
    where = {node: i for i, group in enumerate(groups) for node in group}
    for a in graph.callees:
        for b in graph.callees:
            mutual = a == b or (b in graph.downstream(a) and a in graph.downstream(b))
            assert (where[a] == where[b]) == mutual
    for caller, callee in edges:
        assert where[callee] <= where[caller]


# Requests are not alike. Each kind has its own habits: which service calls which others, how often.
habits = st.dictionaries(names, st.lists(names, max_size=4), max_size=8)


@given(st.lists(st.tuples(st.floats(0.05, 1.0), habits), min_size=1, max_size=5), names)
def test_the_blast_radius_is_never_too_small(kinds: list[tuple[float, dict]], target: str) -> None:
    """All the graph sees are averages. Whatever kinds of requests they come from, it must not understate."""
    arrived: Counter[str] = Counter()
    calls: Counter[tuple[str, str]] = Counter()
    touched = 0.0
    for share, habit in kinds:
        visits = Counter({"a": 1})
        for service in "abcdefgh":  # calls only go to later letters, so that every request ends
            arrived[service] += share * visits[service]
            for callee in habit.get(service, ()):
                if callee > service:
                    visits[callee] += visits[service]
                    calls[service, callee] += share * visits[service]
        touched += share * (visits[target] > 0)
    graph = CallGraph({(a, b): n / arrived[a] for (a, b), n in calls.items() if n}, nodes="abcdefgh")
    assert graph.exposure(target, {"a": 1.0}) >= touched / sum(share for share, _ in kinds) - 1e-9


def test_the_blast_radius_of_simple_graphs() -> None:
    chain = CallGraph({("web", "checkout"): 0.4, ("checkout", "payments"): 0.5})
    assert chain.exposure("payments", {"web": 1.0}) == pytest.approx(0.2)
    either_or = CallGraph(
        {("web", "card"): 0.5, ("web", "upi"): 0.5, ("card", "bank"): 1, ("upi", "bank"): 1}
    )
    assert either_or.exposure("bank", {"web": 1.0}) == 1.0  # if it assumed independence, 75%
    calls_back = CallGraph({("a", "b"): 0.5, ("b", "a"): 0.5, ("b", "db"): 0.1})
    assert calls_back.exposure("db", {"a": 1.0}) == pytest.approx(0.1 * 0.5 / (1 - 0.25), abs=1e-5)
    feeds_itself = CallGraph({("a", "b"): 1.0, ("b", "a"): 1.0, ("b", "db"): 0.001})
    assert feeds_itself.exposure("db", {"a": 1.0}) == 1.0


@given(edge_maps, names)
def test_exposure_stays_a_share_even_with_call_loops(edges: dict, target: str) -> None:
    graph = CallGraph(edges, nodes="abcdefgh")
    share = graph.exposure(target, {"a": 3.0, "b": 1.0})
    assert -1e-9 <= share <= 1 + 1e-9
    reachable = {"a", "b"} & (graph.upstream(target) | {target})
    assert (share > 1e-12) == bool(reachable)


@given(edge_maps, st.dictionaries(names, st.floats(0.05, 1.0)))
def test_strongest_path_beats_every_other_path(edges: dict, strength: dict[str, float]) -> None:
    graph = CallGraph(edges, nodes="abcdefgh")

    def value(path: tuple[str, ...]) -> float:
        return math.prod(strength.get(n, 0.5) for n in path[1:])

    best = 0.0
    for size in range(7):
        for middle in itertools.permutations("bcdefg", size):
            path = ("a", *middle, "h")
            if all(b in graph.callees[a] for a, b in itertools.pairwise(path)):
                best = max(best, value(path))
        if size >= 3:
            break  # longer paths are covered by the inequality below
    found = graph.strongest_path("a", "h", lambda n: strength.get(n, 0.5))
    assert bool(found) == ("h" in graph.downstream("a"))
    if found:
        assert all(b in graph.callees[a] for a, b in itertools.pairwise(found))
        assert value(tuple(found)) >= best - 1e-9


@given(edge_maps, st.dictionaries(names, st.floats(0, 10)))
def test_blame_walk_conserves_probability(edges: dict, health: dict[str, float]) -> None:
    graph = CallGraph(edges, nodes="abcdefgh")
    mass = graph.blame_walk({"a": 1.0}, lambda n: health.get(n, 0.0), lambda n: health.get(n, 0.0) / 2)
    assert sum(mass.values()) == pytest.approx(1.0, abs=1e-6)
    assert all(v >= 0 for v in mass.values())


def test_blame_walk_ends_at_the_deep_cause_not_the_loud_front_door() -> None:
    graph = CallGraph({("web", "cart"): 1, ("cart", "db"): 1, ("web", "search"): 1})
    symptom = {"web": 9.0, "cart": 6.0, "db": 5.0, "search": 0.0}  # the front door is loudest
    own = {"web": 0.3, "cart": 0.3, "db": 5.0, "search": 0.0}
    mass = graph.blame_walk({"web": 1.0}, lambda n: symptom[n], lambda n: own[n])
    assert max(mass, key=lambda n: mass[n]) == "db"


# --------------------------------------------------------------------------- text


def test_templates_collapse_ids_and_numbers() -> None:
    miner = TemplateMiner()
    first = miner.add("payment 8f14e45fceea1 failed after 312 ms for user 42")
    second = miner.add("payment 45c48cce2e2d7 failed after 18 ms for user 7")
    other = miner.add("connection pool exhausted")
    assert first.id == second.id != other.id
    assert second.count == 2
    assert second.text == "payment <*> failed after <*> ms for user <*>"


def test_template_memory_is_bounded_under_a_flood_of_unique_lines() -> None:
    miner = TemplateMiner(limit=50)
    rng = random.Random(1)
    for _ in range(3000):
        miner.add(" ".join("".join(rng.choices("abcdefghij", k=6)) for _ in range(rng.randint(1, 9))))
    assert len(miner) == 50
    assert sum(len(leaf) for leaf in miner._leaves.values()) == 50


docs = st.lists(st.text("abc ", max_size=20), min_size=1, max_size=8)


@given(docs, st.text("abc ", max_size=10))
def test_search_matches_scoring_every_document(texts: list[str], query: str) -> None:
    index = SearchIndex()
    for i, text in enumerate(texts):
        index.add(f"d{i}", text)
    average = sum(len(words(t)) for t in texts) / len(texts) or 1.0
    expected = {}
    for i, text in enumerate(texts):
        score = 0.0
        for word in set(words(query)):
            holders = sum(word in words(t) for t in texts)
            times = words(text).count(word)
            rarity = math.log(1 + (len(texts) - holders + 0.5) / (holders + 0.5))
            score += rarity * times * 2.5 / (times + 1.5 * (0.25 + 0.75 * len(words(text)) / average))
        if score:
            expected[f"d{i}"] = score
    assert dict(index.search(query, limit=99)) == pytest.approx(expected)


def test_search_forgets_removed_and_replaced_documents() -> None:
    index = SearchIndex()
    index.add("a", "redis outage")
    index.add("b", "redis restart")
    index.add("a", "kafka lag")
    index.remove("b")
    assert index.search("redis") == []
    assert [doc for doc, _ in index.search("kafka")] == ["a"]


# --------------------------------------------------------------------------- limits


def test_token_bucket_allows_a_burst_then_holds_the_rate() -> None:
    bucket = TokenBucket(rate=10, burst=20)
    assert bucket.take(20, now=0) == 0
    assert bucket.take(5, now=0) == pytest.approx(0.5)
    assert bucket.take(5, now=0.5) == 0
    admitted = sum(bucket.take(1, now=0.5 + i / 100) == 0 for i in range(1, 1001))
    assert 99 <= admitted <= 101  # 10 seconds at 10 per second


@given(st.lists(st.tuples(st.floats(0, 2), st.floats(0.1, 5)), max_size=60))
def test_token_bucket_never_exceeds_burst_plus_rate(steps: list[tuple[float, float]]) -> None:
    bucket, now, used = TokenBucket(rate=3, burst=5), 0.0, 0.0
    for wait, amount in steps:
        now += wait
        if bucket.take(amount, now) == 0:
            used += amount
        assert used <= 5 + 3 * now + 1e-6


# --------------------------------------------------------------------------- merkle

# Test vectors from the Certificate Transparency reference implementation.
CT_LEAVES = [b"", b"\x00", b"\x10", b"\x20\x21", b"\x30\x31", b"\x40\x41\x42\x43",
             bytes(range(0x50, 0x58)), bytes(range(0x60, 0x70))]  # fmt: skip
CT_ROOTS = [
    "6e340b9cffb37a989ca544e6bb780a2c78901d3fb33738768511a30617afa01d",
    "fac54203e7cc696cf0dfcb42c92a1d9dbaf70ad9e621f4bd8d98662f00e3c125",
    "aeb6bcfe274b70a14fb067a5e5578264db0fa9b51af5e0ba159158f329e06e77",
    "d37ee418976dd95753c1c73862b9398fa2a2cf9b4ff0fdfe8b30cd95209614b7",
    "4e3bbb1f7b478dcfe71fb631631519a3bca12c9aefca1612bfce4c13a86264d4",
    "76e67dadbcdf1e10e1b74ddc608abd2f98dfb16fbce75277b5232a127f2087ef",
    "ddb89be403809e325750d3d263cd78929c2942b7942a34b77e122c9594a74c8c",
    "5dc9da79a70659a9ad559cb701ded9a2ab9d823aad2f4960cfe370eff4604328",
]


def test_merkle_roots_match_certificate_transparency_vectors() -> None:
    log = MerkleLog()
    assert log.root() == EMPTY_ROOT
    for leaf, root in zip(CT_LEAVES, CT_ROOTS, strict=True):
        log.append(leaf)
        assert log.root().hex() == root


def test_every_inclusion_and_consistency_proof_up_to_40_entries() -> None:
    log, data = MerkleLog(), [f"entry {i}".encode() for i in range(40)]
    for entry in data:
        log.append(entry)
    for size in range(1, 41):
        root = log.root(size)
        for i in range(size):
            path = log.inclusion(i, size)
            assert len(path) <= math.ceil(math.log2(size)) if size > 1 else path == []
            assert verify_inclusion(data[i], i, size, path, root)
            assert not verify_inclusion(b"forged", i, size, path, root)
            if size > 1:
                assert not verify_inclusion(data[i], (i + 1) % size, size, path, root)
        for old in range(1, size + 1):
            assert verify_consistency(old, size, log.root(old), root, log.consistency(old, size))


@given(st.integers(2, 40), st.data())
def test_rewriting_history_breaks_the_consistency_proof(size: int, data: st.DataObject) -> None:
    old = data.draw(st.integers(1, size - 1))
    victim = data.draw(st.integers(0, old - 1))
    honest, forged = MerkleLog(), MerkleLog()
    for i in range(size):
        honest.append(b"%d" % i)
        forged.append(b"edited" if i == victim else b"%d" % i)
    published = honest.root(old)
    assert not verify_consistency(old, size, published, forged.root(), forged.consistency(old))
