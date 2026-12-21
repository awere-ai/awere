"""What an author writes: fields, `Struct`, `Union`, `Schema` and its makers, with the
operations on instances and schemas that these offer."""

from __future__ import annotations

import copy
import dataclasses
import inspect
import re
import sys
import typing
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import (
    TYPE_CHECKING,
    Any,
    ClassVar,
    Literal,
    Self,
    cast,
    dataclass_transform,
    overload,
)

from awere_sdk._errors import SchemaError, SchemaPythonError
from awere_sdk._lang.validate import ValidationError, validate_type
from awere_sdk._schemas.conversion import (
    Codec,
    Model,
    fresh,
    no_objects,
    normalized,
    references,
)
from awere_sdk._schemas.export import export_model, self_model
from awere_sdk._schemas.metadata import (
    CLASS_INFO,
    MISSING,
    ClassInfo,
    SchemaClass,
    class_info,
    defined_variants,
    qualified,
    trusted,
)
from awere_sdk.canonical import JsonValue, canonical_bytes, parse_json_bytes

if TYPE_CHECKING:
    from typing_extensions import TypeForm
else:

    class TypeForm[T]:
        """PEP 747 `TypeForm`, read by type checkers only; a stand-in at run time so
        that the annotations of `alias` resolve (`typing.get_type_hints`)."""


@dataclass(frozen=True)
class _FieldSpec:
    default: object
    doc: str | None
    name: str | None


@overload
def field[T](*, default: T, doc: str | None = None, name: str | None = None) -> T: ...
@overload
def field(*, doc: str | None = None, name: str | None = None) -> Any: ...
def field(
    *, default: object = MISSING, doc: str | None = None, name: str | None = None
) -> Any:
    """Attach a default, wire name or description to a schema field.

    Args:
        default: Value to use when the field is omitted.
        doc: Description included in the exported schema.
        name: Wire name, such as `"class"` for an attribute named `class_`.
    """
    return _FieldSpec(default, doc, name)


_ROOT = "__awere_schema__"
_CLASSVAR = re.compile(r"^(?:\w+\.)*ClassVar\b")
_NAMESPACE = "__awere_schema_namespace__"
_DECLARED_ROOT = "__awere_schema_root_declared__"


def kebab(name: str) -> str:
    """The schema-local spelling of a Python class name."""
    return re.sub(r"(?<=[a-z0-9])(?=[A-Z])|(?<=[A-Z])(?=[A-Z][a-z])", "-", name).lower()


def _module_scopes(name: str) -> list[dict[str, Any]]:
    parts = name.split(".")
    names = (".".join(parts[:i]) for i in range(len(parts), 0, -1))
    return [vars(sys.modules[scope]) for scope in names if scope in sys.modules]


def _mark_schema_root(module: str) -> None:
    for scope in _module_scopes(module):
        scope[_DECLARED_ROOT] = True


RELEASE_NAME = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*(\.[a-z0-9]+(-[a-z0-9]+)*)*")


def namespace(name: str) -> None:
    """Set the default schema namespace for this module and its descendants."""
    scope = sys._getframe(1).f_globals
    if not isinstance(name, str) or RELEASE_NAME.fullmatch(name) is None:
        raise SchemaPythonError(
            "sdk.namespace() requires a release name such as alice.agent"
        )
    if scope.get(_DECLARED_ROOT):
        raise SchemaPythonError("call sdk.namespace() before the first schema root")
    if _NAMESPACE in scope:
        raise SchemaPythonError("declare sdk.namespace() once per module")
    scope[_NAMESPACE] = name


def _schema_namespace(cls: type) -> str:
    fallback = cls.__module__.partition(".")[0].lower().replace("_", "-")
    return next(
        (
            scope[_NAMESPACE]
            for scope in _module_scopes(cls.__module__)
            if _NAMESPACE in scope
        ),
        fallback,
    )


def default_schema_id(cls: type) -> str:
    """The id that a bare schema decorator would give the class."""
    candidate = f"{_schema_namespace(cls)}.{kebab(cls.__name__)}"
    if (
        cls.__name__.startswith("_")
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.:-]*", candidate) is None
    ):
        raise SchemaPythonError(
            f"{qualified(cls)} cannot use a default schema id; write id="
        )
    return candidate


def _is_classvar(annotation: object) -> bool:
    forward = getattr(annotation, "__forward_arg__", None)
    if isinstance(forward, str):
        annotation = forward
    if isinstance(annotation, str):
        return _CLASSVAR.match(annotation) is not None
    return annotation is ClassVar or typing.get_origin(annotation) is ClassVar


def _prepare(
    cls: type,
    kind: Literal["struct", "union", "variant"],
    *,
    inline: bool,
    doc: str | None,
    name: str | None,
) -> ClassInfo:
    """Make `cls` a frozen keyword-only dataclass and record its schema form."""
    docstring = cls.__dict__.get("__doc__")
    if doc is not None and docstring is not None:
        raise SchemaPythonError(
            f"{qualified(cls)} has a docstring and doc=: give its description once"
        )
    for attr, annotation in _own_annotations(cls).items():
        if _is_classvar(annotation):
            continue
        if attr not in cls.__dict__:
            # dataclasses otherwise uses getattr and can inherit a method as a default.
            setattr(cls, attr, dataclasses.field())
            continue
        value = cls.__dict__[attr]
        if isinstance(value, _FieldSpec):
            metadata = {"awere_doc": value.doc, "awere_name": value.name}
            setattr(cls, attr, _dataclass_field(value.default, metadata))
        elif isinstance(value, (list, dict, set)):
            setattr(cls, attr, _dataclass_field(value, {}))
    inherited = (
        {f.name for f in dataclasses.fields(cast(Any, cls))}
        if kind == "variant"
        else ()
    )
    dataclasses.dataclass(frozen=True, kw_only=True)(cls)
    fields = dataclasses.fields(cast(Any, cls))
    attr_of: dict[str, str] = {}
    for item in fields:
        wire = item.metadata.get("awere_name") or item.name
        if wire in attr_of:
            raise SchemaPythonError(
                f"{qualified(cls)} has two fields named {wire!r}; rename one"
            )
        attr_of[wire] = item.name
    info = ClassInfo(
        kind,
        name or cls.__name__,
        inline,
        doc
        if doc is not None
        else (inspect.cleandoc(docstring) if docstring else None),
        attr_of=attr_of,
        own=tuple(f.name for f in fields if f.name not in inherited),
    )
    setattr(cls, CLASS_INFO, info)
    return info


def _own_annotations(cls: type) -> dict[str, object]:
    """The annotations that the class itself declares. On Python 3.14 and later
    (PEP 649/749) a class's `__dict__` holds no `__annotations__`; `annotationlib`
    reads them, with names not yet defined kept as forward references."""
    if sys.version_info >= (3, 14):
        import annotationlib

        return dict(
            annotationlib.get_annotations(cls, format=annotationlib.Format.FORWARDREF)
        )
    return dict(cls.__dict__.get("__annotations__", {}))


def _dataclass_field(default: object, metadata: Mapping[str, object]) -> Any:
    if default is MISSING:
        return dataclasses.field(metadata=metadata)
    if isinstance(default, (list, dict, set)):
        return dataclasses.field(
            default_factory=lambda: copy.deepcopy(default), metadata=metadata
        )
    return dataclasses.field(default=default, metadata=metadata)


def _check_built(instance: object) -> None:
    """Validate a schema instance that author code built."""
    if getattr(trusted, "depth", 0):
        return
    cls = type(instance)
    info = class_info(cls)
    if info.kind == "union":
        raise SchemaError(
            f"{cls.__name__} is a union: build one of its variants "
            f"({', '.join(v.__name__ for v in info.variants.values()) or 'none yet'})"
        )
    target = info.union if info.kind == "variant" else cls
    assert target is not None
    self_model(target).codec.check(instance)


@dataclass_transform(
    kw_only_default=True, frozen_default=True, field_specifiers=(field,)
)
class Struct(SchemaClass):
    """A base class for frozen, keyword-only schema structs.

    Subclass `Struct` to declare fields, and use `inline=True` for a type
    defined where it is used. A struct's docstring or `doc=` supplies its
    description. The class keyword `name` overrides the schema type name.

    Raises:
        SchemaError: If a constructed value violates the schema or the
            declaration is invalid.

    Examples:
        ```python
        import awere_sdk as sdk

        class Move(sdk.Struct):
            distance: int

        move = Move(distance=2)
        assert move.to_json() == {"distance": 2}
        ```
    """

    def __init_subclass__(
        cls,
        *,
        inline: bool = False,
        doc: str | None = None,
        name: str | None = None,
        **options: Any,
    ) -> None:
        super().__init_subclass__(**options)
        if any(
            base is not Struct and issubclass(base, Struct) for base in cls.__bases__
        ):
            raise SchemaPythonError(
                f"{qualified(cls)} subclasses a struct; a struct is never subclassed"
                " (use sdk.Union for variants)"
            )
        _prepare(cls, "struct", inline=inline, doc=doc, name=name)

    def __post_init__(self) -> None:
        _check_built(self)

    def encode(self) -> bytes:
        """Encode the instance as canonical JSON.

        Returns:
            Bytes with optional fields equal to their defaults omitted and
            objects represented by reference.

        Raises:
            SchemaError: If the instance violates its schema.
        """
        return _encode_instance(self)

    @classmethod
    def decode(cls, data: bytes, /) -> Self:
        """Decode and validate a JSON document.

        Args:
            data: UTF-8 JSON bytes in the AWERE JSON profile.

        Returns:
            An instance of this class, with defaults applied.

        Raises:
            ValueError: If the bytes cannot be parsed as AWERE JSON.
            SchemaError: If the JSON value violates the schema.
        """
        return _decode_instance(cls, data)

    def to_json(self) -> JsonValue:
        """Convert this instance to JSON.

        Returns:
            Fresh JSON containers with optional fields equal to their defaults omitted.

        Raises:
            SchemaError: If the value is invalid or the schema has an object position.
        """
        return _instance_to_json(self)

    @classmethod
    def from_json(cls, value: JsonValue, /) -> Self:
        """Decode a JSON value using this schema.

        Returns:
            An instance of this class, with defaults applied.

        Raises:
            SchemaError: If the value is invalid or the schema has an object position.
        """
        return _instance_from_json(cls, value)


@dataclass_transform(
    kw_only_default=True, frozen_default=True, field_specifiers=(field,)
)
class Union(SchemaClass):
    """A base class for tagged schema unions.

    Create a union by subclassing with `by=` set to the wire discriminator.
    Its fields are common to every variant. Create each variant by
    subclassing that union with `variant=` set to its tag.

    Raises:
        SchemaError: If the union base is instantiated or a constructed
            variant violates its schema.
    """

    def __init_subclass__(
        cls,
        *,
        by: str | None = None,
        variant: str | None = None,
        inline: bool = False,
        doc: str | None = None,
        name: str | None = None,
        **options: Any,
    ) -> None:
        super().__init_subclass__(**options)
        parents = [
            base
            for base in cls.__bases__
            if isinstance(base, type) and issubclass(base, Union)
        ]
        if parents == [Union]:
            if by is None or variant is not None:
                raise SchemaPythonError(
                    f"{qualified(cls)} is a union: declare it with by= (the member that"
                    ' names the variant), for example class U(sdk.Union, by="kind")'
                )
            info = _prepare(cls, "union", inline=inline, doc=doc, name=name)
            info.by = by
            return
        if len(parents) != 1:
            raise SchemaPythonError(f"{qualified(cls)} derives from several unions")
        parent = parents[0]
        parent_info = class_info(parent)
        if parent_info.kind != "union":
            raise SchemaPythonError(
                f"{qualified(cls)} subclasses the variant {parent.__name__}; a variant"
                " is never subclassed"
            )
        if variant is None or by is not None or inline or name is not None:
            raise SchemaPythonError(
                f"{qualified(cls)} is a variant of {parent.__name__}: declare it with"
                ' variant= only, for example class V(U, variant="v")'
            )
        if variant in parent_info.variants:
            raise SchemaPythonError(
                f"{parent.__name__} has two variants {variant!r}:"
                f" {parent_info.variants[variant].__name__} and {cls.__name__}"
            )
        info = _prepare(cls, "variant", inline=False, doc=doc, name=None)
        info.tag = variant
        info.union = parent
        info.by = parent_info.by
        parent_info.variants[variant] = cls
        defined_variants[0] += 1

    def __post_init__(self) -> None:
        _check_built(self)

    def encode(self) -> bytes:
        """Encode the instance as canonical JSON.

        Returns:
            Bytes with optional fields equal to their defaults omitted and
            objects represented by reference.

        Raises:
            SchemaError: If the instance violates its schema.
        """
        return _encode_instance(self)

    @classmethod
    def decode(cls, data: bytes, /) -> Self:
        """Decode and validate a JSON document.

        Args:
            data: UTF-8 JSON bytes in the AWERE JSON profile.

        Returns:
            An instance of the selected variant, with defaults applied.

        Raises:
            ValueError: If the bytes cannot be parsed as AWERE JSON.
            SchemaError: If the JSON value violates the schema.
        """
        return _decode_instance(cls, data)

    def to_json(self) -> JsonValue:
        """Convert this instance to JSON.

        Returns:
            Fresh JSON containers with optional fields equal to their defaults omitted.

        Raises:
            SchemaError: If the value is invalid or the schema has an object position.
        """
        return _instance_to_json(self)

    @classmethod
    def from_json(cls, value: JsonValue, /) -> Self:
        """Decode a JSON value using this schema.

        Returns:
            An instance of the selected variant, with defaults applied.

        Raises:
            SchemaError: If the value is invalid or the schema has an object position.
        """
        return _instance_from_json(cls, value)


# Roots --------------------------------------------------------------------------------


class Schema[T]:
    """A handle for a schema document and its optional root type.

    The `schema` decorator attaches a handle to a class. The `alias` and
    `library` factories return handles directly.
    """

    id: str
    version: str

    def __init__(
        self,
        id: str,
        version: str,
        *,
        root: object,
        kind: Literal["class", "alias", "library"],
        description: str | None = None,
        types: Sequence[object] = (),
        source_digest: str | None = None,
        root_doc: str | None = None,
    ) -> None:
        self.id = id
        self.version = version
        self.root = root
        self.kind = kind
        self.description = description
        self.types = tuple(types)
        self.source_digest = source_digest
        self.root_doc = root_doc
        self._model: Model | None = None
        self._model_variants = -1
        self.module: str | None = None
        """The module that defines the root (pack exports the roots of `<pkg>.schemas`)."""
        self._json = False
        """Whether this is the JSON form of the schema (`json_form`): values are JSON
        values, validated and kept as they are."""
        self._base: Schema[Any] | None = None
        self._default_namespace: str | None = None
        self._default_version = False

    def __repr__(self) -> str:
        return f"<schema {self.id} {self.version}>"

    def document(self) -> dict[str, JsonValue]:
        """Export the schema document.

        Returns:
            A fresh copy of the document in normal form.

        Raises:
            SchemaError: If the declaration cannot be exported.
        """
        return copy.deepcopy(model_of(self).document)

    def to_json(self, value: T, /) -> JsonValue:
        """Convert a value of this schema to JSON.

        Returns:
            Fresh JSON containers with optional fields equal to their defaults omitted.

        Raises:
            SchemaError: If the value is invalid or the schema has an object position.
        """
        no_objects(model_of(self), f"{self.id} {self.version}")
        return fresh(model_of(self).codec.to_value(value))

    def from_json(self, value: JsonValue, /) -> T:
        """Validate and decode JSON through this schema.

        Returns:
            The schema's Python value with defaults applied.

        Raises:
            SchemaError: If the value is invalid or the schema has an object position.
        """
        no_objects(model_of(self), f"{self.id} {self.version}")
        return cast(T, model_of(self).codec.from_value(normalized(value)))

    @property
    def digest(self) -> str:
        """The digest of the normalized schema document.

        Raises:
            SchemaError: If the declaration cannot be exported.
        """
        return model_of(self).schema.digest


@overload
def schema[C: type[Struct | Union]](cls: C, /) -> C: ...


@overload
def schema[C: type[Struct | Union]](
    *,
    id: str | None = None,
    version: str | None = None,
    description: str | None = None,
    inline: bool = False,
    root_doc: str | None = None,
    types: Sequence[object] = (),
    source_digest: str | None = None,
) -> Callable[[C], C]: ...


def schema[C: type[Struct | Union]](
    cls: C | None = None,
    /,
    *,
    id: str | None = None,
    version: str | None = None,
    description: str | None = None,
    inline: bool = False,
    root_doc: str | None = None,
    types: Sequence[object] = (),
    source_digest: str | None = None,
) -> C | Callable[[C], C]:
    """Decorate a struct or union as the root of a schema document.

    Args:
        cls: Class when used as a bare decorator.
        id: Schema identifier, defaulting to the namespace and kebab-case class name.
        version: Version of this schema document, defaulting to "1.0".
        description: Description of the whole document.
        inline: Whether the root is inline. Must match the class declaration.
        root_doc: Description attached to the root type position.
        types: Additional named types to export.
        source_digest: Digest of the originating schema for generated classes.

    Returns:
        A decorator that attaches the schema and returns the class unchanged.

    Raises:
        SchemaError: If the decorator is applied to a variant, a class
            that already has a schema, or a class with a different inline setting.

    Examples:
        ```python
        import awere_sdk as sdk

        @sdk.schema(id="example.move", version="1.0")
        class Move(sdk.Struct):
            distance: int
        ```
    """

    def mark(cls: C) -> C:
        info = class_info(cls)
        if info.kind == "variant":
            raise SchemaPythonError(
                f"{qualified(cls)} is a variant; make its union {info.union and info.union.__name__} the root"
            )
        if inline != info.inline:
            raise SchemaPythonError(
                f"@sdk.schema(inline={inline}) on {qualified(cls)}, which is declared"
                f" with inline={info.inline}: give inline=True on both or on neither"
            )
        if _ROOT in cls.__dict__:
            raise SchemaPythonError(f"{qualified(cls)} is the root of two schemas")
        handle: Schema[Any] = Schema(
            id if id is not None else default_schema_id(cls),
            version if version is not None else "1.0",
            root=cls,
            kind="class",
            description=description,
            types=types,
            source_digest=source_digest,
            root_doc=root_doc,
        )
        handle.module = cls.__module__
        if id is None:
            handle._default_namespace = handle.id.rsplit(".", 1)[0]
        handle._default_version = version is None
        setattr(cls, _ROOT, handle)
        _mark_schema_root(cls.__module__)
        return cls

    return mark if cls is None else mark(cls)


def alias[T](
    id: str,
    version: str,
    root: TypeForm[T],
    /,
    *,
    description: str | None = None,
    types: Sequence[object] = (),
    source_digest: str | None = None,
) -> Schema[T]:
    """Publish a type expression as the root of a schema document.

    Args:
        id: Schema identifier in the publisher's namespace.
        version: Schema version written as `major.minor`.
        root: Type expression such as a scalar, collection or named alias.
            Use `schema` for a struct or union root class.
        description: Description of the document.
        types: Additional named types to export.
        source_digest: Digest of the originating schema for generated bindings.

    Returns:
        A handle for the schema of the root expression.
    """
    handle: Schema[T] = Schema(
        id,
        version,
        root=root,
        kind="alias",
        description=description,
        types=types,
        source_digest=source_digest,
    )
    scope = sys._getframe(1).f_globals
    handle.module = scope.get("__name__")
    scope[_DECLARED_ROOT] = True
    if handle.module is not None:
        _mark_schema_root(handle.module)
    return handle


def library(
    id: str,
    version: str,
    /,
    *,
    types: Sequence[object],
    description: str | None = None,
    source_digest: str | None = None,
) -> Schema[None]:
    """Publish named types in a schema document with no root.

    Args:
        id: Schema identifier in the publisher's namespace.
        version: Schema version written as `major.minor`.
        types: Named types exported for use by other schema documents.
        description: Description of the document.
        source_digest: Digest of the originating schema for generated bindings.
    """
    handle: Schema[None] = Schema(
        id,
        version,
        root=None,
        kind="library",
        description=description,
        types=types,
        source_digest=source_digest,
    )
    handle.module = sys._getframe(1).f_globals.get("__name__")
    return handle


def validate_json(root: object, value: JsonValue) -> JsonValue:
    """`value` validated against the schema of the root `root`, with the defaults
    applied (the SDK's own check; authors validate through schema classes, or with
    `awere schema validate`).

    Raises:
        SchemaError: The value does not conform; `pointer` locates the fault.
    """
    handle = root_of(root)
    if handle is None:
        raise SchemaError(f"{root!r} is not a schema root")
    try:
        return validate_type(
            model_of(handle).schema, model_of(handle).schema.resolve(), value
        )
    except ValidationError as error:
        raise SchemaError(
            f"the value does not conform to {handle.id} {handle.version} at"
            f" {error.pointer or '/'}: {error.reason}",
            error.pointer,
        ) from None


def root_of(item: object) -> Schema[Any] | None:
    """The schema of a root: a class with `@sdk.schema`, or a `Schema`; else None."""
    if isinstance(item, Schema):
        return item
    if isinstance(item, type):
        found = item.__dict__.get(_ROOT)
        if isinstance(found, Schema):
            return found
    return None


def model_of(schema: Schema[Any]) -> Model:
    """The model of a schema (its document, parsed schema and codecs; internal: the
    exported model is not part of the public API). A JSON form shares its base's."""
    if schema._base is not None:
        return model_of(schema._base)
    if schema._model is None or schema._model_variants != defined_variants[0]:
        variants = defined_variants[0]
        schema._model = export_model(schema)
        schema._model_variants = variants
    return schema._model


def codec_of(schema: Schema[Any]) -> Codec:
    """What converts values for this schema: instances of its classes, or, for the
    JSON form, JSON values."""
    return model_of(schema).json_codec if schema._json else model_of(schema).codec


def json_form(schema: Schema[Any]) -> Schema[JsonValue]:
    """This schema as the JSON form of its values (`json=True` ports and a
    `sdk.JsonValue` configuration): the same document, values validated and kept as
    JSON.

    Raises:
        SchemaError: The schema has an object position, so it has no JSON form.
    """
    if schema._json:
        return cast("Schema[JsonValue]", schema)
    no_objects(model_of(schema), f"{schema.id} {schema.version}")
    view = copy.copy(schema)
    view._json = True
    view._base = schema
    return cast("Schema[JsonValue]", view)


def base_of(schema: Schema[Any]) -> Schema[Any]:
    """The schema that a JSON form is a view of; any other schema itself."""
    return schema._base or schema


def _instance_to_json(instance: object) -> JsonValue:
    codec, location = _instance_codec(type(instance))
    no_objects(codec.model, codec.model.label)
    return fresh(codec.to_value(instance, location))


def _instance_from_json[T](cls: type[T], value: JsonValue) -> T:
    codec, _ = _instance_codec(cls)
    no_objects(codec.model, codec.model.label)
    try:
        data = canonical_bytes(value)
    except (TypeError, ValueError) as error:
        raise SchemaError(f"the value is not a portable JSON value ({error})") from None
    return _decode_instance(cls, data)


def _instance_codec(cls: type) -> tuple[Codec, str]:
    handle = root_of(cls)
    info = class_info(cls)
    if handle is None and info.kind == "variant":
        assert info.union is not None
        handle = root_of(info.union)
        if handle is None:
            return self_model(info.union).codec, "/root"
    if handle is None:
        return self_model(cls).codec, "/root"
    return model_of(handle).codec, "/root"


def _encode_instance(instance: object) -> bytes:
    codec, location = _instance_codec(type(instance))
    return canonical_bytes(references(codec.to_value(instance, location)))


def _decode_instance[T](cls: type[T], data: bytes) -> T:
    codec, location = _instance_codec(cls)
    result = codec.from_value(parse_json_bytes(data), location)
    if not isinstance(result, cls):
        raise SchemaError(
            f"the value is a {type(result).__name__}, not a {cls.__name__}"
        )
    return result
