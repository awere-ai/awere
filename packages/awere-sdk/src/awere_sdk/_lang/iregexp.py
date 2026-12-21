"""I-Regexp (RFC 9485): a syntax check and a matcher, for the `pattern` constraint.

An I-Regexp is a small regular expression dialect that every common regex engine
implements the same way. A `pattern` in a schema document (spec/schema/README.md) is one,
and a string conforms when the pattern matches **all** of it (there are no anchors).

This module parses a pattern with the grammar of RFC 9485 section 5.1 and refuses
everything else (groups other than plain parentheses, back references, lazy or
possessive quantifiers, lookaround, `\\d` and the like). There are no anchors: `^` and `$`
are ordinary characters. It matches without
backtracking: the pattern becomes a Thompson automaton, which is run over the code
points of the text (through a lazily built, per-call cache of its state sets), so the time
is proportional to the text and a pattern cannot make validation slow (no catastrophic
backtracking). Three language-neutral limits, checked on the syntax before anything is
built, keep the pattern itself small (spec/schema/README.md, "I-Regexp"): its length
(`MAX_PATTERN_LENGTH`), the nesting depth of its parentheses (`MAX_NESTING_DEPTH`), the
largest count of a quantifier (`MAX_REPEAT`) and its expanded size (`MAX_EXPANDED_SIZE`),
which counts a repeated item once per copy.

Semantics (RFC 9485 section 5.2): `.` matches any code point except U+000A and U+000D;
`\\p{..}` and `\\P{..}` test the Unicode general category (the category of the Unicode
database of the Python in use, so avoid code points that are unassigned in older
versions); a character class matches one code point.
"""

from __future__ import annotations

import unicodedata
from bisect import bisect_right
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from functools import lru_cache

MAX_PATTERN_LENGTH = 4096
"""The most code points of a pattern."""
MAX_NESTING_DEPTH = 32
"""The most parentheses open at the same place in a pattern."""
MAX_REPEAT = 256
"""The largest number in a quantifier (``{n}``, ``{n,}``, ``{n,m}``)."""
MAX_EXPANDED_SIZE = 256
"""The largest expanded size of a pattern: see `_Parser` and the README."""

_SURROGATES = range(0xD800, 0xE000)
_META = frozenset("()*+.?[\\]{|}")
_CATEGORIES = {
    "L": "ultmo",
    "M": "nce",
    "N": "dlo",
    "P": "cdseifo",
    "Z": "slp",
    "S": "mcko",
    "C": "nfco",
}
_DIGITS = tuple("0123456789")
_SINGLE_ESCAPES = {"n": "\n", "r": "\r", "t": "\t"}
_ESCAPABLE = frozenset("()*+-.?[\\]^{|}")


class IRegexpError(ValueError):
    """A pattern is not an I-Regexp; `position` is the offset of the problem."""

    def __init__(self, reason: str, position: int) -> None:
        super().__init__(f"{reason} (at offset {position})")
        self.reason = reason
        self.position = position


type Predicate = Callable[[str], bool]


# Syntax tree ---------------------------------------------------------------------


@dataclass(frozen=True)
class _Char:
    test: Predicate
    size: int = 1


@dataclass(frozen=True)
class _Sequence:
    items: tuple[_Node, ...]
    size: int  # the sum of the items, at least 1 (an empty sequence counts 1)


@dataclass(frozen=True)
class _Choice:
    options: tuple[_Node, ...]
    size: int  # the sum of the options


@dataclass(frozen=True)
class _Repeat:
    item: _Node
    low: int
    high: int | None
    size: int  # the item's size times the number of copies, at least 1


def _copies(low: int, high: int | None) -> int:
    """The copies of the item that count in the expanded size: ``{n,m}`` m, ``{n,}`` n+1."""
    return low + 1 if high is None else high


type _Node = _Char | _Sequence | _Choice | _Repeat


# Parser --------------------------------------------------------------------------


def _is_normal(char: str) -> bool:
    """RFC 9485 NormalChar: any code point but ``( ) * + . ? [ \\ ] { | }`` and surrogates."""
    return char not in _META and ord(char) not in _SURROGATES


def _category(name: str, position: int) -> Predicate:
    """The test for ``\\p{name}``: a major category such as ``L`` or a minor one such as ``Lu``."""
    major, minor = name[:1], name[1:]
    if major not in _CATEGORIES or (
        minor and (len(minor) != 1 or minor not in _CATEGORIES[major])
    ):
        raise IRegexpError(f"unknown Unicode category {name!r}", position)
    if not minor:
        return lambda char: unicodedata.category(char)[0] == major
    return lambda char: unicodedata.category(char) == name


class _Parser:
    def __init__(self, text: str) -> None:
        self.text = text
        self.at = 0
        self.depth = 0
        # Code points where a character test can change its answer, and whether any
        # test looks at the general category: they define the classes of equal
        # characters that the matcher caches by.
        self.points: set[int] = set()
        self.categories = False

    def sized(self, size: int, start: int) -> int:
        """`size`, or a refusal at `start` if the expanded size passes the limit."""
        if size > MAX_EXPANDED_SIZE:
            raise IRegexpError(
                f"the pattern is too large (expanded size over {MAX_EXPANDED_SIZE})",
                start,
            )
        return size

    def fail(self, reason: str) -> IRegexpError:
        return IRegexpError(reason, self.at)

    def peek(self) -> str:
        return self.text[self.at] if self.at < len(self.text) else ""

    def parse(self) -> _Node:
        node = self.alternatives()
        if self.at != len(self.text):
            raise self.fail(f"unexpected {self.peek()!r}")
        return node

    def alternatives(self) -> _Node:
        start = self.at
        options = [self.branch()]
        while self.peek() == "|":
            self.at += 1
            options.append(self.branch())
        if len(options) == 1:
            return options[0]
        size = self.sized(sum(option.size for option in options), start)
        return _Choice(tuple(options), size)

    def branch(self) -> _Node:
        start = self.at
        pieces: list[_Node] = []
        size = 0
        while self.peek() not in ("", "|", ")"):
            pieces.append(self.piece())
            size = self.sized(size + pieces[-1].size, start)
        return _Sequence(tuple(pieces), max(1, size))

    def piece(self) -> _Node:
        start = self.at
        atom = self.atom()
        char = self.peek()
        if char in ("*", "+", "?"):
            self.at += 1
            low, high = {"*": (0, None), "+": (1, None), "?": (0, 1)}[char]
            return self.repeat(atom, low, high, start)
        if char == "{":
            self.at += 1
            low = self.count()
            high: int | None = low
            if self.peek() == ",":
                self.at += 1
                high = self.count() if self.peek() in _DIGITS else None
            if self.peek() != "}":
                raise self.fail("expected '}' to close the quantifier")
            self.at += 1
            if high is not None and high < low:
                raise self.fail("a quantifier's upper bound is below its lower bound")
            return self.repeat(atom, low, high, start)
        return atom

    def repeat(self, atom: _Node, low: int, high: int | None, start: int) -> _Node:
        size = self.sized(max(1, _copies(low, high)) * atom.size, start)
        return _Repeat(atom, low, high, size)

    def count(self) -> int:
        start = self.at
        while self.peek() in _DIGITS:
            self.at += 1
        if start == self.at:
            raise self.fail("expected a number in the quantifier")
        number = int(self.text[start : self.at])
        if number > MAX_REPEAT:
            raise IRegexpError(
                f"a quantifier's count is over the limit {MAX_REPEAT}", start
            )
        return number

    def atom(self) -> _Node:
        char = self.peek()
        if char == "(":
            if self.depth >= MAX_NESTING_DEPTH:
                raise self.fail(f"parentheses nest deeper than {MAX_NESTING_DEPTH}")
            self.depth += 1
            self.at += 1
            inner = self.alternatives()
            if self.peek() != ")":
                raise self.fail("expected ')'")
            self.at += 1
            self.depth -= 1
            return inner
        if char == "[":
            return self.class_expression()
        if char == ".":
            self.at += 1
            self.points.update((0x0A, 0x0B, 0x0D, 0x0E))
            return _Char(lambda c: c not in "\n\r")
        if char == "\\":
            return _Char(self.escape())
        if char == "" or not _is_normal(char):
            raise self.fail(
                "expected a character" if char == "" else f"unexpected {char!r}"
            )
        self.at += 1
        self.points.update((ord(char), ord(char) + 1))
        return _Char(lambda c, expected=char: c == expected)

    def escape(self) -> Predicate:
        """At a backslash: a single-character escape or a category escape."""
        self.at += 1
        char = self.peek()
        if char in ("p", "P"):
            negate = char == "P"
            self.at += 1
            if self.peek() != "{":
                raise self.fail("expected '{' after \\p or \\P")
            end = self.text.find("}", self.at)
            if end < 0:
                raise self.fail("unterminated \\p{...}")
            test = _category(self.text[self.at + 1 : end], self.at + 1)
            self.categories = True
            self.at = end + 1
            return (lambda c: not test(c)) if negate else test
        literal = self.single_escape()
        self.points.update((ord(literal), ord(literal) + 1))
        return lambda c: c == literal

    def single_escape(self) -> str:
        """The character of ``\\x`` where the backslash is consumed already."""
        char = self.peek()
        if char in _SINGLE_ESCAPES:
            self.at += 1
            return _SINGLE_ESCAPES[char]
        if char != "" and char in _ESCAPABLE:
            self.at += 1
            return char
        raise self.fail(
            "invalid escape" if char == "" else f"invalid escape '\\{char}'"
        )

    def class_expression(self) -> _Node:
        self.at += 1  # [
        negate = self.peek() == "^"
        if negate:
            self.at += 1
        tests: list[Predicate] = []
        ranges: list[tuple[str, str]] = []

        def one() -> None:
            """One CCE1: a range, a single character or a category escape."""
            if self.peek() == "\\" and self.text[self.at + 1 : self.at + 2] in (
                "p",
                "P",
            ):
                tests.append(self.escape())
                return
            low = self.class_char()
            if self.peek() == "-" and self.text[self.at + 1 : self.at + 2] != "]":
                self.at += 1
                high = self.class_char()
                if ord(high) < ord(low):
                    raise self.fail("a character range runs backwards")
                ranges.append((low, high))
            else:
                ranges.append((low, low))

        if self.peek() == "-":
            self.at += 1
            ranges.append(("-", "-"))
        else:
            one()
        while self.peek() != "]":
            if self.peek() == "":
                raise self.fail("unterminated character class")
            if self.peek() == "-":
                if self.text[self.at + 1 : self.at + 2] != "]":
                    raise self.fail("'-' in a character class must be escaped")
                self.at += 1
                ranges.append(("-", "-"))
                break
            one()
        if self.peek() != "]":
            raise self.fail("expected ']'")
        self.at += 1
        frozen = tuple(ranges)
        for low, high in frozen:
            self.points.update((ord(low), ord(high) + 1))

        def member(char: str) -> bool:
            return any(low <= char <= high for low, high in frozen) or any(
                test(char) for test in tests
            )

        if negate:
            return _Char(lambda char: not member(char))
        return _Char(member)

    def class_char(self) -> str:
        """RFC 9485 CCchar: not ``[``, ``\\``, ``]``, ``-`` or a surrogate, or a single escape."""
        char = self.peek()
        if char == "\\":
            self.at += 1
            return self.single_escape()
        if char == "" or char in "[]-" or ord(char) in _SURROGATES:
            raise self.fail(
                "expected a character" if char == "" else f"unexpected {char!r}"
            )
        self.at += 1
        return char


# Automaton -----------------------------------------------------------------------


class _Automaton:
    """A Thompson automaton. State `n` is a character test with its successor, or a
    split with two successors; `final` is the accepting state. The expanded size of the
    pattern bounds the number of states (at most twice the size, plus one) and the work
    to build them."""

    def __init__(self) -> None:
        self.tests: list[Predicate | None] = []
        self.next: list[tuple[int, ...]] = []
        self.final = self.add(None, ())

    def add(self, test: Predicate | None, successors: tuple[int, ...]) -> int:
        self.tests.append(test)
        self.next.append(successors)
        return len(self.tests) - 1

    def build(self, node: _Node, after: int) -> int:
        """The start state of `node` followed by state `after`."""
        match node:
            case _Char(test=test):
                return self.add(test, (after,))
            case _Sequence(items=items):
                for item in reversed(items):
                    after = self.build(item, after)
                return after
            case _Choice(options=options):
                return self.add(None, tuple(self.build(o, after) for o in options))
            case _Repeat(item=item, low=low, high=high):
                if high is None:
                    loop = self.add(None, ())
                    self.next[loop] = (self.build(item, loop), after)
                    start = loop
                else:
                    start = after
                    for _ in range(high - low):
                        start = self.add(None, (self.build(item, start), after))
                for _ in range(low):
                    start = self.build(item, start)
                return start
        raise AssertionError(node)


_DIRECT_GROUPS = 3
_CHUNK = 4096
_MAX_CACHED_CHARS = 20_000
_MAX_CACHED_STEPS = 50_000
_MAX_CACHED_CLASSES = 20_000
_KEPT = 1_024
"""What a pattern keeps of its caches between matches: a cache that a match grew past
this is emptied when the match ends, so the memory that many patterns hold is small."""


class IRegexp:
    """A checked I-Regexp. `fullmatch` tells whether it matches a whole string.

    The automaton is simulated on integers used as bit sets: bit `n` is state `n`. All
    states that read a character and have a given distance to a successor state are
    moved together by one shift, and a pattern repeats the same layout for each copy of a
    counted item, so a pattern has few distinct distances. The steps already taken are
    cached (a set of states and a character give the next set), which makes a text
    that revisits sets of states cost a dictionary lookup per character."""

    def __init__(self, pattern: str) -> None:
        if len(pattern) > MAX_PATTERN_LENGTH:
            raise IRegexpError("the pattern is too long", MAX_PATTERN_LENGTH)
        self.pattern = pattern
        parser = _Parser(pattern)
        tree = parser.parse()
        self._points = sorted(parser.points)
        self._categories = parser.categories
        automaton = self._automaton = _Automaton()
        start = automaton.build(tree, automaton.final)
        self._final = 1 << automaton.final
        self._initial = self._bits(self._closure((start,)))
        self._readers = [
            (state, test)
            for state, test in enumerate(automaton.tests)
            if test is not None
        ]
        self._group_edges(automaton)
        self._steps: dict[int, dict[str, int]] = {}
        self._cached_steps = 0
        self._classes: dict[object, int] = {}
        self._chars: dict[str, int] = {}

    @staticmethod
    def _bits(states: Iterable[int]) -> int:
        bits = 0
        for state in states:
            bits |= 1 << state
        return bits

    def _group_edges(self, automaton: _Automaton) -> None:
        """Group the edges between reading states so that few masks move all of them.

        An edge is moved either with all edges of the same distance (one shift of the
        sources) or with all edges to the same target (one test of the sources). Each
        edge takes whichever of the two serves more edges."""
        follow = [
            (state, self._closure(automaton.next[state])) for state, _ in self._readers
        ]
        by_distance: dict[int, int] = {}
        by_target: dict[int, int] = {}
        for state, targets in follow:
            for target in targets:
                distance = target - state
                by_distance[distance] = by_distance.get(distance, 0) + 1
                by_target[target] = by_target.get(target, 0) + 1
        shifts: dict[int, int] = {}
        joins: dict[int, int] = {}  # target -> bits of the sources
        for state, targets in follow:
            for target in targets:
                distance = target - state
                if by_distance[distance] >= by_target[target]:
                    shifts[distance] = shifts.get(distance, 0) | (1 << state)
                else:
                    joins[target] = joins.get(target, 0) | (1 << state)
        merged: dict[int, int] = {}  # bits of the sources -> bits of the targets
        for target, sources in joins.items():
            merged[sources] = merged.get(sources, 0) | (1 << target)
        self._left = [(mask, d) for d, mask in shifts.items() if d >= 0]
        self._right = [(mask, -d) for d, mask in shifts.items() if d < 0]
        self._joins = list(merged.items())

    def _closure(self, states: Iterable[int]) -> set[int]:
        """The states reachable without reading a character, reduced to the ones that
        read a character and the final state."""
        automaton = self._automaton
        seen: set[int] = set()
        stack = list(states)
        kept: set[int] = set()
        while stack:
            state = stack.pop()
            if state in seen:
                continue
            seen.add(state)
            if automaton.tests[state] is None and state != automaton.final:
                stack.extend(automaton.next[state])
            else:
                kept.add(state)
        return kept

    def _readable(self, char: str) -> int:
        """The states whose test accepts `char`, as bits; one answer per class of
        characters that no test of the pattern tells apart."""
        kind: object = (
            bisect_right(self._points, ord(char)),
            unicodedata.category(char) if self._categories else None,
        )
        bits = self._classes.get(kind)
        if bits is None:
            bits = self._bits(state for state, test in self._readers if test(char))
            if len(self._classes) >= _MAX_CACHED_CLASSES:
                self._classes.clear()
            self._classes[kind] = bits
        return bits

    def _advance(self, states: int, char: str) -> int:
        """The set of states after `states` has read `char`."""
        live = states & self._readable(char)
        following = 0
        for mask, distance in self._left:
            if found := live & mask:
                following |= found << distance
        for mask, distance in self._right:
            if found := live & mask:
                following |= found >> distance
        for sources, targets in self._joins:
            if live & sources:
                following |= targets
        return following

    def fullmatch(self, text: str) -> bool:
        """Whether the pattern matches all of `text`."""
        try:
            return self._fullmatch(text)
        finally:
            if self._cached_steps > _KEPT:
                self._steps.clear()
                self._cached_steps = 0
            if len(self._chars) > _KEPT:
                self._chars.clear()
            if len(self._classes) > _KEPT:
                self._classes.clear()

    def _fullmatch(self, text: str) -> bool:
        """`fullmatch` without the cleanup.

        Few distances: moving the set costs less than looking up the step, so it is
        moved directly. Otherwise the steps are looked up and, when the text keeps
        reaching sets that were not seen before (so the cache does not pay), moved
        directly for the rest of the text."""
        state = self._initial
        if len(self._left) + len(self._right) + len(self._joins) > _DIRECT_GROUPS:
            steps = self._steps
            for start in range(0, len(text), _CHUNK):
                missed = self._cached_steps
                for char in text[start : start + _CHUNK]:
                    row = steps.get(state)
                    if row is None:
                        row = steps[state] = {}
                    following = row.get(char)
                    if following is None:
                        following = row[char] = self._advance(state, char)
                        self._cached_steps += 1
                    if not following:
                        return False
                    state = following
                if self._cached_steps > _MAX_CACHED_STEPS:
                    steps.clear()
                    self._cached_steps = 0
                elif self._cached_steps - missed > _CHUNK // 2:
                    text = text[start + _CHUNK :]
                    break
            else:
                return bool(state & self._final)
        left, right, joins = self._left, self._right, self._joins
        chars = self._chars
        for char in text:
            live = chars.get(char)
            if live is None:
                live = self._remember(char)
            live &= state
            state = 0
            for mask, distance in left:
                if found := live & mask:
                    state |= found << distance
            for mask, distance in right:
                if found := live & mask:
                    state |= found >> distance
            for sources, targets in joins:
                if live & sources:
                    state |= targets
            if not state:
                return False
        return bool(state & self._final)

    def _remember(self, char: str) -> int:
        """`_readable` for `char`, kept for the next time (the memory is bounded)."""
        if len(self._chars) >= _MAX_CACHED_CHARS:
            self._chars.clear()
        bits = self._chars[char] = self._readable(char)
        return bits


@lru_cache(maxsize=128)
def compile_iregexp(pattern: str) -> IRegexp:
    """The checked pattern, cached. Raises `IRegexpError` if it is not an I-Regexp."""
    return IRegexp(pattern)
