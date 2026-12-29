"""An append-only Merkle tree with the hashing rules of RFC 6962 (Certificate Transparency)."""

from __future__ import annotations

import hashlib
from collections.abc import Sequence


def leaf_hash(data: bytes) -> bytes:
    # The 0x00 / 0x01 prefixes stop a pair of child hashes from being passed off as a leaf.
    return hashlib.sha256(b"\x00" + data).digest()


def node_hash(left: bytes, right: bytes) -> bytes:
    return hashlib.sha256(b"\x01" + left + right).digest()


def _split(size: int) -> int:
    """Largest power of two strictly smaller than ``size``."""
    return 1 << ((size - 1).bit_length() - 1)


EMPTY_ROOT = hashlib.sha256(b"").digest()


class MerkleLog:
    """Answers two questions an auditor has, each with O(log n) hashes instead of the whole log.

    * inclusion:   "is this action really in the log?"
    * consistency: "is today's log yesterday's log plus new entries, with nothing rewritten?"

    A plain hash chain can answer both only by replaying every entry.
    """

    def __init__(self) -> None:
        # _levels[h][i] is the hash of the complete subtree of 2**h leaves starting at i * 2**h.
        self._levels: list[list[bytes]] = [[]]

    def __len__(self) -> int:
        return len(self._levels[0])

    def append(self, data: bytes) -> int:
        """Add an entry and return its index. Amortised O(1) hashes."""
        node, height = leaf_hash(data), 0
        self._levels[0].append(node)
        while len(self._levels[height]) % 2 == 0:
            node = node_hash(self._levels[height][-2], node)
            height += 1
            if height == len(self._levels):
                self._levels.append([])
            self._levels[height].append(node)
        return len(self) - 1

    def truncate(self, size: int) -> None:
        """Forget entries that never became durable (the database rolled back)."""
        for height, level in enumerate(self._levels):
            del level[size >> height :]

    def _hash(self, start: int, size: int) -> bytes:
        """Hash of leaves [start, start + size)."""
        if size & (size - 1) == 0:
            return self._levels[size.bit_length() - 1][start // size]
        k = _split(size)
        return node_hash(self._hash(start, k), self._hash(start + k, size - k))

    def root(self, size: int | None = None) -> bytes:
        size = len(self) if size is None else size
        if not 0 <= size <= len(self):
            raise IndexError(size)
        return self._hash(0, size) if size else EMPTY_ROOT

    def inclusion(self, index: int, size: int | None = None) -> list[bytes]:
        size = len(self) if size is None else size
        if not 0 <= index < size <= len(self):
            raise IndexError(index)
        path: list[bytes] = []
        start = 0
        while size > 1:
            k = _split(size)
            if index - start < k:
                path.append(self._hash(start + k, size - k))
                size = k
            else:
                path.append(self._hash(start, k))
                start, size = start + k, size - k
        return path[::-1]

    def consistency(self, old: int, new: int | None = None) -> list[bytes]:
        new = len(self) if new is None else new
        if not 0 < old <= new <= len(self):
            raise IndexError(old)
        path: list[bytes] = []
        start, size, whole = 0, new, True
        while old - start != size:
            k = _split(size)
            if old - start <= k:
                path.append(self._hash(start + k, size - k))
                size = k
            else:
                path.append(self._hash(start, k))
                start, size, whole = start + k, size - k, False
        if not whole:
            path.append(self._hash(start, size))
        return path[::-1]


def verify_inclusion(data: bytes, index: int, size: int, path: Sequence[bytes], root: bytes) -> bool:
    if not 0 <= index < size:
        return False
    fn, sn, node = index, size - 1, leaf_hash(data)
    for sibling in path:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            node = node_hash(sibling, node)
            while not fn & 1 and fn:
                fn, sn = fn >> 1, sn >> 1
        else:
            node = node_hash(node, sibling)
        fn, sn = fn >> 1, sn >> 1
    return sn == 0 and node == root


def verify_consistency(old: int, new: int, old_root: bytes, new_root: bytes, path: Sequence[bytes]) -> bool:
    if not 0 < old <= new:
        return False
    if old == new:
        return not path and old_root == new_root
    proof = list(path)
    if old & (old - 1) == 0:
        proof.insert(0, old_root)
    if not proof:
        return False
    fn, sn = old - 1, new - 1
    while fn & 1:
        fn, sn = fn >> 1, sn >> 1
    first = second = proof[0]
    for sibling in proof[1:]:
        if sn == 0:
            return False
        if fn & 1 or fn == sn:
            first, second = node_hash(sibling, first), node_hash(sibling, second)
            while not fn & 1 and fn:
                fn, sn = fn >> 1, sn >> 1
        else:
            second = node_hash(second, sibling)
        fn, sn = fn >> 1, sn >> 1
    return sn == 0 and first == old_root and second == new_root
