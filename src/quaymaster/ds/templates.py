"""Log template mining with a fixed-depth parse tree (Drain, He et al., ICWS 2017)."""

from __future__ import annotations

import re
from collections import OrderedDict
from dataclasses import dataclass

WILD = "<*>"
_VARIABLE = re.compile(r"[\d@]|^[0-9a-fA-F]{8,}$")  # numbers, ids, addresses of machines and of people
_SPLIT = re.compile(r"[\s=:,]+")


def _tokens(line: str) -> list[str]:
    return [WILD if _VARIABLE.search(t) else t for t in _SPLIT.split(line.strip()) if t]


def masked(line: str) -> str:
    """The line without its variable parts. That is all the miner looks at, so nothing more has to be
    stored, and the rest may be somebody's data."""
    return " ".join(_tokens(line))


@dataclass(slots=True)
class Template:
    id: int
    tokens: list[str]
    count: int = 0

    @property
    def text(self) -> str:
        return " ".join(self.tokens)


class TemplateMiner:
    """Turns millions of log lines into a few hundred patterns, one line at a time.

    A line is routed by its token count and first token, then compared only with the handful of
    templates in that leaf, so cost per line does not grow with the number of templates.

    Memory is bounded: past ``limit`` templates, the least recently seen is dropped. Without that, a
    service logging free text (or an attacker) could grow the tree until the process dies.
    """

    def __init__(self, similarity: float = 0.5, limit: int = 2000, max_tokens: int = 60) -> None:
        self._similarity = similarity
        self._limit = limit
        self._max_tokens = max_tokens
        self._leaves: dict[tuple[int, str], list[Template]] = {}
        self._recent: OrderedDict[int, tuple[tuple[int, str], Template]] = OrderedDict()
        self._next_id = 1

    def __len__(self) -> int:
        return len(self._recent)

    def text(self, template_id: int) -> str | None:
        """The pattern behind an id, or None if it has been dropped."""
        entry = self._recent.get(template_id)
        return entry[1].text if entry else None

    def add(self, line: str) -> Template:
        tokens = _tokens(line)[: self._max_tokens] or ["<empty>"]
        key = (len(tokens), tokens[0])
        leaf = self._leaves.setdefault(key, [])
        best, best_score = None, 0.0
        for template in leaf:
            same = sum(a == b for a, b in zip(template.tokens, tokens, strict=True))
            score = same / len(tokens)
            if score > best_score:
                best, best_score = template, score
        if best is None or best_score < self._similarity:
            best = Template(self._next_id, tokens)
            self._next_id += 1
            leaf.append(best)
        else:
            best.tokens = [a if a == b else WILD for a, b in zip(best.tokens, tokens, strict=True)]
        best.count += 1
        self._recent[best.id] = (key, best)
        self._recent.move_to_end(best.id)
        if len(self._recent) > self._limit:
            _, (old_key, old) = self._recent.popitem(last=False)
            self._leaves[old_key].remove(old)
            if not self._leaves[old_key]:
                del self._leaves[old_key]
        return best
