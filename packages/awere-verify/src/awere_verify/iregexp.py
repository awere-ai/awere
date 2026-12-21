"""Parse RFC 9485 and match whole strings with Python re character atoms."""

import re
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from functools import cache
from itertools import groupby
from typing import NoReturn

_METACHARACTERS = frozenset("()*+.?[\\]{|}")
_ESCAPES = {c: c for c in "()*+-.?[\\]^{|}"} | {"n": "\n", "r": "\r", "t": "\t"}
_CATEGORIES = {
    major + minor
    for major, minors in {
        "L": "ultmo",
        "M": "nce",
        "N": "dlo",
        "P": "cdseifo",
        "Z": "slp",
        "S": "mcko",
        "C": "nfco",
    }.items()
    for minor in ("", *minors)
}
_CATEGORY = re.compile(r"\\([pP])\{([A-Z][a-z]?)\}")
_COUNT = re.compile(r"\{([0-9]+)(?:(,)([0-9]*))?\}")
_REPEAT = {"?": (0, 1), "*": (0, None), "+": (1, None)}


@cache
def _unicode_ranges():
    ranges = defaultdict(list)
    for category, points in groupby(
        range(0x110000), lambda point: unicodedata.category(chr(point))
    ):
        start = end = next(points)
        for end in points:
            pass
        span = rf"\U{start:08x}" if start == end else rf"\U{start:08x}-\U{end:08x}"
        ranges[category].append(span)
        ranges[category[0]].append(span)
    return {name: "".join(spans) for name, spans in ranges.items()}


@cache
def _category_match(name):
    ranges = _unicode_ranges().get(name)
    return re.compile(f"[{ranges}]" if ranges else "(?!)").fullmatch


@dataclass(frozen=True, slots=True)
class _Atom:
    regex: str
    categories: tuple[tuple[str, bool], ...] = ()
    negated: bool = False

    def matches(self, char):
        member = bool(self.regex and re.fullmatch(self.regex, char)) or any(
            bool(_category_match(name)(char)) != complement
            for name, complement in self.categories
        )
        return member != self.negated


@dataclass(frozen=True, slots=True)
class _Expression:
    kind: str
    parts: tuple
    size: int = 1


class _Parser:
    def __init__(self, source):
        self.source = source
        self.at = 0

    def peek(self):
        return self.source[self.at : self.at + 1]

    def take(self, token):
        if self.source.startswith(token, self.at):
            self.at += len(token)
            return True
        return False

    def fail(self, why) -> NoReturn:
        raise ValueError(f"{why} at offset {self.at}")

    def expression(self, kind, parts, size):
        if size > 256:
            self.fail("expanded size exceeds 256")
        return _Expression(kind, tuple(parts), max(1, size))

    def alternatives(self, depth):
        branches = [self.branch(depth)]
        while self.take("|"):
            branches.append(self.branch(depth))
        if len(branches) == 1:
            return branches[0]
        return self.expression(
            "choice", branches, sum(branch.size for branch in branches)
        )

    def branch(self, depth):
        pieces = []
        size = 0
        while self.peek() not in ("", ")", "|"):
            piece = self.piece(depth)
            size += piece.size
            if size > 256:
                self.fail("expanded size exceeds 256")
            pieces.append(piece)
        if len(pieces) == 1:
            return pieces[0]
        return self.expression("sequence", pieces, size)

    def piece(self, depth):
        atom = self.atom(depth)
        quantifier = self.peek()
        if quantifier in _REPEAT:
            self.at += 1
            low, high = _REPEAT[quantifier]
        elif quantifier == "{":
            found = _COUNT.match(self.source, self.at)
            if not found:
                self.fail("invalid counted quantifier")
            first, comma, last = found.groups()
            low = self.count(first)
            high = (self.count(last) if last else None) if comma else low
            if high is not None and low > high:
                self.fail("reversed quantifier bounds")
            self.at = found.end()
        else:
            return atom
        copies = low + 1 if high is None else high
        return self.expression("repeat", (atom, low, high), max(1, copies) * atom.size)

    def count(self, digits):
        digits = digits.lstrip("0")
        if len(digits) > 3 or (count := int(digits or "0")) > 256:
            self.fail("quantifier count exceeds 256")
        return count

    def atom(self, depth):
        if self.take("("):
            if depth >= 32:
                self.fail("parentheses nest deeper than 32")
            group = self.alternatives(depth + 1)
            if not self.take(")"):
                self.fail("unclosed group")
            return group
        if self.take("["):
            atom = self.character_class()
        elif self.take("."):
            atom = _Atom(r"[^\n\r]")
        elif self.source.startswith(("\\p", "\\P"), self.at):
            atom = _Atom("", (self.category(),))
        else:
            atom = _Atom(re.escape(self.literal(_METACHARACTERS)))
        return _Expression("atom", (atom,))

    def literal(self, excluded):
        if self.take("\\"):
            char = self.peek()
            if char not in _ESCAPES:
                self.fail("invalid escape")
            self.at += 1
            return _ESCAPES[char]
        char = self.peek()
        if not char or char in excluded or 0xD800 <= ord(char) <= 0xDFFF:
            self.fail("expected a literal character")
        self.at += 1
        return char

    def category(self):
        found = _CATEGORY.match(self.source, self.at)
        if not found or found[2] not in _CATEGORIES:
            self.fail("invalid Unicode general category")
        self.at = found.end()
        return found[2], found[1] == "P"

    def character_class(self):
        negated = self.take("^")
        ranges, categories = [], []
        if self.take("-"):
            ranges.append(r"\-")
        while not self.take("]"):
            if self.take("-"):
                if not self.take("]"):
                    self.fail("unescaped '-' in character class")
                ranges.append(r"\-")
                break
            if self.source.startswith(("\\p", "\\P"), self.at):
                categories.append(self.category())
                continue
            low = self.literal("[]-")
            if self.peek() == "-" and not self.source.startswith("-]", self.at):
                self.at += 1
                high = self.literal("[]-")
                if low > high:
                    self.fail("reversed character range")
                ranges.append(f"{re.escape(low)}-{re.escape(high)}")
            else:
                ranges.append(re.escape(low))
        if not ranges and not categories:
            self.fail("empty character class")
        return _Atom(
            f"[{''.join(ranges)}]" if ranges else "", tuple(categories), negated
        )


def parse(pattern):
    """Validate the grammar and AWERE's four limits before matching."""
    if not isinstance(pattern, str) or len(pattern) > 4096:
        raise ValueError("expected at most 4096 code points of pattern text")
    parser = _Parser(pattern)
    expression = parser.alternatives(0)
    if parser.peek():
        parser.fail("unexpected character")
    return expression


def fullmatch(expression, value):
    """Match the full string with a Thompson graph of translated Python re atoms.

    Evaluating only single-character regexes prevents untrusted repetition and
    choices from causing backtracking over the default string.
    """
    graph: list[tuple[_Atom | None, tuple[int, ...]]] = [(None, ())]

    def state(atom, *successors):
        graph.append((atom, successors))
        return len(graph) - 1

    def build(node, after):
        if node.kind == "atom":
            return state(node.parts[0], after)
        if node.kind == "sequence":
            for part in reversed(node.parts):
                after = build(part, after)
            return after
        if node.kind == "choice":
            return state(None, *(build(part, after) for part in node.parts))
        item, low, high = node.parts
        start = after
        if high is None:
            start = state(None)
            graph[start] = (None, (build(item, start), after))
        else:
            for _ in range(high - low):
                start = state(None, build(item, start), after)
        for _ in range(low):
            start = build(item, start)
        return start

    def closure(states):
        stack, visited, ready = list(states), set(), set()
        while stack:
            index = stack.pop()
            if index not in visited:
                visited.add(index)
                atom, successors = graph[index]
                if atom is None and successors:
                    stack.extend(successors)
                else:
                    ready.add(index)
        return frozenset(ready)

    active = closure((build(expression, 0),))
    transitions = {}
    for char in value:
        key = active, char
        if key in transitions:
            active = transitions[key]
        else:
            successors = []
            for index in active:
                atom, targets = graph[index]
                if atom is not None and atom.matches(char):
                    successors.extend(targets)
            active = closure(successors)
            if len(transitions) < 4096:
                transitions[key] = active
        if not active:
            return False
    return 0 in active
