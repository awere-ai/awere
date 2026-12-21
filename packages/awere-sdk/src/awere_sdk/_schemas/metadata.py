"""What a schema declaration leaves behind: the `Annotated` metadata of a type position
and the record of a schema class, which the export and the conversion read.
"""

from __future__ import annotations

import dataclasses
import threading
from dataclasses import dataclass
from typing import Any, Literal

from awere_sdk._errors import SchemaPythonError

FLOAT_EXACT = 1 << 53
"""The largest integer that a float default or bound keeps exactly."""


@dataclass(frozen=True)
class Min:
    """`min`: the inclusive lower bound of an `int`, `float` or `number`."""

    value: int | float


@dataclass(frozen=True)
class Max:
    """`max`: the inclusive upper bound of an `int`, `float` or `number`."""

    value: int | float


@dataclass(frozen=True)
class MinLength:
    """`min_length`: of a string (code points) or a collection (elements)."""

    value: int


@dataclass(frozen=True)
class MaxLength:
    """`max_length`: of a string (code points) or a collection (elements)."""

    value: int


@dataclass(frozen=True)
class Pattern:
    """`pattern`: an I-Regexp (RFC 9485) that matches the whole string."""

    regex: str


class MediaTypes:
    """`media_types` of an object: `Annotated[sdk.Object, sdk.MediaTypes("image/png")]`."""

    __slots__ = ("types",)

    def __init__(self, first: str, /, *more: str) -> None:
        self.types: tuple[str, ...] = (first, *more)

    def __eq__(self, other: object) -> bool:
        return isinstance(other, MediaTypes) and other.types == self.types

    def __hash__(self) -> int:
        return hash(self.types)

    def __repr__(self) -> str:
        return f"MediaTypes({', '.join(map(repr, self.types))})"


@dataclass(frozen=True)
class Doc:
    """A description attached to a schema type position.

    Use it in `Annotated` for a collection element, a named type alias or an
    alias root. Use `field(doc=...)` for a field description.
    """

    text: str


@dataclass(frozen=True)
class Name:
    """The schema name of a `type` alias that Python cannot spell (`None`)."""

    text: str


MISSING: Any = dataclasses.MISSING


CLASS_INFO = "__awere_class__"
trusted = threading.local()
"""Set while the SDK builds instances of values that it validated already."""
defined_variants = [0]
"""How many union variants were defined: the models built from classes record it, and
one built before a later variant is built again (a union gains every variant)."""


@dataclass
class ClassInfo:
    kind: Literal["struct", "union", "variant"]
    name: str
    inline: bool
    doc: str | None
    by: str | None = None
    tag: str | None = None
    union: type | None = None
    variants: dict[str, type] = dataclasses.field(default_factory=dict)
    attr_of: dict[str, str] = dataclasses.field(default_factory=dict)
    """The attribute of each field, by its wire name."""
    own: tuple[str, ...] = ()
    """The attributes of the class's own fields (a variant's, without the common)."""
    hints: dict[str, Any] | None = None
    check: Any = None
    """The `Model` that checks instances of the class on their own (`self_model`)."""
    check_variants: int = -1


def class_info(cls: type) -> ClassInfo:
    info = cls.__dict__.get(CLASS_INFO)
    if info is None:
        raise SchemaPythonError(f"{qualified(cls)} is not a schema class")
    return info


def qualified(item: object) -> str:
    module = getattr(item, "__module__", None)
    name = getattr(item, "__qualname__", None) or getattr(item, "__name__", repr(item))
    return f"{module}.{name}" if module else str(name)


class SchemaClass:
    """What `Struct` and `Union` have in common, for the code that tells a schema class
    from another type without depending on the two."""

    __slots__ = ()


def variant_info(value: object) -> ClassInfo | None:
    found = type(value).__dict__.get(CLASS_INFO)
    return found if isinstance(found, ClassInfo) and found.kind == "variant" else None
