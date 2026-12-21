"""Python schema classes from schema documents: the generated modules of others' schemas.

`generate_module` writes the module text for one or more documents. Exporting the
classes again (`Schema.document`) gives a byte-equal document in canonical
JSON, and generating from that export gives the same text (a fixed point).

Names follow the generated-names rules of `docs/reference/api/schemas.md`: a named type keeps
its name, an inline struct or union is named by its path (the type or `Root`, the field
names in CamelCase, `Item` for the elements of a collection, the variant), and a
variant by its union and its own name. A name that Python or the module cannot use
gets a trailing underscore and keeps its schema name with `name=` (`sdk.Name` for a
`type` alias); a field likewise with `sdk.field(name=...)`.

Two names that would be one Python name are told apart deterministically, so that every
valid document generates: a name that Python can use as it is keeps it (a named type
before a generated one), and the others get trailing underscores, in the order of the
schema names, until they are free (`class` and `class_` are the attributes `class__`
and `class_`). The schema names stay as they are.
"""

from __future__ import annotations

import inspect
import json
import keyword
import re
from collections.abc import Iterable, Mapping, Sequence

from awere_sdk._errors import SchemaPythonError
from awere_sdk._lang.document import SchemaDocumentError, schema_from_value
from awere_sdk._lang.model import (
    Constraints,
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
)
from awere_sdk.canonical import JsonValue

_PYTHON = {
    "bool": "bool",
    "int": "int",
    "float": "float",
    "number": "int | float",
    "string": "str",
    "any": "_sdk.JsonValue",
}
_MODULE_NAMES = frozenset({"Annotated", "Literal", "SCHEMA"})
"""CamelCase names that a generated module binds itself."""
_FIELD_RESERVED = frozenset(
    {
        "encode",
        "decode",
        "to_json",
        "from_json",
        "mro",
        "bool",
        "int",
        "float",
        "str",
        "list",
        "dict",
        "frozenset",
    }
)
"""Field names that would hide a method or a name of the annotations."""
_LINE_BREAKS = {"\u0085": "\\u0085", " ": "\\u2028", " ": "\\u2029"}


def _text(value: str) -> str:
    """A Python string literal, double-quoted, with no raw line break."""
    literal = json.dumps(value, ensure_ascii=False)
    for char, escape in _LINE_BREAKS.items():
        literal = literal.replace(char, escape)
    return literal


def _literal(value: object) -> str:
    """A Python literal of a JSON value."""
    if isinstance(value, str):
        return _text(value)
    if isinstance(value, bool) or value is None:
        return repr(value)
    if isinstance(value, (int, float)):
        return repr(value)
    if isinstance(value, list):
        return "[" + ", ".join(_literal(item) for item in value) + "]"
    if isinstance(value, dict):
        return (
            "{"
            + ", ".join(f"{_text(k)}: {_literal(v)}" for k, v in value.items())
            + "}"
        )
    raise TypeError(value)


def _camel(tag: str) -> str:
    return "".join(part.capitalize() for part in re.split(r"[_-]", tag))


def _python_name(name: str) -> str:
    while keyword.iskeyword(name) or name in _MODULE_NAMES:
        name += "_"
    return name


def _attribute(name: str) -> str:
    while keyword.iskeyword(name) or name in _FIELD_RESERVED:
        name += "_"
    return name


def _distinct_names(
    wanted: Sequence[tuple[str, str]], taken: Iterable[str] = ()
) -> list[str]:
    """A distinct Python name for each `(name, python)` of `wanted`, in its order: the
    names whose Python form is the name itself come first, and a taken name gets
    trailing underscores until it is free."""
    used = set(taken)
    result: list[str | None] = [None] * len(wanted)
    order = sorted(range(len(wanted)), key=lambda i: wanted[i][1] != wanted[i][0])
    for index in order:
        python = wanted[index][1]
        while python in used:
            python += "_"
        used.add(python)
        result[index] = python
    return [name for name in result if name is not None]


class _Names:
    """The Python names of one module's classes and aliases, by document and location."""

    def __init__(self, prefixes: Sequence[str] | None = None) -> None:
        self.names: dict[tuple[int, str], str] = {}
        self.prefixes = prefixes
        """With several documents: a prefix per document for the type names that
        several documents use (the schema name stays with `name=`)."""
        self.shared: set[str] = set()
        self.wanted: list[tuple[int, str, str]] = []
        """`(document, location, name)` in the order the module defines them."""

    def claim(self, name: str, document: int, location: str, what: str) -> None:
        self.wanted.append((document, location, name))

    def resolve(self) -> None:
        """Give every wanted name its Python name: named types first, then the
        generated names of inline types and variants (see the module's docstring)."""
        ordered = sorted(
            range(len(self.wanted)), key=lambda i: not _named(self.wanted[i][1])
        )
        wanted = [self.wanted[i] for i in ordered]
        pythons = _distinct_names(
            [
                (name if _named(location) else "", _python_name(name))
                for _, location, name in wanted
            ]
        )
        for (document, location, _), python in zip(wanted, pythons, strict=True):
            self.names[(document, location)] = python

    def add(
        self,
        schema: Schema,
        document: int,
        expression: SchemaType,
        location: str,
        parts: tuple[str, ...],
    ) -> None:
        stem = "".join([parts[0], *(_camel(part) for part in parts[1:])])
        what = f"{schema.id} {schema.version} {location}"
        if isinstance(expression, StructDef):
            self.claim(stem, document, location, what)
            for key, member in sorted(expression.fields.items()):
                self.add(
                    schema,
                    document,
                    member.type,
                    f"{location}/fields/{key}",
                    (*parts, key),
                )
            return
        if isinstance(expression, UnionDef):
            self.claim(stem, document, location, what)
            for key, member in sorted(expression.common.items()):
                self.add(
                    schema,
                    document,
                    member.type,
                    f"{location}/common/{key}",
                    (*parts, key),
                )
            for tag, variant in sorted(expression.variants.items()):
                place = f"{location}/variants/{tag}"
                self.claim(stem + _camel(tag), document, place, what)
                for key, member in sorted(variant.fields.items()):
                    self.add(
                        schema,
                        document,
                        member.type,
                        f"{place}/fields/{key}",
                        (*parts, tag, key),
                    )
            return
        if _named(location):
            self.claim(stem, document, location, what)
        if isinstance(expression, (ListOf, SetOf, MapOf)):
            self.add(
                schema, document, expression.of, f"{location}/of", (*parts, "item")
            )


class _Module:
    def __init__(
        self, schemas: Sequence[Schema], *, disambiguate: bool = False
    ) -> None:
        self.schemas = schemas
        self.names = _Names(
            [
                "".join(_camel(part) for part in _distinct(s.id, schemas))
                for s in schemas
            ]
            if disambiguate
            else None
        )
        if disambiguate:
            seen: dict[str, int] = {}
            for schema in schemas:
                for name in [*schema.types, "Root"]:
                    seen[name] = seen.get(name, 0) + 1
            self.names.shared = {name for name, count in seen.items() if count > 1}
        for index, schema in enumerate(schemas):
            for name, definition in sorted(schema.types.items()):
                self.names.add(
                    schema,
                    index,
                    definition,
                    f"/types/{name}",
                    (self.stem(index, name),),
                )
            if schema.root is not None and not isinstance(schema.root, Named):
                self.names.add(
                    schema, index, schema.root, "/root", (self.stem(index, "Root"),)
                )
        self.names.resolve()
        self.lines: list[str] = []

    def stem(self, document: int, name: str) -> str:
        prefixes = self.names.prefixes
        if prefixes is not None and name in self.names.shared:
            return prefixes[document] + name
        return name

    def name(self, document: int, location: str) -> str:
        return self.names.names[(document, location)]

    # Type expressions ---------------------------------------------------------------

    def expression(
        self,
        document: int,
        expression: SchemaType,
        location: str,
        *,
        description: str = "",
        alias_name: str | None = None,
    ) -> str:
        """The annotation of a type position; `description` becomes `sdk.Doc`."""
        metadata: list[str] = []
        constraints: Constraints | None = None
        match expression:
            case Primitive(name=name, constraints=constraints):
                base = _PYTHON[name]
            case Named(name=name):
                base = self.name(document, f"/types/{name}")
            case EnumDef(values=values):
                base = f"Literal[{', '.join(_text(v) for v in values)}]"
            case ListOf(of=item, constraints=constraints):
                base = f"list[{self.expression(document, item, location + '/of', description=item_description(item))}]"
            case SetOf(of=item, constraints=constraints):
                base = f"frozenset[{self.expression(document, item, location + '/of', description=item_description(item))}]"
            case MapOf(of=item, constraints=constraints):
                base = f"dict[str, {self.expression(document, item, location + '/of', description=item_description(item))}]"
            case ObjectDef(media_types=media_types):
                base = "_sdk.Object"
                metadata.append(
                    f"_sdk.MediaTypes({', '.join(_text(t) for t in media_types)})"
                )
            case StructDef() | UnionDef():
                base = self.name(document, location)
                description = ""  # the class's docstring
            case _:
                raise AssertionError(expression)
        if alias_name is not None:
            metadata.append(f"_sdk.Name({_text(alias_name)})")
        if constraints is not None:
            for member, cls in (
                ("min", "Min"),
                ("max", "Max"),
                ("min_length", "MinLength"),
                ("max_length", "MaxLength"),
            ):
                value = getattr(constraints, member)
                if value is not None:
                    metadata.append(f"_sdk.{cls}({value!r})")
            if constraints.pattern is not None:
                metadata.append(f"_sdk.Pattern({_text(constraints.pattern)})")
        if description:
            metadata.append(f"_sdk.Doc({_text(description)})")
        if not metadata:
            return base
        return f"Annotated[{base}, {', '.join(metadata)}]"

    # Definitions --------------------------------------------------------------------

    def definition(
        self,
        document: int,
        expression: SchemaType,
        location: str,
        *,
        decorator: str = "",
    ) -> None:
        if isinstance(expression, StructDef):
            self.struct(document, expression, location, decorator)
        elif isinstance(expression, UnionDef):
            self.union(document, expression, location, decorator)
        else:
            name = self.name(document, location)
            schema_name = location.removeprefix("/types/")
            value = self.expression(
                document,
                expression,
                location,
                description=expression.description,
                alias_name=schema_name if name != schema_name else None,
            )
            self.lines += [f"type {name} = {value}", "", ""]
            self.inline(document, expression, location)

    def _header(
        self,
        name: str,
        bases: str,
        keywords: list[str],
        description: str,
        decorator: str,
    ) -> list[str]:
        doc_keyword = description and inspect.cleandoc(description) != description
        if doc_keyword:
            keywords = [*keywords, f"doc={_text(description)}"]
        lines = [decorator] if decorator else []
        lines.append(f"class {name}({', '.join([bases, *keywords])}):")
        if description and not doc_keyword:
            lines.append(f"    {_text(description)}")
        return lines

    def _schema_keywords(self, document: int, location: str) -> list[str]:
        if not _named(location):
            return ["inline=True"]
        name = self.name(document, location)
        schema_name = location.removeprefix("/types/")
        return [f"name={_text(schema_name)}"] if name != schema_name else []

    def struct(
        self, document: int, expression: StructDef, location: str, decorator: str
    ) -> None:
        name = self.name(document, location)
        body = self.fields(document, expression.fields, f"{location}/fields")
        lines = self._header(
            name,
            "_sdk.Struct",
            self._schema_keywords(document, location),
            expression.description,
            decorator,
        )
        if len(lines) == (2 if decorator else 1) and not body:
            lines[-1] += " ..."
        self.lines += [*lines, *body, "", ""]
        for key, item in sorted(expression.fields.items()):
            self.inline(document, item.type, f"{location}/fields/{key}")

    def union(
        self, document: int, expression: UnionDef, location: str, decorator: str
    ) -> None:
        name = self.name(document, location)
        body = self.fields(document, expression.common, f"{location}/common")
        lines = self._header(
            name,
            "_sdk.Union",
            [f"by={_text(expression.by)}", *self._schema_keywords(document, location)],
            expression.description,
            decorator,
        )
        if len(lines) == (2 if decorator else 1) and not body:
            lines[-1] += " ..."
        self.lines += [*lines, *body, "", ""]
        for key, item in sorted(expression.common.items()):
            self.inline(document, item.type, f"{location}/common/{key}")
        for tag, variant in sorted(expression.variants.items()):
            place = f"{location}/variants/{tag}"
            variant_lines = self._header(
                self.name(document, place),
                name,
                [f"variant={_text(tag)}"],
                variant.description,
                "",
            )
            variant_body = self.fields(
                document, variant.fields, f"{place}/fields", expression.common
            )
            if len(variant_lines) == 1 and not variant_body:
                variant_lines[-1] += " ..."
            self.lines += [*variant_lines, *variant_body, "", ""]
            for key, item in sorted(variant.fields.items()):
                self.inline(document, item.type, f"{place}/fields/{key}")

    def inline(self, document: int, expression: SchemaType, location: str) -> None:
        """The classes defined inline in `expression` (at `location`)."""
        if isinstance(expression, (StructDef, UnionDef)) and not _named(location):
            self.definition(document, expression, location)
        elif isinstance(expression, (ListOf, SetOf, MapOf)):
            self.inline(document, expression.of, f"{location}/of")

    def fields(
        self,
        document: int,
        fields: Mapping[str, Field],
        location: str,
        inherited: Mapping[str, Field] | None = None,
    ) -> list[str]:
        attributes = _attributes(fields, inherited)
        lines: list[str] = []
        for key, item in sorted(fields.items()):
            lines.append(
                "    "
                + self.field(document, key, item, f"{location}/{key}", attributes[key])
            )
        return lines

    def field(
        self, document: int, key: str, item: Field, location: str, attribute: str
    ) -> str:
        inline_class = isinstance(item.type, (StructDef, UnionDef))
        annotation = self.expression(document, item.type, location)
        doc = "" if inline_class else type_description(item.type)
        options: list[str] = []
        if doc:
            options.append(f"doc={_text(doc)}")
        if attribute != key:
            options.append(f"name={_text(key)}")
        default_text: str | None = None
        if item.optional:
            if item.default is None:
                if self.any_type(document, item.type):
                    annotation = f"{annotation} | _sdk.Absent"
                    default_text = "_sdk.ABSENT"
                else:
                    annotation = f"{annotation} | None"
                    default_text = "None"
            else:
                default_text = self.default(document, item.type, item.default)
        if options:
            if default_text is not None:
                options.insert(0, f"default={default_text}")
            return f"{attribute}: {annotation} = _sdk.field({', '.join(options)})"
        if default_text is not None:
            return f"{attribute}: {annotation} = {default_text}"
        return f"{attribute}: {annotation}"

    def any_type(self, document: int, expression: SchemaType) -> bool:
        """Whether `expression` is `any`, directly or through named types."""
        seen: set[str] = set()
        while isinstance(expression, Named) and expression.name not in seen:
            seen.add(expression.name)
            expression = self.schemas[document].types[expression.name]
        return isinstance(expression, Primitive) and expression.name == "any"

    def default(self, document: int, expression: SchemaType, value: JsonValue) -> str:
        resolved = expression
        if isinstance(resolved, Named):
            resolved = self.schemas[document].types[resolved.name]
        if isinstance(resolved, SetOf):
            assert isinstance(value, list)
            return f"frozenset({_literal(value)})" if value else "frozenset()"
        return _literal(value)


def _attributes(
    fields: Mapping[str, Field], inherited: Mapping[str, Field] | None = None
) -> dict[str, str]:
    """The Python attribute of each field: a variant's own fields after the union's
    common ones, which keep the attributes that the union gives them."""
    common = sorted(inherited or {})
    given = dict(
        zip(common, _distinct_names([(k, _attribute(k)) for k in common]), strict=True)
    )
    own = sorted(k for k in fields if k not in given)
    given.update(
        zip(
            own,
            _distinct_names([(k, _attribute(k)) for k in own], given.values()),
            strict=True,
        )
    )
    return given


def _named(location: str) -> bool:
    """Whether `location` is a definition of `types` (not inline)."""
    return re.fullmatch(r"/types/[^/]+", location) is not None


def type_description(expression: SchemaType) -> str:
    return getattr(expression, "description", "") or ""


def item_description(expression: SchemaType) -> str:
    """The description of an element type that the annotation carries (`sdk.Doc`):
    none for an inline class, whose docstring holds it."""
    if isinstance(expression, (StructDef, UnionDef)):
        return ""
    return type_description(expression)


def _reachable(schema: Schema) -> set[str]:
    found: set[str] = set()
    pending: list[SchemaType] = [] if schema.root is None else [schema.root]
    while pending:
        expression = pending.pop()
        match expression:
            case Named(name=name):
                if name not in found:
                    found.add(name)
                    pending.append(schema.types[name])
            case StructDef(fields=fields):
                pending.extend(f.type for f in fields.values())
            case UnionDef():
                pending.extend(f.type for f in expression.common.values())
                for variant in expression.variants.values():
                    pending.extend(f.type for f in variant.fields.values())
            case ListOf(of=item) | SetOf(of=item) | MapOf(of=item):
                pending.append(item)
    return found


def _distinct(schema_id: str, schemas: Sequence[Schema]) -> list[str]:
    """The segments of `schema_id` after the dot-separated prefix that every id of
    the module shares."""
    split = [s.id.split(".") for s in schemas]
    common = 0
    while (
        all(len(parts) > common + 1 for parts in split)
        and len({parts[common] for parts in split}) == 1
    ):
        common += 1
    return schema_id.split(".")[common:]


def _handle_name(schema: Schema, schemas: Sequence[Schema]) -> str:
    if len(schemas) == 1:
        return "SCHEMA"
    parts = _distinct(schema.id, schemas)
    return re.sub(r"[^A-Za-z0-9]", "_", "_".join(parts)).upper() + "_SCHEMA"


def load(document: JsonValue) -> Schema:
    try:
        return schema_from_value(document)
    except SchemaDocumentError as error:
        raise SchemaPythonError(
            f"the document is refused at {error.pointer or '/'}: {error.reason}"
        ) from None


def generate_module(
    documents: Iterable[JsonValue],
    *,
    title: str | None = None,
    disambiguate: bool = False,
) -> str:
    """The text of a module that defines the schema classes of `documents`, each the root
    of its document (`@sdk.schema`, `sdk.alias` or `sdk.library`) with its
    `source_digest`.

    With `disambiguate`, a type name that an earlier document uses already is prefixed
    with the CamelCase last segment of its document's id (`TurnObsRoot`), keeping its
    schema name with `name=`.

    Raises:
        SchemaPythonError: A document is invalid.
    """
    schemas = [load(document) for document in documents]
    if not schemas:
        raise SchemaPythonError("no document to generate")
    module = _Module(schemas, disambiguate=disambiguate)
    if title is None:
        title = ", ".join(f"{s.id} {s.version}" for s in schemas)
    lines = [
        f'"""{_escape_doc(title)}, generated by awere-sdk from the schema documents. Do not edit."""',
        "",
        "# ruff: noqa",
        "# fmt: off",
        "",
        "from __future__ import annotations",
        "",
        "from typing import Annotated, Literal",
        "",
        "import awere_sdk as _sdk",
        "",
        "",
    ]
    handles: list[str] = []
    for index, schema in enumerate(schemas):
        handle = _handle_name(schema, schemas)
        reachable = _reachable(schema)
        extra = [
            module.name(index, f"/types/{name}")
            for name in sorted(schema.types)
            if name not in reachable
        ]
        options = [f"id={_text(schema.id)}", f"version={_text(str(schema.version))}"]
        description = (
            schema.document.get("description")
            if isinstance(schema.document, dict)
            else None
        )
        if description is not None:
            options.append(f"description={_text(str(description))}")
        root = schema.root
        root_class: tuple[str, SchemaType] | None = None
        if isinstance(root, Named) and isinstance(
            schema.types[root.name], (StructDef, UnionDef)
        ):
            root_class = (f"/types/{root.name}", schema.types[root.name])
            if root.description:
                options.append(f"root_doc={_text(root.description)}")
        elif isinstance(root, (StructDef, UnionDef)):
            root_class = ("/root", root)
            options.append("inline=True")
        if extra:
            options.append(f"types=({', '.join(extra)},)")
        options.append(f"source_digest={_text(schema.digest)}")
        decorator = f"@_sdk.schema({', '.join(options)})"
        # The root class comes last: its decorator names the other classes (`types=`).
        for name, definition in sorted(schema.types.items()):
            location = f"/types/{name}"
            if root_class is None or root_class[0] != location:
                module.definition(index, definition, location)
        if root_class is not None:
            module.definition(index, root_class[1], root_class[0], decorator=decorator)
        if root_class is not None:
            handles.append(f"{handle} = {module.name(index, root_class[0])}")
        elif root is None:
            positional = [_text(schema.id), _text(str(schema.version))]
            keywords = [o for o in options if not o.startswith(("id=", "version="))]
            if not extra:
                keywords.insert(0, "types=()")
            handles.append(
                f"{handle} = _sdk.library({', '.join(positional + keywords)})"
            )
        else:
            positional = [
                _text(schema.id),
                _text(str(schema.version)),
                module.expression(index, root, "/root", description=root.description),
            ]
            keywords = [o for o in options if not o.startswith(("id=", "version="))]
            handles.append(f"{handle} = _sdk.alias({', '.join(positional + keywords)})")
    return "\n".join(lines + module.lines + handles) + "\n"


def _escape_doc(text: str) -> str:
    return "".join(c if c.isprintable() and c not in '"\\' else "?" for c in text)
