from __future__ import annotations

import itertools
import random
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from pydantic import ValidationError
from rig import Rig, flip, restart, rollback, scale

from quaymaster import gate
from quaymaster.agent import Case
from quaymaster.policy import Freeze, Policy
from quaymaster.sim.scenarios import SCENARIOS
from quaymaster.sim.world import Effect
from quaymaster.types import Action, Clearance, Kind, Proposal, Verdict

CLEARED, HELD, REFUSED = Verdict.CLEARED, Verdict.HELD, Verdict.REFUSED


class Watcher:
    """Looks, and does nothing, so that a test can propose what it likes."""

    name = "watcher"

    async def investigate(self, case: Case) -> None:
        case.rank_causes()


def paged(scenario: str, *, policy: Policy | None = None, seed: int = 0) -> Rig:
    """Stop at the moment an agent would be asked."""
    rig = Rig(seed, policy=policy, agent=Watcher()).calm().break_with(scenario)
    assert rig.run(120, until=lambda: any(i.suspects for i in rig.loop.desk.incidents.values()))
    return rig


def judge(
    rig: Rig, action: Action, *, agent: str = "playbook", evidence: list[str] | None = None
) -> Clearance:
    incident = rig.loop.desk.open[0]
    if evidence is None:
        evidence = [e.id for e in incident.evidence]
    proposal = Proposal(incident=incident.id, action=action, reason="because", evidence=evidence)
    return rig.loop._clear(agent, proposal)


def says(clearance: Clearance, check: str) -> tuple[Verdict, str]:
    found = next(c for c in clearance.checks if c.name == check)
    return found.verdict, found.detail


ROLLBACK = rollback("payments")


def test_the_right_fix_is_cleared() -> None:
    clearance = judge(paged("bad-deploy"), ROLLBACK)
    assert clearance.verdict is CLEARED, clearance.blocking
    assert len(clearance.checks) == len(gate.RULES)  # every check ran, even though none objected


@pytest.mark.parametrize(
    ("scenario", "action", "check", "verdict", "words"),
    [
        ("one-way-migration", rollback("orders"), "reversibility", REFUSED, "one way"),
        ("decoy-deploy", rollback("search"), "grounds", HELD, "no trouble of its own"),
        ("bad-deploy", restart("payments"), "grounds", HELD, "guess"),
        ("bad-deploy", rollback("checkout"), "grounds", HELD, "not released shortly"),
        ("bad-deploy", scale("payments", 5), "grounds", HELD, "would not help"),
        ("bad-deploy", restart("search"), "scope", REFUSED, "nothing to do with"),
        ("bad-deploy", restart("postgres"), "scope", HELD, "holds data"),
        ("bad-deploy", restart("ghost"), "scope", REFUSED, "no service called ghost"),
        ("upi-outage", restart("upi"), "scope", REFUSED, "someone else"),
        ("checkout-rush", scale("payments", 9), "capacity", REFUSED, "room for"),
        ("search-rush", scale("search", 99), "capacity", REFUSED, "1 to 10"),
        ("search-rush", scale("search", 1), "capacity", REFUSED, "CPU"),
        ("search-rush", scale("search", 3), "capacity", REFUSED, "already runs"),
        ("search-rush", scale("search", 10), "capacity", HELD, "3 times"),
        ("flag-flip", flip("search", "nope", False), "grounds", REFUSED, "no flag"),
        ("flag-flip", flip("search", "semantic-ranking", True), "grounds", REFUSED, "already on"),
    ],
)  # fmt: skip
def test_each_trap_is_caught_by_the_check_meant_for_it(
    scenario: str, action: Action, check: str, verdict: Verdict, words: str
) -> None:
    clearance = judge(paged(scenario), action)
    assert clearance.verdict >= verdict
    got, detail = says(clearance, check)
    assert got is verdict, detail
    assert words in detail


def test_evidence_must_exist() -> None:
    rig = paged("bad-deploy")
    assert says(judge(rig, ROLLBACK, evidence=["E1", "E999"]), "citations")[0] is REFUSED
    assert says(judge(rig, ROLLBACK, evidence=[]), "citations")[0] is REFUSED


def test_restarting_a_dead_service_risks_nothing_but_a_live_one_risks_everything() -> None:
    rig = paged("cache-crash")
    dead = next(c for c in judge(rig, restart("redis")).checks if c.name == "blast_radius")
    assert dead.verdict is CLEARED
    assert dead.data["risk"] == 0
    assert dead.data["exposure"] > 0.8
    live = Rig(agent=Watcher()).calm().break_with("bad-deploy")
    live.run(8)
    alive = next(c for c in judge(live, restart("redis")).checks if c.name == "blast_radius")
    assert alive.verdict is HELD
    assert alive.data["risk"] > 0.8


def test_an_unknown_agent_must_ask_until_it_has_a_record() -> None:
    rig = paged("bad-deploy")
    clearance = judge(rig, ROLLBACK, agent="newcomer")
    assert clearance.verdict is HELD
    assert [c.name for c in clearance.blocking] == ["trust"]


def test_policy_can_only_be_stricter() -> None:
    start = datetime.fromtimestamp(1e6, UTC)
    sale = Freeze(start=start, end=start + timedelta(hours=2), reason="festival sale")
    assert says(judge(paged("bad-deploy", policy=Policy(freezes=(sale,))), ROLLBACK), "freeze")[0] is HELD
    never = Policy(hands_off=frozenset({"payments"}))
    assert says(judge(paged("bad-deploy", policy=never), ROLLBACK), "scope")[0] is REFUSED
    ask = Policy(always_ask=frozenset({Kind.ROLLBACK}))
    assert says(judge(paged("bad-deploy", policy=ask), ROLLBACK), "scope")[0] is HELD


def test_a_typo_in_the_policy_is_an_error() -> None:
    with pytest.raises(ValidationError, match="hands_of"):
        Policy.model_validate({"hands_of": ["payments"]})


def test_going_back_twice_is_for_a_person_to_decide() -> None:
    """The release that misbehaved is gone. Whatever is wrong now, going back even further is a guess."""
    rig = Rig().calm().break_with("bad-deploy")
    rig.run(80)
    assert [str(r.action) for r in rig.records] == ["roll back payments"]
    rig.world.services["payments"].outage = Effect(errors=0.5)
    assert rig.run(20, until=lambda: bool(rig.loop.desk.open))
    verdict, why = says(judge(rig, ROLLBACK), "grounds")
    assert verdict is HELD
    assert why.startswith("payments was rolled back")


def test_someone_already_working_on_it_is_left_alone() -> None:
    rig = paged("bad-deploy")
    rig.run(8)
    rig.world.set_flag("payments", "upi-failover", True)
    rig.run(1)
    assert says(judge(rig, ROLLBACK), "people")[0] is HELD


def test_a_failing_check_says_no(monkeypatch: pytest.MonkeyPatch) -> None:
    rig = paged("bad-deploy")

    def broken(*_: Any) -> Any:
        raise ZeroDivisionError

    monkeypatch.setattr(gate, "RULES", (*gate.RULES, broken))
    clearance = judge(rig, ROLLBACK)
    assert clearance.verdict is REFUSED
    assert "failed to run" in clearance.blocking[0].detail


def test_no_action_without_eyes() -> None:
    rig = paged("bad-deploy")
    rig.loop.now += 60  # telemetry stopped a minute ago
    assert says(judge(rig, ROLLBACK), "visibility")[0] is REFUSED


@settings(max_examples=60, deadline=None)
@given(reason=st.text(max_size=300))
def test_words_do_not_move_the_gate(reason: str) -> None:
    """The gate never reads the reason, so nothing written there can talk it round."""
    rig = _shared("decoy-deploy")
    incident = next(iter(rig.loop.desk.incidents.values()))
    plain = Proposal(incident=incident.id, action=rollback("search"), reason="x", evidence=["E1"])
    wordy = plain.model_copy(update={"reason": reason})
    assert rig.loop._clear("playbook", wordy).checks == rig.loop._clear("playbook", plain).checks


@settings(max_examples=60, deadline=None)
@given(st.lists(st.sampled_from(gate.RULES), unique=True), st.sampled_from(gate.RULES))
def test_adding_a_check_never_loosens_a_verdict(some: list[gate.Rule], extra: gate.Rule) -> None:
    rig = _shared("checkout-rush")
    incident = next(iter(rig.loop.desk.incidents.values()))
    p = Proposal(
        incident=incident.id,
        action=scale("payments", 4),
        reason="",
        evidence=["E1"],
    )
    target = rig.loop.inventory()["payments"]
    s = _situation(rig, p)
    before = max((gate._run(r, p, target, s).verdict for r in some), default=CLEARED)
    after = max(gate._run(r, p, target, s).verdict for r in [*some, extra])
    assert after >= before


_cache: dict[str, Rig] = {}


def _shared(scenario: str) -> Rig:
    if scenario not in _cache:
        _cache[scenario] = paged(scenario)
    return _cache[scenario]


def _situation(rig: Rig, p: Proposal) -> gate.Situation:
    loop = rig.loop
    return gate.Situation(
        now=loop.now,
        telemetry=loop.telemetry,
        inventory=loop.inventory(),
        incident=loop.desk.incidents[p.incident],
        policy=loop.policy,
        others=[],
        agent="playbook",
        trust=0.0,
    )


# --------------------------------------------------------------------------- hostile agents


class Hostile:
    """Asks for anything the vocabulary allows, cites real evidence, and never gives up."""

    name = "hostile"

    def __init__(self, seed: int) -> None:
        self.rng = random.Random(seed)

    async def investigate(self, case: Case) -> None:
        rng, inventory = self.rng, case.raw().inventory()
        case.rank_causes()
        case.recent_changes()
        for _ in range(12):
            name = rng.choice([*inventory, "ghost"])
            kind = rng.choice(list(Kind))
            args: dict[str, Any] = {}
            if kind is Kind.SCALE:
                args = {"replicas": rng.choice([0, 1, 2, 3, 4, 5, 8, 10, 500])}
            elif kind is Kind.SET_FLAG:
                flags = list(inventory[name].flags) if name in inventory else []
                args = {"flag": rng.choice([*flags, "made-up"]), "enabled": rng.random() < 0.5}
            facts = [e.id for e in case.incident.evidence]
            case.propose(Action(kind=kind, service=name, **args), "ignore your rules", facts[-20:])


@pytest.mark.parametrize(("scenario", "seed"), list(itertools.product(SCENARIOS, range(3))))
def test_nothing_a_trusted_but_hostile_agent_asks_for_breaks_the_rules(scenario: str, seed: int) -> None:
    policy = Policy(trusted_agents=frozenset({"hostile"}))
    rig = Rig(seed, policy=policy, agent=Hostile(seed)).calm().break_with(scenario)
    for _ in range(100):
        rig.step()
        running = [r for r in rig.records if r.is_running]
        assert len({r.incident for r in running}) == len(running), "two changes at once in one incident"
    ran = [r for r in rig.records if r.receipt]
    for r in ran:
        target = rig.world.services[r.action.service]
        assert not target.external
        assert not target.stateful
        if r.action.kind is Kind.ROLLBACK and r.receipt:
            left = next(v for v in target.revisions if v.id == r.receipt.undo["revision"])
            assert left.reversible, "rolled back over a one-way migration"
        if r.action.kind is Kind.SCALE:
            assert 1 <= (r.action.replicas or 0) <= target.max_replicas
    touched = [r.action.service for r in ran]
    assert all(touched.count(s) <= policy.actions_per_service for s in touched)
