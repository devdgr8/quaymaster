"""Ranked text search (BM25) over runbooks and past incidents."""

from __future__ import annotations

import heapq
import math
import re
from collections import Counter

_WORD = re.compile(r"[a-z0-9]+")


def words(text: str) -> list[str]:
    return _WORD.findall(text.lower())


class SearchIndex:
    """An inverted index: word -> the documents containing it.

    A query touches only the postings of its own words, not every document. BM25 rewards rare words
    and stops rewarding repetition, so a long runbook does not win by being long.
    """

    def __init__(self, k1: float = 1.5, b: float = 0.75) -> None:
        self._k1, self._b = k1, b
        self._postings: dict[str, dict[str, int]] = {}
        self._length: dict[str, int] = {}

    def __len__(self) -> int:
        return len(self._length)

    def add(self, doc_id: str, text: str) -> None:
        if doc_id in self._length:
            self.remove(doc_id)
        counts = Counter(words(text))
        self._length[doc_id] = sum(counts.values())
        for word, times in counts.items():
            self._postings.setdefault(word, {})[doc_id] = times

    def remove(self, doc_id: str) -> None:
        del self._length[doc_id]
        for word in [w for w, docs in self._postings.items() if doc_id in docs]:
            del self._postings[word][doc_id]
            if not self._postings[word]:
                del self._postings[word]

    def search(self, query: str, limit: int = 5) -> list[tuple[str, float]]:
        if not self._length:
            return []
        average = sum(self._length.values()) / len(self._length) or 1.0
        scores: dict[str, float] = {}
        for word in dict.fromkeys(words(query)):  # not a set: sums of floats depend on the order
            docs = self._postings.get(word)
            if not docs:
                continue
            rarity = math.log(1 + (len(self._length) - len(docs) + 0.5) / (len(docs) + 0.5))
            for doc_id, times in docs.items():
                norm = self._k1 * (1 - self._b + self._b * self._length[doc_id] / average)
                scores[doc_id] = scores.get(doc_id, 0.0) + rarity * times * (self._k1 + 1) / (times + norm)
        return heapq.nlargest(limit, scores.items(), key=lambda pair: (pair[1], pair[0]))
