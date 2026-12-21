"""The mediator's small strict JSON reader (S9 9.8): pure code,
for a credential or substitution at a body position and for field rules.

UTF-8 only, RFC 8259 grammar, no repeated member names, no trailing bytes but
whitespace, bounded depth and size. Every string value is a `Text`, a `str` that also
holds the byte span of its token, quote to quote, so that the one string at a pointer
can be replaced and every other byte sent as it came.
"""

from __future__ import annotations

from collections.abc import Iterator

from awere.base.pointer import split, well_escaped

MAX_DEPTH = 64

type Value = None | bool | int | float | Text | list[Value] | dict[str, Value]


class Unreadable(ValueError):
    """Bytes the reader refuses."""


class Text(str):
    """A JSON string and the span of its token in the bytes read."""

    start: int
    end: int

    def __new__(cls, value: str, start: int, end: int) -> Text:
        item = super().__new__(cls, value)
        item.start = start
        item.end = end
        return item


_WHITESPACE = b" \t\r\n"
_ESCAPES = {
    ord('"'): '"',
    ord("\\"): "\\",
    ord("/"): "/",
    ord("b"): "\b",
    ord("f"): "\f",
    ord("n"): "\n",
    ord("r"): "\r",
    ord("t"): "\t",
}
_HEX = frozenset(b"0123456789abcdefABCDEF")


class _Reader:
    def __init__(self, data: bytes) -> None:
        self.data = data
        self.at = 0

    def skip(self) -> None:
        data = self.data
        while self.at < len(data) and data[self.at] in _WHITESPACE:
            self.at += 1

    def value(self, depth: int) -> Value:
        if depth > MAX_DEPTH:
            raise Unreadable("too deep")
        self.skip()
        if self.at >= len(self.data):
            raise Unreadable("a value is missing")
        lead = self.data[self.at]
        if lead == ord("{"):
            return self.object(depth)
        if lead == ord("["):
            return self.array(depth)
        if lead == ord('"'):
            return self.string()
        for word, meaning in ((b"true", True), (b"false", False), (b"null", None)):
            if self.data.startswith(word, self.at):
                self.at += len(word)
                return meaning
        return self.number()

    def object(self, depth: int) -> dict[str, Value]:
        self.at += 1
        result: dict[str, Value] = {}
        self.skip()
        if self.data[self.at : self.at + 1] == b"}":
            self.at += 1
            return result
        while True:
            self.skip()
            if self.data[self.at : self.at + 1] != b'"':
                raise Unreadable("a member name is expected")
            name = str(self.string())
            if name in result:
                raise Unreadable("a repeated member name")
            self.skip()
            if self.data[self.at : self.at + 1] != b":":
                raise Unreadable("':' is expected")
            self.at += 1
            result[name] = self.value(depth + 1)
            self.skip()
            mark = self.data[self.at : self.at + 1]
            self.at += 1
            if mark == b"}":
                return result
            if mark != b",":
                raise Unreadable("',' or '}' is expected")

    def array(self, depth: int) -> list[Value]:
        self.at += 1
        result: list[Value] = []
        self.skip()
        if self.data[self.at : self.at + 1] == b"]":
            self.at += 1
            return result
        while True:
            result.append(self.value(depth + 1))
            self.skip()
            mark = self.data[self.at : self.at + 1]
            self.at += 1
            if mark == b"]":
                return result
            if mark != b",":
                raise Unreadable("',' or ']' is expected")

    def string(self) -> Text:
        data = self.data
        start = self.at
        self.at += 1
        parts: list[str] = []
        run = self.at
        while True:
            if self.at >= len(data):
                raise Unreadable("an unterminated string")
            byte = data[self.at]
            if byte == ord('"'):
                parts.append(self._utf8(data[run : self.at]))
                self.at += 1
                return Text("".join(parts), start, self.at)
            if byte < 0x20:
                raise Unreadable("a control character in a string")
            if byte != ord("\\"):
                self.at += 1
                continue
            parts.append(self._utf8(data[run : self.at]))
            escape = data[self.at + 1 : self.at + 2]
            if not escape:
                raise Unreadable("an unterminated escape")
            if escape[0] in _ESCAPES:
                parts.append(_ESCAPES[escape[0]])
                self.at += 2
            elif escape == b"u":
                unit = self._unit(self.at + 2)
                self.at += 6
                if 0xD800 <= unit < 0xDC00:
                    if data[self.at : self.at + 2] != b"\\u":
                        raise Unreadable("a lone surrogate")
                    low = self._unit(self.at + 2)
                    if not 0xDC00 <= low < 0xE000:
                        raise Unreadable("a lone surrogate")
                    self.at += 6
                    unit = 0x10000 + ((unit - 0xD800) << 10) + (low - 0xDC00)
                elif 0xDC00 <= unit < 0xE000:
                    raise Unreadable("a lone surrogate")
                parts.append(chr(unit))
            else:
                raise Unreadable("an invalid escape")
            run = self.at

    def _unit(self, at: int) -> int:
        digits = self.data[at : at + 4]
        if len(digits) != 4 or any(c not in _HEX for c in digits):
            raise Unreadable("an invalid \\u escape")
        return int(digits, 16)

    @staticmethod
    def _utf8(part: bytes) -> str:
        try:
            return part.decode("utf-8")
        except UnicodeDecodeError as error:
            raise Unreadable("not UTF-8") from error

    def number(self) -> int | float:
        data = self.data
        start = self.at
        if data[self.at : self.at + 1] == b"-":
            self.at += 1
        digits = self._digits()
        if digits == 0 or (digits > 1 and data[self.at - digits] == ord("0")):
            raise Unreadable("an invalid number")
        fraction = False
        if data[self.at : self.at + 1] == b".":
            self.at += 1
            fraction = True
            if self._digits() == 0:
                raise Unreadable("an invalid number")
        if data[self.at : self.at + 1] in (b"e", b"E"):
            self.at += 1
            fraction = True
            if data[self.at : self.at + 1] in (b"+", b"-"):
                self.at += 1
            if self._digits() == 0:
                raise Unreadable("an invalid number")
        text = data[start : self.at].decode("ascii")
        if not fraction and digits > 4300:
            raise Unreadable("integer exceeds the digit bound")
        return float(text) if fraction else int(text)

    def _digits(self) -> int:
        start = self.at
        while self.at < len(self.data) and 0x30 <= self.data[self.at] <= 0x39:
            self.at += 1
        return self.at - start


def read(data: bytes, max_size: int) -> Value:
    """The JSON value of `data`.

    Raises:
        Unreadable: `data` is not one JSON value within the reader's bounds.
    """
    if len(data) > max_size:
        raise Unreadable("too large")
    reader = _Reader(data)
    try:
        value = reader.value(0)
    except Unreadable:
        raise
    except IndexError as error:
        raise Unreadable("truncated") from error
    except (ValueError, RecursionError) as error:
        raise Unreadable("invalid or overlong JSON value") from error
    reader.skip()
    if reader.at != len(data):
        raise Unreadable("trailing bytes")
    return value


def pointer_tokens(pointer: str) -> list[str]:
    """The reference tokens of an RFC 6901 pointer, with escapes decoded.

    Raises:
        ValueError: not a pointer: neither empty nor beginning with `/`, or a token
            with a `~` not followed by `0` or `1`, read left to right (`~~01` is none).
    """
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise ValueError(f"{pointer!r} is not a JSON pointer")
    for token in pointer[1:].split("/"):
        if not well_escaped(token):
            raise ValueError(f"{pointer!r} has an invalid escape")
    return split(pointer)


def resolve(value: Value, pointer: str, *, wildcard: bool = False) -> Iterator[Value]:
    """The values at `pointer`; with `wildcard`, `*` stands for every array index. A
    path that does not exist gives nothing."""
    yield from _walk(value, pointer_tokens(pointer), wildcard)


def array_index(token: str, length: int) -> int | None:
    """Resolve an RFC 6901 array token without parsing unbounded integers."""
    if (
        not (token.isascii() and token.isdecimal())
        or token.startswith("0")
        and token != "0"
    ):
        return None
    if len(token) > len(str(length)):
        return None
    index = int(token)
    return index if index < length else None


def _walk(value: Value, tokens: list[str], wildcard: bool) -> Iterator[Value]:
    if not tokens:
        yield value
        return
    token, rest = tokens[0], tokens[1:]
    if isinstance(value, dict):
        if token in value:
            yield from _walk(value[token], rest, wildcard)
    elif isinstance(value, list):
        if wildcard and token == "*":
            for item in value:
                yield from _walk(item, rest, wildcard)
        elif (index := array_index(token, len(value))) is not None:
            yield from _walk(value[index], rest, wildcard)


def escape(value: str) -> str:
    """`value` as a JSON string token, quotes included; non-ASCII stays as it is."""
    out = ['"']
    for char in value:
        code = ord(char)
        if char == '"':
            out.append('\\"')
        elif char == "\\":
            out.append("\\\\")
        elif code < 0x20:
            out.append(f"\\u{code:04x}")
        else:
            out.append(char)
    out.append('"')
    return "".join(out)
