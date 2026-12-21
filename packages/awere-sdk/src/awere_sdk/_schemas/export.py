"""The export of a schema document from Python classes and type expressions."""

from __future__ import annotations

import copy
import dataclasses
import types as _types
import typing
from collections.abc import Callable, Sequence
from typing import Annotated, Any, Literal, Protocol, cast

from awere_sdk._errors import SchemaPythonError
from awere_sdk._lang.document import SchemaDocumentError, schema_from_value
from awere_sdk._schemas.conversion import Model
from awere_sdk._schemas.metadata import (
    FLOAT_EXACT,
    MISSING,
    Doc,
    Max,
    MaxLength,
    MediaTypes,
    Min,
    MinLength,
    Name,
    Pattern,
    SchemaClass,
    class_info,
    defined_variants,
    qualified,
)
from awere_sdk._values import ABSENT, Absent, Object
from awere_sdk.canonical import JsonValue, canonical_bytes

SCHEMA_FORMAT = "awere.schema"


class SchemaRoot(Protocol):
    """What the export reads of a schema (`Schema`)."""

    id: str
    version: str
    description: str | None
    kind: Literal["class", "alias", "library"]
    root: object
    root_doc: str | None
    types: tuple[object, ...]


def export_model(handle: SchemaRoot, *, lint_patterns: bool = False) -> Model:
    exporter = _Exporter(f"{handle.id} {handle.version}", lint_patterns=lint_patterns)
    document: dict[str, JsonValue] = {
        "format": SCHEMA_FORMAT,
        "format_version": 1,
        "id": handle.id,
        "version": handle.version,
    }
    if handle.description is not None:
        document["description"] = handle.description
    if handle.kind == "class":
        cls = cast(type, handle.root)
        info = class_info(cls)
        if info.inline:
            if handle.root_doc is not None:
                raise SchemaPythonError(
                    f"root_doc= on the inline root {qualified(cls)}: its docstring is"
                    " the description"
                )
            exporter.inline_at[cls] = "/root"
            document["root"] = exporter.definition(cls, "/root")
        else:
            reference = exporter.class_reference(cls, "/root", "the root")
            if handle.root_doc is not None:
                reference["description"] = handle.root_doc
            document["root"] = reference
    elif handle.kind == "alias":
        document["root"] = exporter.type_object(handle.root, "/root", "the root")
    for extra in handle.types:
        if isinstance(extra, type) and issubclass(extra, SchemaClass):
            if class_info(extra).inline:
                raise SchemaPythonError(
                    f"types= of {handle.id} lists the inline class {qualified(extra)};"
                    " drop inline=True to name it"
                )
            exporter.class_reference(extra, "", "types=")
        elif isinstance(extra, typing.TypeAliasType):
            exporter.alias_reference(extra, "types=")
        else:
            raise SchemaPythonError(
                f"types= of {handle.id} lists {extra!r}: list schema classes and"
                " `type` aliases"
            )
    document["types"] = cast(JsonValue, dict(sorted(exporter.types.items())))
    return _load(document, exporter.classes, f"{handle.id} {handle.version}")


def _load(document: dict[str, JsonValue], classes: dict[str, type], what: str) -> Model:
    try:
        parsed = schema_from_value(cast(JsonValue, document))
    except SchemaDocumentError as error:
        raise SchemaPythonError(
            f"the schema {what} exported from Python is refused at"
            f" {error.pointer or '/'}: {error.reason}"
        ) from None
    return Model(document, parsed, classes, what)


def self_model(cls: type) -> Model:
    """The document that checks instances of a struct or union class on their own."""
    info = class_info(cls)
    if info.check is None or info.check_variants != defined_variants[0]:
        variants = defined_variants[0]
        exporter = _Exporter(qualified(cls))
        document: dict[str, JsonValue] = {
            "format": SCHEMA_FORMAT,
            "format_version": 1,
            "id": "awere-sdk.check",
            "version": "1.0",
        }
        if info.inline:
            exporter.inline_at[cls] = "/root"
            document["root"] = exporter.definition(cls, "/root")
        else:
            document["root"] = exporter.class_reference(cls, "/root", "the root")
        document["types"] = cast(JsonValue, dict(sorted(exporter.types.items())))
        info.check = _load(document, exporter.classes, qualified(cls))
        info.check_variants = variants
    return info.check


def _hints(cls: type) -> dict[str, Any]:
    info = class_info(cls)
    if info.hints is None:
        try:
            info.hints = typing.get_type_hints(cls, include_extras=True)
        except Exception as error:  # noqa: BLE001 - the author's annotations
            raise SchemaPythonError(
                f"the annotations of {qualified(cls)} cannot be resolved ({error});"
                " define every class and alias they name in the module"
            ) from None
    return info.hints


def _escaped_final_dollar(pattern: str) -> bool:
    before = pattern[:-1]
    backslashes = len(before) - len(before.rstrip("\\"))
    return pattern.endswith("$") and backslashes % 2 == 1


class _Exporter:
    """Builds one document: its `types` and the class of each struct location."""

    def __init__(self, what: str, *, lint_patterns: bool = False) -> None:
        self.what = what
        self.lint_patterns = lint_patterns
        self.types: dict[str, dict[str, JsonValue]] = {}
        self.sources: dict[str, object] = {}
        self.classes: dict[str, type] = {}
        self.inline_at: dict[type, str] = {}

    def refuse(self, where: str, message: str) -> SchemaPythonError:
        return SchemaPythonError(f"{self.what}, {where}: {message}")

    # Positions --------------------------------------------------------------------

    def type_object(
        self, hint: object, location: str, where: str, *, field_top: bool = False
    ) -> dict[str, JsonValue]:
        metadata: list[object] = []
        if typing.get_origin(hint) is Annotated:
            metadata = list(getattr(hint, "__metadata__", ()))
            hint = getattr(hint, "__origin__")
        if hint is Object:
            given = [m for m in metadata if isinstance(m, MediaTypes)]
            if len(given) != 1:
                raise self.refuse(
                    where,
                    "an object needs its media types:"
                    ' Annotated[sdk.Object, sdk.MediaTypes("image/png")]',
                )
            result: dict[str, JsonValue] = {
                "type": "object",
                "media_types": sorted(set(given[0].types)),
            }
            metadata = [m for m in metadata if not isinstance(m, MediaTypes)]
        else:
            result = self.base(hint, location, where)
        kind = result["type"]
        assert isinstance(kind, str)
        for item in metadata:
            if isinstance(item, (Min, Max)):
                if kind not in ("int", "float", "number"):
                    if kind == "string":
                        raise self.refuse(
                            where,
                            f"use sdk.{type(item).__name__}Length({item.value}) for a length",
                        )
                    raise self.constraint(where, kind, type(item).__name__)
                bound = item.value
                if kind == "float" and type(bound) is int:
                    bound = self.as_float(bound, where)
                result["min" if isinstance(item, Min) else "max"] = bound
            elif isinstance(item, (MinLength, MaxLength)):
                if kind not in ("string", "list", "set", "map"):
                    if kind in ("int", "float", "number"):
                        raise self.refuse(
                            where,
                            f"use sdk.{type(item).__name__.removesuffix('Length')} for a numeric bound",
                        )
                    raise self.constraint(where, kind, type(item).__name__)
                key = "min_length" if isinstance(item, MinLength) else "max_length"
                result[key] = item.value
            elif isinstance(item, Pattern):
                if kind != "string":
                    raise self.constraint(where, kind, "Pattern")
                pattern = item.regex
                if not isinstance(pattern, str):
                    raise self.refuse(where, "sdk.Pattern expects a string")
                escaped_dollar = _escaped_final_dollar(pattern)
                if self.lint_patterns and (
                    pattern.startswith("^")
                    or (pattern.endswith("$") and not escaped_dollar)
                ):
                    raise self.refuse(
                        where,
                        r"a pattern matches the whole string and has no anchors."
                        r" Write [0-9]+ for a whole string of digits. A literal caret is \^, a dollar [$]",
                    )
                # I-Regexp spells a literal dollar with a character class.
                result["pattern"] = pattern[:-2] + "[$]" if escaped_dollar else pattern
            elif isinstance(item, Doc):
                if field_top:
                    raise self.refuse(
                        where, 'describe a field with sdk.field(doc="..."), not sdk.Doc'
                    )
                if "description" in result:
                    raise self.refuse(
                        where,
                        "the class's docstring describes it already; drop sdk.Doc",
                    )
                result["description"] = item.text
            elif isinstance(item, MediaTypes):
                raise self.refuse(where, "sdk.MediaTypes belongs to an sdk.Object")
            elif isinstance(item, Name):
                raise self.refuse(
                    where, "sdk.Name names a `type` alias: put it in the alias's value"
                )
            else:
                raise self.refuse(
                    where,
                    f"{item!r} in Annotated is not SDK metadata (Min, Max, MinLength,"
                    " MaxLength, Pattern, MediaTypes, Doc)",
                )
        return result

    def constraint(self, where: str, kind: str, name: str) -> SchemaPythonError:
        if kind[:1].isupper():
            return self.refuse(
                where,
                f"sdk.{name} on a reference to {kind}: a reference takes no constraint;"
                " put it on the definition",
            )
        return self.refuse(where, f"sdk.{name} does not apply to {kind}")

    def as_float(self, value: int, where: str) -> float:
        if abs(value) > FLOAT_EXACT:
            raise self.refuse(
                where, f"{value} is not exact as a float; write it as a float"
            )
        return float(value)

    def base(self, hint: object, location: str, where: str) -> dict[str, JsonValue]:
        if hint is JsonValue:
            return {"type": "any"}
        if isinstance(hint, typing.TypeAliasType):
            return self.alias_reference(hint, where)
        for python, name in _BASE.items():
            if hint is python:
                return {"type": name}
        if isinstance(hint, type) and issubclass(hint, SchemaClass):
            return self.class_reference(hint, location, where)
        origin = typing.get_origin(hint)
        arguments = typing.get_args(hint)
        if origin is Literal:
            if not arguments or not all(type(a) is str for a in arguments):
                raise self.refuse(
                    where,
                    "a Literal is an enum of text values; other literals have no form",
                )
            return {"type": "enum", "values": sorted(set(arguments))}
        if origin in (typing.Union, _types.UnionType):
            if set(arguments) == {int, float}:
                return {"type": "number"}
            if type(None) in arguments:
                raise self.refuse(
                    where,
                    "`T | None` is an optional field, written `x: T | None = None`;"
                    " an element or a root is never None",
                )
            raise self.refuse(
                where, "a union of Python types has no form; use an sdk.Union"
            )
        if origin is list and len(arguments) == 1:
            return {
                "type": "list",
                "of": self.type_object(arguments[0], f"{location}/of", where),
            }
        if origin is frozenset and len(arguments) == 1:
            return {
                "type": "set",
                "of": self.type_object(arguments[0], f"{location}/of", where),
            }
        if origin is dict and len(arguments) == 2:
            if arguments[0] is not str:
                raise self.refuse(where, "a map's keys are text: dict[str, T]")
            return {
                "type": "map",
                "of": self.type_object(arguments[1], f"{location}/of", where),
            }
        if origin is set or hint is set:
            raise self.refuse(where, "a set is a frozenset[T]")
        raise self.refuse(
            where,
            f"{hint!r} has no form in the schema language (use bool, int, float, str,"
            " int | float, sdk.JsonValue, Literal, list, frozenset, dict[str, T],"
            " sdk.Object, a schema class or a `type` alias)",
        )

    def claim(self, name: str, source: object) -> None:
        held = self.sources.get(name)
        if held is not None and held is not source:
            raise SchemaPythonError(
                f"{self.what}: two types are named {name!r}: {qualified(held)} and"
                f" {qualified(source)}; give one of them name=",
                "schema_name_clash",
            )
        self.sources[name] = source

    def class_reference(
        self, cls: type, location: str, where: str
    ) -> dict[str, JsonValue]:
        info = class_info(cls)
        if info.kind == "variant":
            assert info.union is not None
            raise self.refuse(
                where,
                f"{cls.__name__} is a variant, not a type; use its union"
                f" {info.union.__name__}",
            )
        if info.inline:
            first = self.inline_at.setdefault(cls, location)
            if first != location:
                raise self.refuse(
                    where,
                    f"the inline class {cls.__name__} is used at {first} and {location};"
                    " drop inline=True to name it",
                )
            return self.definition(cls, location)
        self.claim(info.name, cls)
        if info.name not in self.types:
            self.types[info.name] = {}  # recursion stops here
            self.types[info.name] = self.definition(cls, f"/types/{info.name}")
        return {"type": info.name}

    def alias_reference(
        self, alias: typing.TypeAliasType, where: str
    ) -> dict[str, JsonValue]:
        value: object = alias.__value__
        name = alias.__name__
        if typing.get_origin(value) is Annotated:
            metadata = list(getattr(value, "__metadata__", ()))
            names = [m for m in metadata if isinstance(m, Name)]
            if names:
                name = names[0].text
                rest = [m for m in metadata if not isinstance(m, Name)]
                inner = getattr(value, "__origin__")
                value = Annotated[(inner, *rest)] if rest else inner  # type: ignore[valid-type]
        self.claim(name, alias)
        if name not in self.types:
            target = (
                getattr(value, "__origin__")
                if typing.get_origin(value) is Annotated
                else value
            )
            if isinstance(target, typing.TypeAliasType) and target is not JsonValue:
                raise self.refuse(
                    where,
                    f"the `type` alias {name} names {target.__name__}; a definition is"
                    " not another name: use it directly",
                )
            if isinstance(target, type) and issubclass(target, SchemaClass):
                raise self.refuse(
                    where,
                    f"the `type` alias {name} names the class {target.__name__}; a"
                    " definition is not another name: use the class directly",
                )
            self.types[name] = {}
            self.types[name] = self.type_object(value, f"/types/{name}", name)
        return {"type": name}

    # Definitions ------------------------------------------------------------------

    def definition(self, cls: type, location: str) -> dict[str, JsonValue]:
        info = class_info(cls)
        result: dict[str, JsonValue]
        if info.kind == "struct":
            self.classes[location] = cls
            result = {
                "type": "struct",
                "fields": self.fields(cls, info.own, f"{location}/fields"),
            }
        else:
            assert info.by is not None
            variants: dict[str, JsonValue] = {}
            for tag, variant in sorted(info.variants.items()):
                place = f"{location}/variants/{tag}"
                self.classes[place] = variant
                body: dict[str, JsonValue] = {
                    "fields": self.fields(
                        variant, class_info(variant).own, f"{place}/fields"
                    )
                }
                variant_doc = class_info(variant).doc
                if variant_doc is not None:
                    body["description"] = variant_doc
                variants[tag] = body
            result = {"type": "union", "by": info.by, "variants": variants}
            common = self.fields(cls, info.own, f"{location}/common")
            if common:
                result["common"] = common
        if info.doc is not None:
            result["description"] = info.doc
        return result

    def fields(
        self, cls: type, attributes: Sequence[str], location: str
    ) -> dict[str, JsonValue]:
        hints = _hints(cls)
        found: dict[str, JsonValue] = {}
        for item in dataclasses.fields(cast(Any, cls)):
            if item.name not in attributes:
                continue
            wire = item.metadata.get("awere_name") or item.name
            where = f"{cls.__name__}.{item.name}"
            hint = hints[item.name]
            if item.default is not MISSING:
                default = item.default
            elif item.default_factory is not MISSING:
                default = cast(Callable[[], object], item.default_factory)()
            else:
                default = MISSING
            hint, absent = _without_absent(hint)
            hint, nullable = _without_none(hint)
            any_field = _is_any(hint)
            if absent or default is ABSENT:
                if not any_field or nullable:
                    raise self.refuse(
                        where,
                        "sdk.ABSENT belongs to an optional `any` field:"
                        " `x: sdk.JsonValue | sdk.Absent = sdk.ABSENT`",
                    )
                if default is not ABSENT:
                    raise self.refuse(
                        where,
                        "`sdk.JsonValue | sdk.Absent` is an optional `any` field"
                        " without a default: give it `= sdk.ABSENT`",
                    )
                if not absent:
                    raise self.refuse(
                        where,
                        "a field that defaults to sdk.ABSENT is typed"
                        " `sdk.JsonValue | sdk.Absent`",
                    )
            elif any_field and (nullable or default is None):
                raise self.refuse(
                    where,
                    "in an `any` field None is JSON null, which is never a default;"
                    " an optional `any` field without a default is"
                    " `x: sdk.JsonValue | sdk.Absent = sdk.ABSENT`",
                )
            if default is None and not nullable:
                raise self.refuse(
                    where,
                    "a field that defaults to None is typed `T | None`",
                )
            if nullable and default is not None:
                raise self.refuse(
                    where,
                    "`T | None` is an optional field without a default: give it"
                    " `= None`",
                )
            body = self.type_object(hint, f"{location}/{wire}", where, field_top=True)
            doc = item.metadata.get("awere_doc")
            if doc is not None:
                if "description" in body:
                    raise self.refuse(
                        where,
                        "the inline class's docstring describes this field already;"
                        " drop doc=",
                    )
                body["description"] = doc
            if default is not MISSING:
                body["optional"] = True
                if default is not None and default is not ABSENT:
                    body["default"] = self.default(body, default, where)
            found[wire] = body
        return found

    def default(
        self, body: dict[str, JsonValue], default: object, where: str
    ) -> JsonValue:
        if isinstance(default, (SchemaClass, Object)):
            raise self.refuse(
                where,
                "a default is a scalar, an enum value, an empty collection or a value"
                " of an `any` field; leave this field without a default",
            )
        if isinstance(default, frozenset | set):
            return sorted(cast(Any, default))
        if isinstance(default, tuple):
            default = list(default)
        if body["type"] == "float" and type(default) is int:
            return self.as_float(default, where)
        try:
            canonical_bytes(default)
        except (TypeError, ValueError) as error:
            raise self.refuse(
                where, f"the default is not a JSON value ({error})"
            ) from None
        return cast(JsonValue, copy.deepcopy(default))


_BASE: dict[object, str] = {bool: "bool", int: "int", float: "float", str: "string"}


def _without_none(hint: object) -> tuple[object, bool]:
    """`hint` without `None`, and whether it held `None` (`T | None`)."""
    if typing.get_origin(hint) in (typing.Union, _types.UnionType):
        arguments = typing.get_args(hint)
        if type(None) in arguments:
            rest = tuple(a for a in arguments if a is not type(None))
            if len(rest) == 1:
                return rest[0], True
            return typing.Union[rest], True  # noqa: UP007 - a runtime union of a tuple
    return hint, False


def _without_absent(hint: object) -> tuple[object, bool]:
    """`hint` without `sdk.Absent`, and whether it held it."""
    if typing.get_origin(hint) in (typing.Union, _types.UnionType):
        arguments = typing.get_args(hint)
        if Absent in arguments:
            rest = tuple(a for a in arguments if a is not Absent)
            if len(rest) == 1:
                return rest[0], True
            return typing.Union[rest], True  # noqa: UP007 - a runtime union of a tuple
    return hint, False


def _is_any(hint: object) -> bool:
    """Whether `hint` is `sdk.JsonValue`, directly or through `type` aliases."""
    for _ in range(100):
        if typing.get_origin(hint) is Annotated:
            hint = getattr(hint, "__origin__")
        if hint is JsonValue or not isinstance(hint, typing.TypeAliasType):
            break
        hint = hint.__value__
    return hint is JsonValue
