"""Applies actions to the simulated world under the same rules the Kubernetes adapter follows."""

from __future__ import annotations

from ..infra.base import NotLeader, ProviderError, Receipt, Stale
from ..types import Action, Inventory, Kind
from .world import Marker, Service, World


class SimProvider:
    def __init__(self, world: World) -> None:
        self.world = world
        self.writes: list[str] = []  # every real change, for tests that count them

    def inventory(self) -> Inventory:
        return self.world.inventory()

    def settled(self, service: str) -> bool:
        s = self.world.services[service]
        busy = s.rollout is not None or bool(s.booting) or self.world.now < s.restarting_until
        return not busy and not s.down

    def _target(self, name: str, epoch: int) -> Service:
        s = self.world.services.get(name)
        if s is None or s.external:
            raise ProviderError(f"{name} is not something this platform runs")
        if s.marker and s.marker.epoch > epoch:
            raise NotLeader(f"epoch {epoch} is older than {s.marker.epoch}")
        return s

    def apply(self, action_id: str, action: Action, *, epoch: int, expect: str) -> Receipt:
        s = self._target(action.service, epoch)
        if s.marker and s.marker.action_id == action_id:
            return Receipt(str(s.marker.generation), s.marker.undo)
        if str(s.generation) != expect:
            raise Stale(f"{s.name} changed since it was checked")
        undo = self._change(action_id, action, s)
        s.marker = Marker(action_id, epoch, undo, s.generation)
        return Receipt(str(s.generation), undo)

    def _change(self, action_id: str, action: Action, s: Service) -> dict[str, object]:
        world = self.world
        world.acting = action_id
        try:
            match action.kind:
                case Kind.ROLLBACK:
                    if len(s.releases) < 2:
                        raise ProviderError(f"{s.name} has no earlier revision")
                    current, earlier = s.releases[:2]
                    world.rollback(s.name, earlier.id)
                    undo: dict[str, object] = {"revision": current.id}
                case Kind.SCALE:
                    undo = {"replicas": s.replicas}
                    world.scale(s.name, action.replicas or 0)
                case Kind.RESTART:
                    undo = {}
                    world.restart(s.name)
                case Kind.SET_FLAG:
                    if action.flag not in s.flags:
                        raise ProviderError(f"{s.name} has no flag {action.flag}")
                    undo = {"enabled": s.flags[action.flag]}
                    world.set_flag(s.name, action.flag, bool(action.enabled))
        finally:
            world.acting = ""
        self.writes.append(f"{action_id}: {action}")
        return undo

    def undo(self, action_id: str, action: Action, receipt: Receipt, *, epoch: int) -> None:
        s = self._target(action.service, epoch)
        undo_id = f"{action_id}/undo"
        if s.marker and s.marker.action_id == undo_id:
            return
        if str(s.generation) != receipt.version:
            raise Stale(f"{s.name} was changed by someone else after {action_id}")
        world = self.world
        world.acting = undo_id
        try:
            match action.kind:
                case Kind.ROLLBACK:
                    world.rollback(s.name, receipt.undo["revision"])
                case Kind.SCALE:
                    world.scale(s.name, receipt.undo["replicas"])
                case Kind.SET_FLAG:
                    world.set_flag(s.name, action.flag or "", receipt.undo["enabled"])
                case Kind.RESTART:
                    return  # nothing to put back
        finally:
            world.acting = ""
        s.marker = Marker(undo_id, epoch, {}, s.generation)
        self.writes.append(f"{undo_id}: {action}")
