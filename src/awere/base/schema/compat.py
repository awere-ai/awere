"""Schema compatibility between a sender and a receiver (spec S3 3.5)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from awere.base.schema.model import (
    EnumDef,
    Field,
    ListOf,
    MapOf,
    Named,
    ObjectDef,
    Primitive,
    Schema,
    SchemaType,
    SetOf,
    StructDef,
    UnionDef,
    Version,
    parse_version,
)


@dataclass(frozen=True)
class SchemaRef:
    """A schema identity: an id and a version `major.minor` (S3 3.2)."""

    id: str
    version: Version

    @classmethod
    def parse(cls, schema_id: str, version: str) -> SchemaRef:
        return cls(schema_id, parse_version(version))

    def __str__(self) -> str:
        return f"{self.id} {self.version}"


@dataclass(frozen=True)
class Incompatibility:
    """Why a connection is refused and what would fix it (S3 3.5 item 2)."""

    stopped: str
    why: str
    fix: str


def is_compatible(sender: SchemaRef, receiver: SchemaRef) -> bool:
    """Whether a sender (id, a.b) may feed a receiver (id, c.d).

    True if and only if the ids are equal, a = c and b <= d.
    """
    return (
        sender.id == receiver.id
        and sender.version.major == receiver.version.major
        and sender.version.minor <= receiver.version.minor
    )


def incompatibility(sender: SchemaRef, receiver: SchemaRef) -> Incompatibility | None:
    """None if compatible, else the stopped/why/fix of the refusal."""
    if is_compatible(sender, receiver):
        return None
    stopped = f"connection from {sender} to {receiver}"
    if sender.id != receiver.id:
        return Incompatibility(
            stopped,
            f"the schema ids differ ({sender.id} and {receiver.id})",
            f"use a port with schema {receiver.id}, or insert a converter component",
        )
    if sender.version.major != receiver.version.major:
        return Incompatibility(
            stopped,
            f"the major versions differ ({sender.version.major} and"
            f" {receiver.version.major}); different majors do not communicate",
            f"use {receiver.id} {sender.version.major}.x on the receiver, or insert a"
            " converter component",
        )
    return Incompatibility(
        stopped,
        f"the sender's minor version {sender.version.minor} exceeds the receiver's"
        f" {receiver.version.minor}, so it may send fields the receiver refuses",
        f"use {receiver.id} >= {sender.version} on the receiver, or"
        f" <= {receiver.version} on the sender",
    )


def minor_evolution_problem(older: Schema, newer: Schema) -> str | None:
    """Whether `newer` is a valid later minor version of `older`, document against
    document (spec/schema/README.md, Evolution check). It may add named
    definitions, optional fields, enum values and union variants. Root
    presence is fixed.

    Apply the same rules to existing definitions and to the root. Existing constraints
    (patterns as exact strings), defaults, optional flags and union discriminators
    stay fixed. Descriptions are ignored. Return None if `newer` qualifies, else the
    location and reason of the first difference.
    """
    for name, old in older.types.items():
        new = newer.types.get(name)
        if new is None:
            return f"/types/{name}: the type is missing"
        problem = _evolves(old, new, f"/types/{name}")
        if problem is not None:
            return problem
    if older.root is None:
        return None if newer.root is None else "/root: a root is added"
    if newer.root is None:
        return "/root: the root is missing"
    return _evolves(older.root, newer.root, "/root")


def _evolves(old: SchemaType, new: SchemaType, path: str) -> str | None:
    if type(old) is not type(new):
        return f"{path}: the type changes"
    match old, new:
        case Primitive(name=name, constraints=constraints), Primitive():
            if name != new.name:
                return f"{path}: the type changes from {name} to {new.name}"
            if constraints != new.constraints:
                return f"{path}: the constraints change"
        case Named(name=name), Named():
            if name != new.name:
                return f"{path}: the type changes from {name} to {new.name}"
        case ObjectDef(media_types=media_types), ObjectDef():
            if media_types != new.media_types:
                return f"{path}: the media types change"
        case EnumDef(values=values), EnumDef():
            missing = sorted(set(values) - set(new.values))
            if missing:
                return f"{path}: the values {', '.join(missing)} are removed"
        case (ListOf(), ListOf()) | (SetOf(), SetOf()) | (MapOf(), MapOf()):
            return _evolves_collection(old, new, path)
        case StructDef(fields=fields), StructDef():
            return _evolves_fields(fields, new.fields, f"{path}/fields")
        case UnionDef(), UnionDef():
            return _evolves_union(old, new, path)
    return None


def _evolves_collection(
    old: ListOf | SetOf | MapOf, new: ListOf | SetOf | MapOf, path: str
) -> str | None:
    if old.constraints != new.constraints:
        return f"{path}: the constraints change"
    return _evolves(old.of, new.of, f"{path}/of")


def _evolves_union(old: UnionDef, new: UnionDef, path: str) -> str | None:
    if old.by != new.by:
        return f"{path}/by: the member changes from {old.by} to {new.by}"
    problem = _evolves_fields(old.common, new.common, f"{path}/common")
    if problem is not None:
        return problem
    for tag, variant in old.variants.items():
        found = new.variants.get(tag)
        if found is None:
            return f"{path}/variants/{tag}: the variant is removed"
        problem = _evolves_fields(
            variant.fields, found.fields, f"{path}/variants/{tag}/fields"
        )
        if problem is not None:
            return problem
    return None


def _evolves_fields(
    old: Mapping[str, Field], new: Mapping[str, Field], path: str
) -> str | None:
    for name, field in old.items():
        found = new.get(name)
        if found is None:
            return f"{path}/{name}: the field is removed"
        if found.optional != field.optional:
            return f"{path}/{name}: optional changes"
        if not _same_value(found.default, field.default):
            return f"{path}/{name}: the default changes"
        problem = _evolves(field.type, found.type, f"{path}/{name}")
        if problem is not None:
            return problem
    for name, field in new.items():
        if name not in old and not field.optional:
            return f"{path}/{name}: a new field must be optional"
    return None


def _same_value(left: object, right: object) -> bool:
    """Whether two JSON values are the same value: of the same types all the way down
    (`1` is not `1.0`, `True` is not `1`) and, for numbers, written the same."""
    if type(left) is not type(right):
        return False
    if isinstance(left, dict) and isinstance(right, dict):
        return left.keys() == right.keys() and all(
            _same_value(item, right[key]) for key, item in left.items()
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _same_value(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, float):
        return repr(left) == repr(right)
    return left == right
