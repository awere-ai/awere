"""The routing facts of the message catalogue, read from the schema (5.5.2, 5.7).

The schema format has no member for who may send a kind, which `instance` it
carries, whether it answers another message and which feature it needs. The schema
file states them in a bracketed prefix of the description of each variant, for
example ``[from=host scope=instance re=required answers=advance]``, and of each
feature-gated field, ``[feature=wake_on]``. This module reads those prefixes from
the schema document, so the file stays the single source.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass

from awere.base.schema.model import (
    ListOf,
    MapOf,
    Named,
    Schema,
    SchemaType,
    StructDef,
    UnionDef,
)

_TAG = re.compile(r"\[([a-z_]+=[^\s\]]*(?: [a-z_]+=[^\s\]]*)*)\]")
_SENDERS = frozenset({"host", "framework", "both"})
_SCOPES = frozenset({"instance", "connection", "either"})
_RE_POLICIES = frozenset({"none", "required", "optional"})


@dataclass(frozen=True)
class KindInfo:
    """Routing of one message kind."""

    kind: str
    sender: str
    """`host`, `framework` or `both`."""
    scope: str
    """`instance` (envelope instance names it), `connection` (empty) or `either`."""
    re: str
    """`none`, `required` or `optional`."""
    answers: frozenset[str]
    """The kinds that this kind may answer."""
    feature: str | None

    def sent_by(self, role: str) -> bool:
        """Whether `role` (`host` or `framework`) may send this kind."""
        return self.sender in (role, "both")


def parse_tag(description: str) -> dict[str, str]:
    """The attributes of a leading ``[k=v k=v]`` prefix; empty if there is none."""
    found = _TAG.match(description)
    if found is None:
        return {}
    return dict(item.split("=", 1) for item in found.group(1).split(" "))


@dataclass(frozen=True)
class Catalogue:
    """Message kinds and gated fields of one schema."""

    schema: Schema
    kinds: Mapping[str, KindInfo]
    gated: Mapping[str, Mapping[str, str]]
    """Type name -> field name -> feature, for feature-gated fields."""


def _descriptions(schema: Schema) -> Mapping[str, object]:
    document = schema.document
    assert isinstance(document, dict)
    types = document["types"]
    assert isinstance(types, dict)
    return types


def build_catalogue(schema: Schema) -> Catalogue:
    """Read the routing prefixes of `schema` and check that they are complete."""
    root = schema.root
    assert isinstance(root, Named)
    union = schema.types[root.name]
    assert isinstance(union, UnionDef)
    raw = _descriptions(schema)[root.name]
    assert isinstance(raw, dict)
    kinds: dict[str, KindInfo] = {}
    for kind in union.variants:
        description = raw["variants"][kind].get("description", "")
        tag = parse_tag(description)
        sender, scope, re_policy = tag.get("from"), tag.get("scope"), tag.get("re")
        if (
            sender not in _SENDERS
            or scope not in _SCOPES
            or re_policy not in _RE_POLICIES
        ):
            raise ValueError(f"message kind {kind!r} lacks routing attributes")
        answers = (
            frozenset(tag["answers"].split("|")) if "answers" in tag else frozenset()
        )
        if bool(answers) and re_policy == "none":
            raise ValueError(f"message kind {kind!r} answers but forbids re")
        kinds[kind] = KindInfo(
            kind, sender, scope, re_policy, answers, tag.get("feature")
        )
    for info in kinds.values():
        if not info.answers <= kinds.keys():
            raise ValueError(f"message kind {info.kind!r} answers an unknown kind")
    gated: dict[str, dict[str, str]] = {}
    for name, definition in _descriptions(schema).items():
        if not isinstance(definition, dict) or not isinstance(
            definition.get("fields"), dict
        ):
            continue
        for field, spec in definition["fields"].items():
            feature = parse_tag(spec.get("description", "")).get("feature")
            if feature is not None:
                gated.setdefault(name, {})[field] = feature
    return Catalogue(schema, kinds, gated)


def used_features(catalogue: Catalogue, value: object, type_name: str) -> set[str]:
    """The features whose gated fields appear in `value`, a raw (not defaulted) value.

    The walk follows the schema, so a gated field is found wherever its type is
    used. Unknown members are not reported here; validation refuses them.
    """
    found: set[str] = set()
    schema = catalogue.schema

    def walk_type(expression: SchemaType, item: object) -> None:
        match expression:
            case Named(name=name):
                walk_named(name, item)
            case ListOf(of=inner):
                if isinstance(item, list):
                    for element in item:
                        walk_type(inner, element)
            case MapOf(of=inner):
                if isinstance(item, dict):
                    for element in item.values():
                        walk_type(inner, element)
            case _:
                pass

    def walk_named(name: str, item: object) -> None:
        definition = schema.types[name]
        if not isinstance(item, dict):
            return
        fields: Mapping[str, object]
        if isinstance(definition, StructDef):
            fields = definition.fields
        elif isinstance(definition, UnionDef):
            variant = definition.variants.get(item.get(definition.by))  # type: ignore[arg-type]
            if variant is None:
                return
            fields = {**definition.common, **variant.fields}
        else:
            return
        gates = catalogue.gated.get(name, {})
        for key, member in item.items():
            if key in gates:
                found.add(gates[key])
            field = fields.get(key)
            if field is not None:
                walk_type(field.type, member)  # type: ignore[attr-defined]

    walk_named(type_name, value)
    return found
