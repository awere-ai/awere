"""Plain values of the SDK's public API: objects, durations and file references."""

from __future__ import annotations

import copy
import enum
import hashlib
import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import Any, Final, cast

from awere_sdk._duration import DurationError, parse_duration
from awere_sdk._errors import AuthorError
from awere_sdk.canonical import JsonValue, canonical_bytes, parse_json_bytes


def canonical_value(value: object) -> JsonValue:
    """The canonical form of a JSON value: the same value with its map keys in
    canonical order (and lists for arrays), as a host delivers it. A configuration is
    such a value, and its maps are unordered, so every configuration enters the engine
    through this form: the digest of a configuration, what a task reads through
    `self.config` and what the log records then agree."""
    return cast(JsonValue, parse_json_bytes(canonical_bytes(value)))


type Duration = int | Fraction | str | float
"""A duration in logical seconds.

Text uses `"n"` or `"n/d"` notation. A float is read as its shortest decimal text.
"""


class Absent(enum.Enum):
    """The type of `sdk.ABSENT`, the value of an optional `any` field left out.

    In an `any` field `None` is JSON `null`, so absence has its own spelling:
    `x: sdk.JsonValue | sdk.Absent = sdk.ABSENT`."""

    ABSENT = "ABSENT"

    def __repr__(self) -> str:
        return "sdk.ABSENT"


ABSENT: Final = Absent.ABSENT
"""An optional `any` field without a value (its default; `None` is JSON `null`)."""


@dataclass(frozen=True)
class Object:
    """An object: bytes with a media type, sent by reference (S5 5.10).

    A schema declares where objects go and their media types
    (`Annotated[sdk.Object, sdk.MediaTypes("image/png")]`); the framework refuses an
    object anywhere else.
    """

    data: bytes
    media_type: str = "application/octet-stream"

    def __post_init__(self) -> None:
        if not isinstance(self.data, bytes | bytearray | memoryview):
            raise AuthorError(
                f"sdk.Object needs bytes, not {type(self.data).__name__}; encode text"
                ' first, for example sdk.Object(text.encode(), "text/plain")'
            )

    @property
    def digest(self) -> str:
        """The SHA-256 digest of the bytes, prefixed with `sha256:`."""
        return "sha256:" + hashlib.sha256(self.data).hexdigest()


type Value = (
    None | bool | int | float | str | Object | Sequence[Value] | Mapping[str, Value]
)
"""An evidence record: a JSON value with `Object`s anywhere in it."""


def _absolute(path: str | os.PathLike[str], what: str) -> Path:
    value = Path(os.fspath(path))
    if not value.is_absolute():
        raise AuthorError(
            f"{what}({str(value)!r}) needs an absolute path, for example "
            f"{what}(ctx.scratch / 'name')"
        )
    return value


class _TreeReference:
    """A reference in component state to a file or directory of the component."""

    __slots__ = ("path",)

    def __init__(self, path: str | os.PathLike[str], /) -> None:
        object.__setattr__(self, "path", _absolute(path, type(self).__name__))

    path: Path

    def __setattr__(self, name: str, value: object) -> None:
        raise AttributeError(f"{type(self).__name__} is immutable")

    def __eq__(self, other: object) -> bool:
        return type(other) is type(self) and other.path == self.path  # type: ignore[attr-defined]

    def __hash__(self) -> int:
        return hash((type(self).__name__, self.path))

    def __repr__(self) -> str:
        return f"{type(self).__name__}({str(self.path)!r})"


class FileState(_TreeReference):
    """A regular file of the component, kept in its state by reference.

    Put it in the state (`self.state`). A snapshot reads the file's content and
    executable bit when it is captured; a restore writes the file back before the
    component's `restore` runs, and the state holds again a `FileState` for the same
    path. The path is absolute and lies inside a directory that the framework gives
    the component (`ctx.scratch`, a data mount below it, or a `ctx.workspace`
    directory); the snapshot records it relative to that directory, because the
    directories move from one attempt to the next. The content never has to fit in
    memory. A file at a data mount is overwritten by the restore (the mount holds
    its fresh initial content then).

    Args:
        path: Absolute path inside a directory available for snapshot capture.

    Raises:
        AuthorError: If the path is relative.
    """

    __slots__ = ()


class DirectoryState(_TreeReference):
    """A directory tree of the component, kept in its state by reference.

    It works as `FileState` does, for a directory with everything below it: regular
    files (content and executable bit), directories, symbolic links (their text, never
    followed) and FIFOs (their mode). A socket or a device is refused, and so is a link
    that resolves outside the directory (the no-sandbox rule), at capture and at
    restore. A restore writes the tree into a
    directory that does not exist yet or is empty; a directory at or below a data
    mount is emptied first (the mount holds its fresh initial content then).

    Args:
        path: Absolute path inside a directory available for snapshot capture.

    Raises:
        AuthorError: If the path is relative.
    """

    __slots__ = ()


# Values on the wire and durations --------------------------------------------


def split_objects(
    value: object, what: str
) -> tuple[JsonValue, list[tuple[str, Object]]]:
    """A value with `Object`s anywhere, as the portable value with each `Object`
    replaced by its reference, and the objects with their JSON pointers in pointer
    order (S5 5.7.2). A value that is one `Object` has the pointer ``""``.

    Raises:
        AuthorError: The value is not plain data apart from its `Object`s.
    """
    found: list[tuple[str, Object]] = []
    # Pass the accumulator to the walker so its lifetime follows the caller's.
    plain = _split_object_items(value, "", what, found)
    try:
        canonical_bytes(plain)
    except (TypeError, ValueError) as error:
        raise AuthorError(
            f"{what} is not a portable JSON value ({error}); send binary data as an "
            "sdk.Object"
        ) from None
    return cast(JsonValue, plain), sorted(found, key=lambda pair: pair[0])


def _split_object_items(
    item: object, path: str, what: str, found: list[tuple[str, Object]]
) -> object:
    if isinstance(item, Object):
        found.append((path, item))
        return {
            "digest": item.digest,
            "media_type": item.media_type,
            "size": len(item.data),
        }
    if isinstance(item, Mapping):
        result: dict[object, object] = {}
        for key, member in item.items():
            if not isinstance(key, str):
                raise AuthorError(
                    f"{what} has the key {key!r} at {path or '/'}; map keys are text"
                )
            token = key.replace("~", "~0").replace("/", "~1")  # RFC 6901
            result[key] = _split_object_items(member, f"{path}/{token}", what, found)
        return result
    if isinstance(item, (list, tuple)):
        return [
            _split_object_items(member, f"{path}/{index}", what, found)
            for index, member in enumerate(item)
        ]
    return item


def place_objects(value: object, objects: Sequence[tuple[str, Object]]) -> object:
    """`value` (not changed) with each `Object` put back at its JSON pointer."""
    result = copy.deepcopy(value)
    for at, item in objects:
        if at == "":
            return item
        *parents, last = [
            token.replace("~1", "/").replace("~0", "~") for token in at[1:].split("/")
        ]
        node: Any = result
        for token in parents:
            node = node[int(token)] if isinstance(node, list) else node[token]
        if isinstance(node, list):
            node[int(last)] = item
        else:
            node[last] = item
    return result


def seconds(value: Duration) -> Fraction:
    """An author's duration as exact seconds."""
    try:
        if isinstance(value, bool):
            raise TypeError("a duration is a number of seconds")
        if isinstance(value, str):
            return parse_duration(value)
        if isinstance(value, float):
            result = Fraction(repr(value))
        else:
            result = Fraction(value)
    except (ValueError, TypeError, DurationError, ArithmeticError) as error:
        raise AuthorError(f"bad duration {value!r}: {error}") from None
    if result < 0:
        raise AuthorError(f"a duration is not negative: {value!r}")
    return result
