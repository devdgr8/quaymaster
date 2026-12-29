"""Whole incidents, from the first bad request to the last entry in the audit log."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from rig import Rig, rollback

from quaymaster.agent import AgentFailed, Case
from quaymaster.control import NotAllowed
from quaymaster.ds.merkle import MerkleLog
from quaymaster.incidents import Phase
from quaymaster.policy import Policy
from quaymaster.sim.scenarios import SCENARIOS
from quaymaster.store import NEXT, State
from quaymaster.types import Batch, Kind, Metric, Proposal

ASK_ME = Policy(always_ask=frozenset(Kind), trusted_agents=frozenset({"playbook"}))


@pytest.mark.parametrize("window", [0, 30, 60])
@pytest.mark.parametrize("name", SCENARIOS)
def test_every_fault_ends_the_way_a_good_engineer_would_want(name: str, window: int) -> None:
    """Also when every number is an average over the last half or whole minute. Before that was taken
    into account, a crashed cache was given up on and a rush was not recognised."""
    rig = Rig(seed=7, window=window).calm().break_with(name)
    rig.run(150)
    assert_ended_well(rig, name)


@pytest.mark.parametrize("seed", [7, 8, 9])
@pytest.mark.parametrize("name", SCENARIOS)
def test_also_half_a_minute_after_the_installation(name: str, seed: int) -> None:
    """Nobody knows yet what is normal, and there is no earlier release to go back to. All benchmarks
    began with some calm minutes. The first run on GitHub did not, and there Quaymaster gave up on a
    service that failed every second request: "No service shows trouble of its own"."""
    rig = Rig(seed=seed, window=30).newborn().break_with(name)
    rig.run(150)
    assert_ended_well(rig, name)


def test_when_the_release_turns_out_to_be_innocent_the_search_goes_on() -> None:
    """It went out shortly before a rush, so it is rolled back first. That does not help."""
    rig = Rig(seed=7, window=30).calm()
    rig.world.deploy("search")
    rig.run(6)
    rig.break_with("search-rush")
    rig.run(150)
    assert_ended_well(rig, "search-rush")
    first = rig.records[0]
    assert (str(first.action), first.state) == ("roll back search", State.UNDONE)


def test_a_release_that_was_taken_back_is_not_blamed_again() -> None:
    rig = Rig(seed=3, window=30).calm().break_with("bad-deploy")
    rig.run(120)
    rig.break_with("checkout-rush")
    rig.run(120)
    ran = [(str(r.action), r.state) for r in rig.records if r.receipt]
    assert ran == [("roll back payments", State.KEPT), ("scale payments to 4", State.KEPT)]


def test_an_agent_says_so_when_it_has_seen_too_little() -> None:
    def handover(rig: Rig) -> str:
        assert rig.run(40, until=lambda: any(i.summary for i in rig.loop.desk.open))
        return next(i.summary for i in rig.loop.desk.open if i.summary)

    doubt = "I have hardly seen web in calm times, so I may be wrong about what is normal there."
    assert handover(Rig(window=30).break_with("slow-query")).endswith(doubt)  # in the very first second
    assert "hardly seen" not in handover(Rig(window=30).calm().break_with("network-delay"))


def assert_ended_well(rig: Rig, name: str) -> None:
    sc = SCENARIOS[name]
    ran = [r for r in rig.records if r.receipt]
    incidents = list(rig.loop.desk.incidents.values())
    # A guess may be wrong. A wrong change that stays in place may not.
    assert all(sc.is_right(r.action) or r.state is State.UNDONE for r in ran), [str(r.action) for r in ran]
    if sc.quiet:
        assert not incidents
    elif sc.needs_human:
        assert [i.phase for i in incidents] == [Phase.ESCALATED]
        assert incidents[0].summary
        assert all(r.state is State.UNDONE for r in ran)
    else:
        assert ran
        assert incidents[0].phase is Phase.RESOLVED
        assert incidents[0].suspects[0] in sc.causes


def test_two_unrelated_faults_are_two_incidents_worked_on_at_once() -> None:
    rig = Rig(seed=3).calm().break_with("double-trouble")
    rig.run(8)
    assert len(rig.loop.desk.incidents) == 2
    overlap = rig.run(30, until=lambda: sum(r.is_running for r in rig.records) == 2)
    assert overlap


def test_an_early_warning_is_acted_on_before_users_notice() -> None:
    rig = Rig().calm().break_with("leaky-release")
    rig.run(120)
    assert [i.origin for i in rig.loop.desk.incidents.values()] == ["forecast"]
    assert rig.world.bad_requests / rig.world.total_requests < 0.001


class TestPeople:
    def held(self) -> tuple[Rig, str]:
        rig = Rig(policy=ASK_ME).calm().break_with("bad-deploy")
        assert rig.run(30, until=lambda: any(r.state is State.HELD for r in rig.records))
        assert not rig.provider.writes
        return rig, next(r.id for r in rig.records if r.state is State.HELD)

    def test_yes(self) -> None:
        rig, action = self.held()
        record = rig.loop.decide(action, "asha", approve=True)
        assert record.decided_by == "asha"
        rig.run(60)
        assert record.state is State.KEPT
        assert len(rig.provider.writes) == 1

    def test_no(self) -> None:
        rig, action = self.held()
        assert rig.loop.decide(action, "asha", approve=False).state is State.DENIED
        rig.run(30)
        assert not rig.provider.writes
        assert next(iter(rig.loop.desk.incidents.values())).phase is Phase.ESCALATED

    def test_nobody_answers(self) -> None:
        rig, action = self.held()
        rig.run(200)
        assert rig.loop.records[action].state is State.EXPIRED
        assert not rig.provider.writes

    def test_the_question_goes_away_with_the_trouble(self) -> None:
        """Or somebody would come back from lunch and approve a cure for a healthy system."""
        rig, action = self.held()
        rig.world.rollback("payments", rig.world.services["payments"].revisions[1].id)  # by hand
        rig.run(60)
        record = rig.loop.records[action]
        assert (record.state, record.note) == (State.EXPIRED, "the trouble ended before anyone decided")
        assert next(iter(rig.loop.desk.incidents.values())).phase is Phase.RESOLVED
        with pytest.raises(NotAllowed, match="not waiting"):
            rig.loop.decide(action, "asha", approve=True)
        assert not rig.provider.writes

    def test_a_yes_covers_only_the_reasons_that_were_shown(self) -> None:
        """Between the question and the answer, a colleague began to work on the same service."""
        rig, action = self.held()
        rig.run(6)
        rig.world.scale("payments", rig.world.services["payments"].replicas + 1)
        rig.run(1)
        with pytest.raises(NotAllowed, match="someone changed payments"):
            rig.loop.decide(action, "asha", approve=True)
        record = rig.loop.records[action]
        assert (record.state, record.decided_by) == (State.HELD, "")
        assert rig.loop.store.actions()[-1].clearance == record.clearance  # what the page shows is on disk
        assert rig.loop.store.audit_entries(0, 1000)[-1][1]["kind"] == "action.asked_again"
        assert rig.loop.decide(action, "asha", approve=True).state is State.CLEARED  # now they know

    def test_a_yes_cannot_overrule_a_refusal(self) -> None:
        """Between the question and the answer, the release turned out to be a one-way migration."""
        rig, action = self.held()
        payments = rig.world.services["payments"]
        payments.revisions[0] = type(payments.revisions[0])(payments.revisions[0].id, rig.world.now, False)
        record = rig.loop.decide(action, "asha", approve=True)
        assert record.state is State.REFUSED
        assert "one way" in record.note
        assert not rig.provider.writes

    def test_nobody_approves_their_own_request(self) -> None:
        rig, action = self.held()
        with pytest.raises(NotAllowed, match="own"):
            rig.loop.decide(action, "playbook", approve=True)

    def test_only_once(self) -> None:
        rig, action = self.held()
        rig.loop.decide(action, "asha", approve=True)
        with pytest.raises(NotAllowed):
            rig.loop.decide(action, "asha", approve=False)


def test_when_someone_steps_in_the_outcome_is_no_longer_ours_to_judge() -> None:
    """On a real cluster a GitOps controller put the bad release back seconds after the rollback. It took two
    minutes of "did not help" until a person heard about it."""
    rig = Rig().calm().break_with("bad-deploy")
    assert rig.run(30, until=lambda: any(r.state is State.VERIFYING for r in rig.records))
    (record,) = rig.records
    rig.world.scale("payments", 5)
    rig.run(1)
    assert record.state is State.FAILED
    assert record.note == "payments was changed by someone else while this was being checked"
    assert [i.phase for i in rig.loop.desk.incidents.values()] == [Phase.ESCALATED]
    assert rig.world.services["payments"].replicas == 5  # and their change stays


def test_if_someone_else_gets_there_first_nothing_is_done() -> None:
    rig = Rig().calm().break_with("bad-deploy")
    assert rig.run(30, until=lambda: any(r.state is State.CLEARED for r in rig.records))
    rig.world.deploy("payments")  # a person ships a fix in the same second
    rig.run(3)
    assert [r.state for r in rig.records] == [State.STALE]
    assert not rig.provider.writes


def test_when_an_agent_fails_the_playbook_takes_over() -> None:
    class Fails:
        name = "claude"

        async def investigate(self, case: Case) -> None:
            raise AgentFailed("overloaded")

    rig = Rig(agent=Fails()).calm().break_with("bad-deploy")
    rig.run(60)
    assert [(r.agent, r.state) for r in rig.records] == [("playbook", State.KEPT)]


def test_a_policy_that_does_not_mention_trust_trusts_nobody() -> None:
    """A setting that somebody forgot must never turn out to be the permissive one."""
    rig = Rig(policy=Policy()).calm().break_with("bad-deploy")
    rig.run(20)
    assert [(r.agent, r.state) for r in rig.records] == [("playbook", State.HELD)]


def test_an_agent_earns_the_right_to_act_alone() -> None:
    """The same agent, incident after incident. A person approves until the record speaks for itself."""

    class Careful:
        name = "newcomer"

        async def investigate(self, case: Case) -> None:
            top = case.rank_causes()[0]
            case.propose(rollback("payments"), "it broke right after the release", [top["evidence_id"]])

    policy = Policy(actions_per_service=99, actions_per_window=99)
    rig = Rig(agent=Careful(), policy=policy).calm()
    asked = []
    for _ in range(7):
        rig.break_with("bad-deploy")
        assert rig.run(30, until=lambda: any(not r.is_final for r in rig.records))
        record = rig.records[-1]
        asked.append(record.state is State.HELD)
        if record.state is State.HELD:
            rig.loop.decide(record.id, "asha", approve=True)
        rig.run(70)
        assert record.state is State.KEPT
    assert asked == [True] * 5 + [False] * 2


def test_nobody_gives_up_before_the_numbers_have_caught_up() -> None:
    """A cache dies. For half a minute its last good numbers are still in every average."""
    rig = Rig(window=30).calm().break_with("cache-crash")
    assert rig.run(20, until=lambda: any(i.ranking for i in rig.loop.desk.incidents.values()))
    (incident,) = rig.loop.desk.incidents.values()
    assert incident.suspects[0] == "redis"  # its callers know already
    assert "cannot be reached" in incident.ranking[0]["reasons"][0]
    assert incident.phase is Phase.INVESTIGATING
    assert [e.kind for e in incident.events][-1] == "agent.unsure"
    rig.run(60)
    assert [(str(r.action), r.state) for r in rig.records] == [("restart redis", State.KEPT)]


def test_monitoring_going_dark_is_not_an_outage() -> None:
    rig = Rig().calm()
    for _ in range(20):
        rig.world.step()
        rig.loop.tick(Batch(ts=rig.world.now))
    assert rig.loop.telemetry.blind
    assert not rig.loop.desk.incidents


def test_a_dead_front_door_is_noticed() -> None:
    rig = Rig().calm()
    rig.world.services["search"].down = True
    rig.run(12)
    assert "search" in next(iter(rig.loop.desk.incidents.values())).journeys


def test_a_restart_remembers_everything() -> None:
    rig = Rig().calm().break_with("bad-deploy")
    rig.run(10)
    before = rig.loop
    after = rig.start(before.store)
    assert {r.id: r.as_dict() for r in after.records.values()} == {
        r.id: r.as_dict() for r in before.records.values()
    }
    key = ("payments", Metric.ERRORS)
    assert after.telemetry.score(*key) == pytest.approx(before.telemetry.score(*key), rel=0.05)
    rig.run(60)
    assert [r.state for r in rig.records] == [State.KEPT]


def test_the_audit_log_tells_the_whole_story_and_cannot_be_edited() -> None:
    rig = Rig().calm().break_with("bad-deploy")
    rig.run(60)
    store = rig.loop.store
    kinds = [e["kind"] for _, e in store.audit_entries()]
    assert kinds == [
        "incident.opened", "action.cleared", "action.applying", "action.verifying",
        "action.kept", "incident.resolved",
    ]  # fmt: skip
    entries = [json.dumps(e, sort_keys=True, separators=(",", ":")) for _, e in store.audit_entries()]
    honest, forged = MerkleLog(), MerkleLog()
    for entry in entries:
        honest.append(entry.encode())
        forged.append(entry.replace("payments", "search").encode())
    assert honest.root() == store.merkle.root()
    assert forged.root() != store.merkle.root()


def test_a_proposal_for_a_closed_incident_is_turned_away() -> None:
    rig = Rig().calm().break_with("bad-deploy")
    rig.run(60)
    incident = next(iter(rig.loop.desk.incidents))
    with pytest.raises(NotAllowed, match="no open incident"):
        rig.loop.propose("playbook", Proposal(incident=incident, action=rollback("payments"), reason=""))


def test_the_state_machine_has_no_dead_ends_and_no_way_back() -> None:
    def leads_to(state: State) -> set[State]:
        found: set[State] = set()
        todo = [state]
        while todo:
            for nxt in NEXT.get(todo.pop(), ()):
                if nxt not in found:
                    found.add(nxt)
                    todo.append(nxt)
        return found

    for state in State:
        assert state not in leads_to(state)
        assert state not in NEXT or any(s not in NEXT for s in leads_to(state))


def test_the_wrong_fix_is_undone_and_the_next_person_is_told() -> None:
    """The release looks guilty in every respect, and is not. Being wrong is allowed; hiding it is not."""
    rig = Rig(seed=3).calm().break_with("expired-key")
    rig.run(80)
    (tried,) = [r for r in rig.records if r.receipt]
    assert (str(tried.action), tried.state, tried.note) == (
        "roll back payments",
        State.UNDONE,
        "did not help",
    )
    assert rig.world.services["payments"].revisions[0].id == "v133"  # as it was
    (incident,) = rig.loop.desk.incidents.values()
    assert incident.phase is Phase.ESCALATED
    assert incident.summary.startswith("Already tried: roll back payments (undone: did not help).")


EIGHT_AT_ONCE = """
import asyncio, itertools, json
from quaymaster.control import ControlLoop
from quaymaster.sim.provider import SimProvider
from quaymaster.sim.world import Effect, Service, World
from quaymaster.store import Store
from rig import CONFIG, TRUSTING

shops = [f"shop-{i}" for i in range(8)]  # none of them calls another
world = World([Service(n, 5, 4, 4, journey_rps=100, importance=1 / 8, objective_ms=150) for n in shops])
ids = itertools.count(1)
loop = ControlLoop(SimProvider(world), Store(), TRUSTING, CONFIG, new_id=lambda: f"{next(ids):04d}")
for tick in range(130):
    if tick == 60:
        for name in shops:
            world.deploy(name, Effect(errors=0.5, leak=0.03, message="ERROR no"))
    loop.tick(world.step())
    for incident in loop.wanting():
        asyncio.run(loop.investigate(incident))
assert len(loop.desk.incidents) == 8
assert any(r.state == "kept" for r in loop.records.values())
print(loop.store.merkle.root().hex())
print(json.dumps([i.as_dict() for i in loop.desk.incidents.values()]))
"""


def test_the_same_telemetry_gives_the_same_decisions_in_every_process() -> None:
    """Python walks through a set in another order each time it starts. Nothing may depend on that."""
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).parent)}
    outcomes = {
        subprocess.run(
            [sys.executable, "-c", EIGHT_AT_ONCE],
            env={**env, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            check=True,
        ).stdout
        for seed in ("1", "2", "3")
    }
    assert len(outcomes) == 1
