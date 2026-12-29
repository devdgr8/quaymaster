"""The promises of infra/base.py, held against both platforms, and what is special about Kubernetes."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass

import pytest
from fake_kube import APPS, CORE, FakeCluster
from hypothesis import given, settings
from hypothesis import strategies as st
from rig import flip, restart, rollback, scale

from quaymaster.infra.base import NotLeader, Provider, ProviderError, Stale, Unavailable
from quaymaster.infra.kube import KubeProvider
from quaymaster.infra.lease import KubeLease
from quaymaster.infra.workload import DOMAIN, MARKER, quantity
from quaymaster.sim.provider import SimProvider
from quaymaster.sim.shop import build_shop
from quaymaster.types import Action, ChangeKind


@dataclass
class Platform:
    provider: Provider
    writes: Callable[[], int]
    meddle: Callable[[], None]  # someone else scales payments
    refresh: Callable[[], None]

    def version(self) -> str:
        return self.provider.inventory()["payments"].version


def shop() -> FakeCluster:
    c = FakeCluster()
    c.create("payments", "shop:v1", connects_to="postgres=6", kill_switches="upi-failover", entry_share="0")
    c.create("web", "shop:v1", entry_share="1")
    c.flags("payments", upi_failover="false", dark_mode="true")
    c.deploy("payments", "shop:v2")
    c.settle("payments")
    return c


def look(c: FakeCluster, **kw: float) -> KubeProvider:
    p = KubeProvider(c, "shop", now=lambda: c.time, **kw)  # type: ignore[arg-type]
    p.install(p.fetch())
    return p


@pytest.fixture(params=["simulator", "kubernetes"])
def platform(request: pytest.FixtureRequest) -> Platform:
    if request.param == "simulator":
        world = build_shop(0)
        world.deploy("payments")
        sim = SimProvider(world)
        return Platform(sim, lambda: len(sim.writes), lambda: world.scale("payments", 7), lambda: None)
    c = shop()
    kube = look(c)

    def meddle() -> None:
        c.edit("payments", lambda d: d["spec"].__setitem__("replicas", 7))

    return Platform(kube, lambda: len(c.writes), meddle, lambda: kube.install(kube.fetch()) and None)


ACTIONS = [
    rollback("payments"),
    restart("payments"),
    scale("payments", 3),
    flip("payments", "upi-failover", True),
]


@pytest.mark.parametrize("action", ACTIONS, ids=str)
def test_an_action_happens_once_however_often_it_is_sent(platform: Platform, action: Action) -> None:
    expect = platform.version()
    first = platform.provider.apply("act-1", action, epoch=1, expect=expect)
    again = platform.provider.apply("act-1", action, epoch=1, expect=expect)
    assert first == again
    assert platform.writes() == 1
    assert platform.version() == first.version != expect


@pytest.mark.parametrize("action", ACTIONS, ids=str)
def test_undoing_happens_once_and_restores_what_was_there(platform: Platform, action: Action) -> None:
    before = platform.provider.inventory()["payments"]
    receipt = platform.provider.apply("act-1", action, epoch=1, expect=before.version)
    for _ in range(2):
        platform.provider.undo("act-1", action, receipt, epoch=1)
    after = platform.provider.inventory()["payments"]
    assert (after.replicas, after.flags) == (before.replicas, before.flags)
    assert after.revisions[0].id.split()[0] == before.revisions[0].id.split()[0]
    assert platform.writes() == (1 if action.kind == "restart" else 2)


def test_nothing_is_written_over_someone_elses_change(platform: Platform) -> None:
    expect = platform.version()
    platform.meddle()
    with pytest.raises(Stale):
        platform.provider.apply("act-1", rollback("payments"), epoch=1, expect=expect)
    assert platform.writes() == 0


def test_nothing_is_undone_over_someone_elses_change(platform: Platform) -> None:
    receipt = platform.provider.apply("act-1", rollback("payments"), epoch=1, expect=platform.version())
    platform.meddle()
    with pytest.raises(Stale):
        platform.provider.undo("act-1", rollback("payments"), receipt, epoch=1)
    platform.refresh()
    assert platform.provider.inventory()["payments"].replicas == 7


def test_a_deposed_leader_is_turned_away(platform: Platform) -> None:
    platform.provider.apply("act-2", scale("payments", 3), epoch=2, expect=platform.version())
    with pytest.raises(NotLeader):
        platform.provider.apply("act-1", scale("payments", 4), epoch=1, expect=platform.version())
    assert platform.writes() == 1


# --------------------------------------------------------------------------- Kubernetes only


def test_a_new_process_finds_what_the_old_one_did() -> None:
    """The write went through, the answer was lost, and the process died."""
    c = shop()
    old = look(c)
    expect = old.inventory()["payments"].version
    c.lose_answers = 1
    with pytest.raises(Unavailable):
        old.apply("act-1", rollback("payments"), epoch=1, expect=expect)
    new = look(c)
    receipt = new.apply("act-1", rollback("payments"), epoch=2, expect=expect)
    assert receipt.version == new.inventory()["payments"].version
    assert len(c.writes) == 1
    new.undo("act-1", rollback("payments"), receipt, epoch=2)
    assert c.image("payments") == "shop:v2"


def test_a_pod_becoming_ready_in_between_is_no_conflict() -> None:
    c = shop()
    kube = look(c)
    moves = iter([True, True, False])

    def busy(_: str) -> None:
        if next(moves, False):
            c.touch_status("payments")

    c.before_write = busy
    kube.apply("act-1", rollback("payments"), epoch=1, expect=kube.inventory()["payments"].version)
    assert c.image("payments") == "shop:v1"
    assert len(c.writes) == 1


def test_someone_who_is_quicker_by_a_millisecond_wins() -> None:
    c = shop()
    kube = look(c)
    c.before_write = lambda _: c.edit("payments", lambda d: d["spec"].__setitem__("replicas", 5))
    with pytest.raises(Stale):
        kube.apply("act-1", rollback("payments"), epoch=1, expect=kube.inventory()["payments"].version)
    assert c.image("payments") == "shop:v2"


def test_admission_policies_are_asked_before_anything_changes() -> None:
    c = shop()
    kube = look(c)
    c.admission = lambda d: "denied by policy: at most 4" if d["spec"]["replicas"] > 4 else ""
    with pytest.raises(ProviderError, match="denied by policy"):
        kube.apply("act-1", scale("payments", 5), epoch=1, expect=kube.inventory()["payments"].version)
    assert not c.writes


def test_a_release_that_was_taken_back_is_no_way_back(platform: Platform) -> None:
    bad = platform.provider.inventory()["payments"].revisions[0].id
    platform.provider.apply("act-1", rollback("payments"), epoch=1, expect=platform.version())
    platform.refresh()
    assert bad not in [r.id for r in platform.provider.inventory()["payments"].revisions]


def test_a_restart_is_not_a_release_to_go_back_to() -> None:
    """``kubectl rollout undo`` after ``rollout restart`` returns to the very same code."""
    c = shop()
    c.time += 60
    kube = look(c)
    kube.apply("act-1", restart("payments"), epoch=1, expect=kube.inventory()["payments"].version)
    kube.install(kube.fetch())
    kube.apply("act-2", rollback("payments"), epoch=1, expect=kube.inventory()["payments"].version)
    assert c.image("payments") == "shop:v1"


def test_a_rollback_never_returns_to_a_withdrawn_release() -> None:
    c = shop()
    c.deploy("payments", "shop:v3")
    kube = look(c)
    kube.apply("act-1", rollback("payments"), epoch=1, expect=kube.inventory()["payments"].version)
    assert c.image("payments") == "shop:v2"
    kube.install(kube.fetch())
    kube.apply("act-2", rollback("payments"), epoch=1, expect=kube.inventory()["payments"].version)
    assert c.image("payments") == "shop:v1"


def test_settled_means_that_the_controller_has_caught_up() -> None:
    c = shop()
    kube = look(c, flag_delay=0)
    assert kube.settled("payments")
    kube.apply("act-1", scale("payments", 4), epoch=1, expect=kube.inventory()["payments"].version)
    assert not kube.settled("payments")
    c.settle("payments")
    kube.install(kube.fetch())
    assert kube.settled("payments")


def test_a_picture_taken_before_our_own_write_does_not_undo_it_in_memory() -> None:
    c = shop()
    ticks = iter(range(1000))
    kube = KubeProvider(c, "shop", now=lambda: c.time, clock=lambda: float(next(ticks)))
    kube.install(kube.fetch())
    old_picture = kube.fetch()
    kube.apply("act-1", scale("payments", 4), epoch=1, expect=kube.inventory()["payments"].version)
    kube.install(old_picture)
    assert kube.inventory()["payments"].replicas == 4


def test_changes_are_noticed_and_attributed() -> None:
    c = shop()
    kube = look(c)
    c.deploy("payments", "shop:v3")
    c.edit("web", lambda d: d["spec"].__setitem__("replicas", 3))
    c.flags("payments", upi_failover="true", dark_mode="true")
    theirs = {(x.service, x.kind): x for x in kube.install(kube.fetch())}
    assert theirs["payments", ChangeKind.DEPLOY].detail == "release v3 (revision 3)"
    assert theirs["web", ChangeKind.SCALE].was == "2"
    assert theirs["payments", ChangeKind.FLAG].detail == "upi-failover turned on"
    assert not any(x.action for x in theirs.values())
    kube.apply("act-1", rollback("payments"), epoch=1, expect=kube.inventory()["payments"].version)
    ours = kube.install(kube.fetch())
    assert [(x.action, x.detail) for x in ours] == [("act-1", "rollback to v2 (revision 2)")]
    assert kube.install(kube.fetch()) == []


def test_a_release_from_just_before_we_started_is_still_a_suspect() -> None:
    c = shop()
    kube = KubeProvider(c, "shop", now=lambda: c.time)
    found = [x for x in kube.install(kube.fetch()) if x.service == "payments"]
    assert [x.detail for x in found] == ["release v2 (revision 2)"]
    c.time += 7200
    late = KubeProvider(c, "shop", now=lambda: c.time)
    assert late.install(late.fetch()) == []


def test_after_a_restart_we_know_what_was_our_own_doing() -> None:
    def release_seen_by_a_new_process() -> tuple[str, str]:
        fresh = KubeProvider(c, "shop", now=lambda: c.time)
        (found,) = [x for x in fresh.install(fresh.fetch()) if x.service == "payments"]
        return found.detail, found.action

    c = shop()
    kube = look(c)
    kube.apply("act-1", scale("payments", 4), epoch=1, expect=kube.inventory()["payments"].version)
    assert release_seen_by_a_new_process() == ("release v2 (revision 2)", "")  # we did no more than scale it
    kube.apply("act-2", rollback("payments"), epoch=1, expect=kube.inventory()["payments"].version)
    c.settle("payments")
    assert release_seen_by_a_new_process() == ("release v1 (revision 3)", "act-2")


def test_bringing_back_an_old_release_counts_as_a_new_change() -> None:
    c = shop()
    c.time += 7200
    kube = look(c)
    c.time += 60
    c.deploy("payments", "shop:v1")
    assert [x.detail for x in kube.install(kube.fetch())] == ["rollback to v1 (revision 3)"]
    assert kube.inventory()["payments"].revisions[0].created == c.time
    c.settle("payments")
    fresh = look(c)  # a new process has to work it out from the rollout, not the ReplicaSet's age
    assert fresh.inventory()["payments"].revisions[0].created == c.time


@pytest.mark.parametrize(
    ("note", "value"),
    [("protcted", "true"), ("max-replicas", "many"), ("entry-share", "7"), ("protected", "yes")],
)
def test_a_typo_in_an_annotation_makes_things_stricter(note: str, value: str) -> None:
    c = shop()
    c.create("typo", "shop:v1", **{note: value})
    assert look(c).inventory()["typo"].protected


def test_only_labelled_workloads_exist() -> None:
    c = shop()
    c.create("vault", "vault:v1")
    c.objects[f"{APPS}/deployments/vault"]["metadata"]["labels"] = {}
    kube = look(c)
    assert "vault" not in kube.inventory()
    with pytest.raises(ProviderError):
        kube.apply("act-1", restart("vault"), epoch=1, expect="")


def test_a_note_that_was_edited_by_hand_stops_everything() -> None:
    c = shop()
    c.edit("payments", lambda d: d["metadata"]["annotations"].__setitem__(MARKER, "{oops"))
    kube = look(c)
    with pytest.raises(ProviderError, match="edited by hand"):
        kube.apply("act-1", restart("payments"), epoch=1, expect=kube.inventory()["payments"].version)


def test_an_autoscaler_keeps_its_replicas() -> None:
    c = shop()
    target = {"kind": "Deployment", "name": "payments"}
    c.objects["/apis/autoscaling/v2/namespaces/shop/horizontalpodautoscalers/p"] = {
        "metadata": {"name": "p"}, "spec": {"scaleTargetRef": target},
    }  # fmt: skip
    kube = look(c)
    assert kube.inventory()["payments"].autoscaled
    with pytest.raises(ProviderError, match="autoscaler"):
        kube.apply("act-1", scale("payments", 4), epoch=1, expect=kube.inventory()["payments"].version)
    c.edit("payments", lambda d: d["spec"].__setitem__("replicas", 9))
    assert not [x for x in kube.install(kube.fetch()) if x.kind is ChangeKind.SCALE]


def test_an_autoscaler_at_work_does_not_keep_us_from_undoing() -> None:
    """It changes the replicas all the time, and most of all during an incident. That is not someone else
    stepping in, but it does move the generation of the object."""
    c = shop()
    c.objects["/apis/autoscaling/v2/namespaces/shop/horizontalpodautoscalers/p"] = {
        "metadata": {"name": "p"}, "spec": {"scaleTargetRef": {"kind": "Deployment", "name": "payments"}},
    }  # fmt: skip
    kube = look(c)
    bad, checked = c.image("payments"), kube.inventory()["payments"].version
    c.edit("payments", lambda d: d["spec"].__setitem__("replicas", 5))
    receipt = kube.apply("act-1", rollback("payments"), epoch=1, expect=checked)
    assert c.image("payments") != bad
    c.edit("payments", lambda d: d["spec"].__setitem__("replicas", 9))
    kube.install(kube.fetch())
    assert kube.inventory()["payments"].version == receipt.version
    kube.undo("act-1", rollback("payments"), receipt, epoch=1)
    assert c.image("payments") == bad
    assert c.objects[f"{APPS}/deployments/payments"]["spec"]["replicas"] == 9


def test_restart_counts_never_go_down() -> None:
    c = shop()
    c.pod("a", "payments", 3)
    kube = look(c)
    assert kube.restarts["payments"] == 3
    del c.objects[f"{CORE}/pods/a"]
    c.pod("b", "payments", 1)
    kube.install(kube.fetch())
    assert kube.restarts["payments"] == 4


def test_a_flag_needs_time_to_reach_the_pods() -> None:
    c = shop()
    at = [0.0]
    kube = KubeProvider(c, "shop", now=lambda: c.time, clock=lambda: at[0], flag_delay=75)
    kube.install(kube.fetch())
    at[0] = 1.0
    action = flip("payments", "upi-failover", True)
    kube.apply("act-1", action, epoch=1, expect=kube.inventory()["payments"].version)
    assert c.objects[f"{CORE}/configmaps/payments-flags"]["data"]["upi-failover"] == "true"
    assert not kube.settled("payments")
    at[0] = 80.0
    assert kube.settled("payments")


@pytest.mark.parametrize(
    ("text", "value"), [("250m", 0.25), ("64Mi", 64 * 2**20), ("1.5", 1.5), ("2G", 2e9), ("1", 1)]
)
def test_quantities(text: str, value: float) -> None:
    assert quantity(text) == pytest.approx(value)


# --------------------------------------------------------------------------- the lease


def candidates(
    c: FakeCluster, at: list[float], count: int, floor: Callable[[], int] = lambda: 0
) -> list[KubeLease]:
    return [
        KubeLease(c, "shop", "q", f"pod-{n}", ttl=30, floor=floor, clock=lambda: at[0], now=lambda: at[0])
        for n in range(count)
    ]


def test_one_leads_and_the_other_takes_over_only_after_silence() -> None:
    c, at = FakeCluster(), [1000.0]
    a, b = candidates(c, at, 2)
    a.poll()
    b.poll()
    assert (a.epoch(), b.epoch()) == (1, None)
    for _ in range(6):  # a has died
        at[0] += 5
        b.poll()
    assert b.epoch() is None
    at[0] += 1
    b.poll()
    assert (a.epoch(), b.epoch()) == (None, 2)
    a.poll()  # a was only paused after all
    assert (a.epoch(), b.epoch()) == (None, 2)


def test_a_clean_shutdown_hands_over_at_once() -> None:
    c, at = FakeCluster(), [1000.0]
    a, b = candidates(c, at, 2)
    a.poll()
    a.release()
    b.poll()
    assert (a.epoch(), b.epoch()) == (None, 2)


def test_a_deleted_lease_does_not_start_the_count_again() -> None:
    """Otherwise the marks left on the cluster would look like those of a future leader, for ever."""
    c, at, highest = FakeCluster(), [1000.0], [0]
    a, b = candidates(c, at, 2, floor=lambda: highest[0])
    a.poll()
    highest[0] = 7
    a.poll()  # still ours, but marks from an earlier life turn up
    assert a.epoch() == 8
    c.objects.clear()
    b.poll()
    assert b.epoch() == 8  # one above the highest mark


@settings(max_examples=300, deadline=None)
@given(st.lists(st.tuples(st.integers(0, 2), st.floats(0.1, 40)), max_size=60))
def test_there_is_never_more_than_one_leader(steps: list[tuple[int, float]]) -> None:
    c, at = FakeCluster(), [1000.0]
    everyone = candidates(c, at, 3)
    epochs: list[int] = []
    for who, wait in steps:
        everyone[who].poll()
        leading = [e for x in everyone if (e := x.epoch()) is not None]
        assert len(leading) <= 1
        epochs += leading
        at[0] += wait
    assert epochs == sorted(epochs)


def test_the_domain_is_used_consistently() -> None:
    assert MARKER.startswith(DOMAIN)
