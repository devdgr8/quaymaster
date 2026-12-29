"""The service call graph: who calls whom, and what that implies."""

from __future__ import annotations

import heapq
import math
from collections import deque
from collections.abc import Callable, Iterable, Mapping


class CallGraph:
    """Directed edges caller -> callee, weighted by calls made per request the caller serves."""

    def __init__(
        self, edges: Mapping[tuple[str, str], float] | None = None, nodes: Iterable[str] = ()
    ) -> None:
        self.callees: dict[str, dict[str, float]] = {}
        self.callers: dict[str, dict[str, float]] = {}
        for node in nodes:
            self.add_node(node)
        for (caller, callee), weight in (edges or {}).items():
            self.add_edge(caller, callee, weight)

    def add_node(self, node: str) -> None:
        self.callees.setdefault(node, {})
        self.callers.setdefault(node, {})

    def add_edge(self, caller: str, callee: str, weight: float = 1.0) -> None:
        self.add_node(caller)
        self.add_node(callee)
        self.callees[caller][callee] = weight
        self.callers[callee][caller] = weight

    def __contains__(self, node: str) -> bool:
        return node in self.callees

    def __len__(self) -> int:
        return len(self.callees)

    # ------------------------------------------------------------------ reachability

    def upstream(self, node: str) -> set[str]:
        """Everything that can feel a failure of ``node``: all direct and indirect callers."""
        return self._reach(node, self.callers)

    def downstream(self, node: str) -> set[str]:
        return self._reach(node, self.callees)

    @staticmethod
    def _reach(start: str, step: Mapping[str, Mapping[str, float]]) -> set[str]:
        seen: set[str] = set()
        queue = deque(step.get(start, ()))
        while queue:
            node = queue.popleft()
            if node not in seen:
                seen.add(node)
                queue.extend(step[node])
        seen.discard(start)
        return seen

    def components(self) -> list[list[str]]:
        """Strongly connected components (Tarjan), in O(V + E).

        Two properties matter here. Services that call each other in a loop come out as one group,
        so the algorithms below never recurse forever. And Tarjan emits a component only after every
        component it can reach, i.e. callees first, which is exactly the order :meth:`exposure`
        needs. No separate topological sort. Iterative, so a deep chain cannot hit Python's
        recursion limit.
        """
        index: dict[str, int] = {}
        low: dict[str, int] = {}
        on_stack: set[str] = set()
        stack: list[str] = []
        found: list[list[str]] = []
        for root in self.callees:
            if root in index:
                continue
            work = [(root, iter(self.callees[root]))]
            index[root] = low[root] = len(index)
            stack.append(root)
            on_stack.add(root)
            while work:
                node, rest = work[-1]
                for child in rest:
                    if child not in index:
                        index[child] = low[child] = len(index)
                        stack.append(child)
                        on_stack.add(child)
                        work.append((child, iter(self.callees[child])))
                        break
                    if child in on_stack:
                        low[node] = min(low[node], index[child])
                else:
                    work.pop()
                    if work:
                        parent = work[-1][0]
                        low[parent] = min(low[parent], low[node])
                    if low[node] == index[node]:
                        group: list[str] = []
                        while True:
                            member = stack.pop()
                            on_stack.discard(member)
                            group.append(member)
                            if member == node:
                                break
                        found.append(group)
        return found

    # ------------------------------------------------------------------ questions we ask

    def exposure(self, target: str, entries: Mapping[str, float]) -> float:
        """Share of user requests that touch ``target``: the blast radius of breaking it.

        Dynamic programming, callees before callers. A request handled by ``s`` touches the target
        with at most the sum, over the calls ``s`` makes, of calls per request x the chance that such
        a call does. That is Boole's inequality, and it holds however the calls depend on each other:
        "either by card or by UPI" is no problem. So the answer can be too high but not too low, which
        is the right way round for a safety check. ``entries`` maps each user-facing service to its
        share of traffic.

        Services that call each other in a loop have no order. Their values start low and are raised
        until they agree, which happens unless the loop feeds itself. Then the worst is assumed.
        """
        touch: dict[str, float] = {}
        for group in self.components():
            below = {s: sum(w * touch[c] for c, w in self.callees[s].items() if c in touch) for s in group}
            if target in below:
                below[target] = 1.0
            now = {s: min(1.0, v) for s, v in below.items()}
            loop = {s: [(c, w) for c, w in self.callees[s].items() if c in below] for s in group}
            for _ in range(200 if any(loop.values()) else 0):
                nxt = {s: min(1.0, below[s] + sum(w * now[c] for c, w in loop[s])) for s in group}
                settled = all(nxt[s] - now[s] < 1e-7 for s in group)
                now = nxt
                if settled:
                    break
            else:
                if any(loop.values()):
                    now = {s: float(v > 0) for s, v in now.items()}
            touch.update(now)
        total = sum(entries.values())
        return sum(share * touch.get(e, 0.0) for e, share in entries.items()) / total if total else 0.0

    def blame_walk(
        self,
        impacted: Mapping[str, float],
        symptom: Callable[[str], float],
        own: Callable[[str], float],
        *,
        restart: float = 0.15,
        tolerance: float = 1e-6,
        max_rounds: int = 200,
    ) -> dict[str, float]:
        """Random walk with restart, from where users hurt towards what is hurting them.

        At each service the walker either follows a call to a callee, in proportion to how unhealthy
        that callee looks, or stays put, in proportion to the trouble the callees do NOT explain. It
        therefore piles up on services that are sick for reasons of their own. This is personalised
        PageRank with telemetry as the edge weights; it converges geometrically in 1 - restart.
        """
        nodes = list(self.callees)
        total = sum(v for n, v in impacted.items() if n in self.callees)
        if not total:
            return dict.fromkeys(nodes, 0.0)
        home = {n: impacted.get(n, 0.0) / total for n in nodes}
        moves: dict[str, list[tuple[str, float]]] = {}
        for node in nodes:
            options = [(c, max(0.0, symptom(c)) * min(1.0, w)) for c, w in self.callees[node].items()]
            options.append((node, max(0.0, own(node))))
            weight = sum(v for _, v in options)
            moves[node] = [(n, v / weight) for n, v in options if v > 0] if weight > 0 else [(node, 1.0)]
        mass = dict(home)
        for _ in range(max_rounds):
            nxt = {n: restart * home[n] for n in nodes}
            for node, held in mass.items():
                if held:
                    for target, chance in moves[node]:
                        nxt[target] += (1 - restart) * held * chance
            change = sum(abs(nxt[n] - mass[n]) for n in nodes)
            mass = nxt
            if change < tolerance:
                break
        return mass

    def strongest_path(self, start: str, goal: str, strength: Callable[[str], float]) -> list[str]:
        """The call chain along which the symptom is strongest, for showing a human how it spread.

        Maximising a product of strengths in (0, 1] is minimising a sum of -log(strength), which are
        non-negative, so Dijkstra applies.
        """
        if start not in self or goal not in self:
            return []
        best = {start: 0.0}
        came: dict[str, str] = {}
        heap = [(0.0, start)]
        while heap:
            cost, node = heapq.heappop(heap)
            if node == goal:
                path = [goal]
                while path[-1] != start:
                    path.append(came[path[-1]])
                return path[::-1]
            if cost > best[node]:
                continue
            for callee in self.callees[node]:
                step = cost - math.log(min(1.0, max(1e-6, strength(callee))))
                if step < best.get(callee, math.inf):
                    best[callee] = step
                    came[callee] = node
                    heapq.heappush(heap, (step, callee))
        return []
