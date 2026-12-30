"""Strict reading of declaration documents (spec S0 0.6, S1 1.6).

Manifests, run specs and locks are canonical-JSON documents. The readers here refuse
unknown members, wrong types and out-of-range values with the path of the problem.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from fractions import Fraction

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.digest import is_digest
from awere.base.duration import DurationError, parse_duration
from awere.base.pointer import escape, well_escaped
from awere.base.versions import version_error

NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*", re.ASCII)
"""An instance, port or slot name. It has no dot, so `instance.port` splits cleanly."""
ANNOTATION_LIMIT = 64 * 1024
"""Largest canonical encoding of the annotations of one document, in bytes."""

_NAMESPACE = re.compile(r"[a-z0-9][a-z0-9.-]*", re.ASCII)
_ANNOTATION_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]*", re.ASCII)
_METADATA_TEXT = ("description", "license", "citation", "source")
_METADATA_LISTS = ("authors", "keywords", "categories")


class DeclarationError(ValueError):
    """A declaration document breaks its format; `path` locates the problem."""

    fix: str

    def __init__(self, pointer: str, reason: str) -> None:
        super().__init__(f"{pointer or '/'}: {reason}")
        self.pointer = pointer
        self.reason = reason


def join(path: str, *keys: str | int) -> str:
    """Append raw member names or element indices to a JSON pointer."""
    return path + "".join("/" + escape(str(key)) for key in keys)


def members(
    value: object,
    path: str,
    required: Collection[str] = (),
    optional: Collection[str] = (),
) -> dict[str, JsonValue]:
    """Check that `value` is an object with the given members and no others."""
    if not isinstance(value, dict):
        raise DeclarationError(path, "expected an object")
    allowed = set(required) | set(optional)
    for key in sorted(value):
        if key not in allowed:
            error = DeclarationError(join(path, key), "unknown member")
            error.fix = (
                "correct the member named by the pointer. Accepted members: "
                + (", ".join(sorted(allowed)) or "none")
            )
            raise error
    for key in sorted(required):
        if key not in value:
            raise DeclarationError(join(path, key), "missing required member")
    return value


def mapping(value: object, path: str) -> dict[str, JsonValue]:
    """An object whose members are free (a map keyed by names chosen by the author)."""
    if not isinstance(value, dict):
        raise DeclarationError(path, "expected an object")
    return value


def text(value: object, path: str) -> str:
    """A nonempty string."""
    if not isinstance(value, str) or not value:
        raise DeclarationError(path, "expected a nonempty string")
    return value


def name(value: object, path: str) -> str:
    """A name: ASCII letters, digits, `_` and `-`, starting with a letter."""
    if not isinstance(value, str) or NAME.fullmatch(value) is None:
        raise DeclarationError(
            path, "expected a name of ASCII letters, digits, '_' and '-'"
        )
    return value


def digest(value: object, path: str) -> str:
    """A `sha256:` digest in lowercase hex."""
    if not isinstance(value, str) or not is_digest(value):
        raise DeclarationError(path, "expected 'sha256:' and 64 lowercase hex digits")
    return value


def boolean(value: object, path: str) -> bool:
    if not isinstance(value, bool):
        raise DeclarationError(path, "expected true or false")
    return value


def integer(
    value: object, path: str, *, minimum: int | None = None, maximum: int | None = None
) -> int:
    """An integer (not a boolean or a float) within the optional bounds."""
    if not isinstance(value, int) or isinstance(value, bool):
        raise DeclarationError(path, "expected an integer")
    if minimum is not None and value < minimum:
        raise DeclarationError(path, f"expected an integer of at least {minimum}")
    if maximum is not None and value > maximum:
        raise DeclarationError(path, f"expected an integer of at most {maximum}")
    return value


def choice(value: object, path: str, options: Collection[str]) -> str:
    """One of a fixed set of strings."""
    if not isinstance(value, str) or value not in options:
        raise DeclarationError(path, f"expected one of {', '.join(sorted(options))}")
    return value


def sequence(value: object, path: str) -> list[JsonValue]:
    if not isinstance(value, list):
        raise DeclarationError(path, "expected an array")
    return value


def names(value: object, path: str, *, ordered: bool = False) -> tuple[str, ...]:
    """An array of distinct names; sorted when `ordered` is false."""
    result = tuple(
        name(item, join(path, index))
        for index, item in enumerate(sequence(value, path))
    )
    if len(set(result)) != len(result):
        raise DeclarationError(path, "names repeat")
    return result if ordered else tuple(sorted(result))


_POINTER = re.compile(r"(/[^/]*)+")


def pointer(value: object, path: str) -> str:
    """A JSON pointer such as `/name` (RFC 6901), never the empty root pointer."""
    if not isinstance(value, str) or _POINTER.fullmatch(value) is None:
        raise DeclarationError(path, "expected a JSON pointer such as '/name'")
    return value


def body_pointer(value: object, path: str) -> str:
    """A JSON pointer into a JSON body (S9 9.8): `pointer`, and every `~` of a token,
    read left to right, followed by `0` or `1` (RFC 6901)."""
    found = pointer(value, path)
    if not all(map(well_escaped, found[1:].split("/"))):
        raise DeclarationError(path, "expected a JSON pointer such as '/name'")
    return found


def ascending[T: (str, Fraction)](items: Sequence[T], path: str, what: str) -> None:
    """Refuse a list that is not strictly ascending. A lock holds the lists that the
    run spec reader sorts already sorted and without repeats."""
    if any(left >= right for left, right in zip(items, items[1:], strict=False)):
        raise DeclarationError(path, f"{what} are written ascending, without repeats")


def duration(value: object, path: str) -> Fraction:
    """A logical duration written as text `n` or `n/d` (S4 4.2)."""
    if not isinstance(value, str):
        raise DeclarationError(path, "a duration is written as text 'n' or 'n/d'")
    try:
        return parse_duration(value)
    except DurationError as error:
        raise DeclarationError(path, str(error)) from None


def read_format(
    document: object, path: str, format_id: str, version: int
) -> dict[str, JsonValue]:
    """Check the `format` and `version` members of a document (S0 0.4 item 6).

    The reader supports only `version`."""
    if not isinstance(document, dict):
        raise DeclarationError(path, "expected an object")
    found = document.get("format")
    if found != format_id:
        raise DeclarationError(
            join(path, "format"), f"not an {format_id} document (found {found!r})"
        )
    if "version" not in document:
        raise DeclarationError(join(path, "version"), "missing required member")
    found_version = document["version"]
    if (
        not isinstance(found_version, int)
        or isinstance(found_version, bool)
        or found_version != version
    ):
        raise version_error(
            format_id,
            found_version,
            lambda message: DeclarationError(join(path, "version"), message),
        )
    return document


RESOURCE_MINIMUMS = {"cpu": 1, "gpu": 0, "memory_mib": 1}


def read_resources(value: object, path: str) -> dict[str, int]:
    """The supplied members of launch.resources (S6A), before defaults."""
    resources = members(value, path, optional=RESOURCE_MINIMUMS)
    return {
        key: integer(resources[key], join(path, key), minimum=minimum)
        for key, minimum in RESOURCE_MINIMUMS.items()
        if key in resources
    }


def read_metadata(value: object, path: str) -> dict[str, JsonValue]:
    """Descriptive metadata: validated for form, never used at run time (S0 0.6)."""
    body = members(value, path, optional=(*_METADATA_TEXT, *_METADATA_LISTS))
    result: dict[str, JsonValue] = {}
    for key in _METADATA_TEXT:
        if key in body:
            result[key] = text(body[key], join(path, key))
    for key in _METADATA_LISTS:
        if key in body:
            items = sequence(body[key], join(path, key))
            result[key] = [
                text(item, join(join(path, key), index))
                for index, item in enumerate(items)
            ]
    return result


def read_annotations(value: object, path: str) -> dict[str, JsonValue]:
    """Annotations: `namespace/name` keys, the `awere` namespace refused, size limited.

    Values are preserved exactly; nothing here interprets them (S0 0.6).
    """
    if not isinstance(value, dict):
        raise DeclarationError(path, "expected an object")
    for key in value:
        namespace, slash, rest = key.partition("/")
        where = join(path, key)
        if (
            not slash
            or _NAMESPACE.fullmatch(namespace) is None
            or _ANNOTATION_NAME.fullmatch(rest) is None
        ):
            raise DeclarationError(where, "an annotation key is 'namespace/name'")
        if namespace == "awere" or namespace.startswith("awere."):
            raise DeclarationError(where, "the 'awere' namespace is reserved")
    try:
        size = len(canonical_bytes(value))
    except ValueError as error:
        raise DeclarationError(path, f"not a portable value: {error}") from None
    if size > ANNOTATION_LIMIT:
        raise DeclarationError(
            path, f"annotations are {size} bytes; the limit is {ANNOTATION_LIMIT}"
        )
    return dict(value)


def read_extensions(
    body: Mapping[str, JsonValue], path: str
) -> tuple[dict[str, JsonValue], dict[str, JsonValue]]:
    """The optional `metadata` and `annotations` members of a document."""
    metadata = (
        read_metadata(body["metadata"], join(path, "metadata"))
        if "metadata" in body
        else {}
    )
    annotations = (
        read_annotations(body["annotations"], join(path, "annotations"))
        if "annotations" in body
        else {}
    )
    return metadata, annotations


def extension_members(
    metadata: Mapping[str, JsonValue], annotations: Mapping[str, JsonValue]
) -> dict[str, JsonValue]:
    """The `metadata` and `annotations` members to write, omitted when empty."""
    result: dict[str, JsonValue] = {}
    if metadata:
        result["metadata"] = dict(metadata)
    if annotations:
        result["annotations"] = dict(annotations)
    return result


def endpoint(value: object, path: str) -> tuple[str, str]:
    """An `instance.port` endpoint."""
    if not isinstance(value, str) or value.count(".") != 1:
        raise DeclarationError(path, "expected an endpoint 'instance.port'")
    instance, port = value.split(".")
    return name(instance, path), name(port, path)


def unique[T](items: Sequence[T], path: str, what: str) -> None:
    if len(set(items)) != len(items):
        raise DeclarationError(path, f"{what} repeat")
