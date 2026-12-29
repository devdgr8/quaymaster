"""Disjoint sets, used to fold a storm of alerts into one incident."""

from __future__ import annotations

from collections.abc import Hashable


class UnionFind[T: Hashable]:
    """Near-constant-time grouping: union by size plus path halving, O(alpha(n)) amortised."""

    def __init__(self) -> None:
        self._parent: dict[T, T] = {}
        self._size: dict[T, int] = {}

    def add(self, item: T) -> None:
        if item not in self._parent:
            self._parent[item] = item
            self._size[item] = 1

    def find(self, item: T) -> T:
        self.add(item)
        while self._parent[item] != item:
            self._parent[item] = self._parent[self._parent[item]]
            item = self._parent[item]
        return item

    def union(self, a: T, b: T) -> None:
        a, b = self.find(a), self.find(b)
        if a == b:
            return
        if self._size[a] < self._size[b]:
            a, b = b, a
        self._parent[b] = a
        self._size[a] += self._size[b]

    def groups(self) -> list[set[T]]:
        found: dict[T, set[T]] = {}
        for item in self._parent:
            found.setdefault(self.find(item), set()).add(item)
        return list(found.values())
