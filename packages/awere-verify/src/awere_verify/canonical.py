"""S1: portable values, the canonical encoding awere-json-1, strict decoding and
digests.

Values are Python None, bool, int, float, str, list and dict. Equality of values is the
equality of their canonical bytes (S1 1.3), never Python's ``==``."""

import hashlib
import json
import math
import re

INT_MIN, INT_MAX = -(2**63), 2**64 - 1
_SURROGATE = re.compile("[\ud800-\udfff]")


class DecodeError(ValueError):
    """Bytes that are not a portable value in awere-json-1 (S1 1.6). ``reason`` names
    why.
    """

    def __init__(self, reason, message=""):
        super().__init__(f"{reason}: {message}" if message else reason)
        self.reason = reason


def _string(text):
    """A string as S1 1.4 writes it: the short escapes, u00XX escapes below
    U+0020, which are those of ``json.dumps`` without ASCII escapes."""
    if _SURROGATE.search(text):
        raise ValueError("surrogate code point in a string")
    return json.dumps(text, ensure_ascii=False)


def _encode(value, out):
    """Append the awere-json-1 text of a value (S1 1.4, 1.5)."""
    if value is None:
        out.append("null")
    elif value is True or value is False:
        out.append("true" if value else "false")
    elif type(value) is int:
        if not INT_MIN <= value <= INT_MAX:
            raise ValueError("integer outside the portable range")
        out.append(str(value))
    elif type(value) is float:
        if not math.isfinite(value):
            raise ValueError("non-finite float")
        # CPython's repr implements the float layout in S1 1.5.
        out.append(repr(value))
    elif type(value) is str:
        out.append(_string(value))
    elif type(value) is list:
        out.append("[")
        for i, item in enumerate(value):
            if i:
                out.append(",")
            _encode(item, out)
        out.append("]")
    elif type(value) is dict:
        out.append("{")
        for i, key in enumerate(sorted(value)):  # str order is code-point order
            if type(key) is not str:
                raise ValueError("map key is not a string")
            if i:
                out.append(",")
            out.append(_string(key))
            out.append(":")
            _encode(value[key], out)
        out.append("}")
    else:
        raise ValueError(f"not a portable value: {type(value).__name__}")


def encode(value):
    """The canonical awere-json-1 bytes of a portable value (S1 1.4, 1.5)."""
    out = []
    _encode(value, out)
    return "".join(out).encode("utf-8")


def digest_bytes(data):
    """The S1 1.7 digest text of exact bytes."""
    return "sha256:" + hashlib.sha256(data).hexdigest()


def digest(value):
    """The digest of a value: SHA-256 over its canonical bytes (S1 1.7)."""
    return digest_bytes(encode(value))


def same(left, right):
    """Value equality of S1 1.3."""
    return encode(left) == encode(right)


def _int(literal):
    """An integer literal within the portable range (S1 1.1, 1.6)."""
    if len(literal) > 21:
        raise DecodeError("integer-range", literal[:40])
    value = int(literal)
    if not INT_MIN <= value <= INT_MAX:
        raise DecodeError("integer-range", literal[:40])
    return value


def _float(literal):
    """A float literal that does not overflow to an infinity (S1 1.6)."""
    value = float(literal)
    if not math.isfinite(value):
        raise DecodeError("float-overflow", literal[:40])
    return value


def _constant(name):
    """NaN and the infinities are refused (S1 1.6)."""
    raise DecodeError("nonfinite-token", name)


def _pairs(pairs):
    """A map without duplicate keys (S1 1.6)."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise DecodeError("duplicate-key", key[:40])
        result[key] = value
    return result


def _no_surrogates(value):
    """No surrogate code point in any string (S1 1.1, 1.6)."""
    stack = [value]
    while stack:
        item = stack.pop()
        if type(item) is str:
            if _SURROGATE.search(item):
                raise DecodeError("surrogate")
        elif type(item) is list:
            stack.extend(item)
        elif type(item) is dict:
            stack.extend(item)
            stack.extend(item.values())


def decode(data):
    """Strict decoding of awere-json-1 bytes (S1 1.6); raises DecodeError."""
    try:
        text = bytes(data).decode("utf-8")
    except UnicodeDecodeError as error:
        # The UTF-8 form of a surrogate (ED A0..BF xx) is not valid UTF-8 either.
        bad = bytes(data)[error.start : error.start + 2]
        raise DecodeError(
            "surrogate" if bad[:1] == b"\xed" and bad[1:] >= b"\xa0" else "utf-8"
        ) from None
    if text.startswith("﻿"):
        raise DecodeError("syntax", "byte order mark")
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs,
            parse_int=_int,
            parse_float=_float,
            parse_constant=_constant,
        )
    except DecodeError:
        raise
    except (ValueError, RecursionError) as error:
        raise DecodeError("syntax", str(error)[:80]) from None
    _no_surrogates(value)
    return value


def decode_canonical(data):
    """Decode and require the canonical check of S1 1.6 to pass."""
    value = decode(data)
    if encode(value) != bytes(data):
        raise DecodeError("noncanonical")
    return value
