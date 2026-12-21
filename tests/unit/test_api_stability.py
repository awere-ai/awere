"""Enforce complete stable and bounded expert API compatibility."""

from __future__ import annotations

import ast
import base64
import importlib
import inspect
import json
import sys
import types
import typing
import zlib
from collections.abc import Mapping
from dataclasses import MISSING, fields, is_dataclass
from decimal import Decimal
from enum import Enum
from fractions import Fraction
from pathlib import Path
from typing import TypeAliasType, cast, get_args, get_origin, get_type_hints

from tests.unit.api_baseline import (
    OPEN_ANNOTATION_MODULES,
    STABLE_MODULES,
)
from tests.unit.api_snapshot_0_9 import API_SNAPSHOT_ENCODED_0_9


class _TypeFormStandIn[T]:
    """`typing_extensions.TypeForm` (PEP 747), which the SDK imports for type checkers
    only; it makes the annotations that name it resolve."""


_TypeFormStandIn.__name__ = _TypeFormStandIn.__qualname__ = "TypeForm"
_TypeFormStandIn.__module__ = "typing_extensions"


def _owner(target: object) -> type[object] | None:
    """The class whose body defines the function `target`, if it is a method."""
    qualified = getattr(target, "__qualname__", "")
    module = sys.modules.get(getattr(target, "__module__", ""))
    parts = qualified.split(".")[:-1]
    if module is None or not parts or "<locals>" in parts:
        return None
    found: object = module
    for part in parts:
        found = getattr(found, part, None)
    return found if isinstance(found, type) else None


def _hints(target: object) -> dict[str, object]:
    """`get_type_hints` with the type parameters (`class In[T]`) of the owner class
    and its bases in scope, which a method's own annotations name."""
    owner = target if isinstance(target, type) else _owner(target)
    names: dict[str, object] = {"TypeForm": _TypeFormStandIn}
    # `testing` names the run layer for type checkers only (a bundle omits `_runs`).
    from awere_sdk import runs

    names.update(Experiment=runs.Experiment, RunResult=runs.RunResult)
    # The httpx transports name the context protocols for type checkers only.
    from awere_sdk import Context, TaskContext

    names.update(Context=Context, TaskContext=TaskContext)
    # Older 3.12 builds also need the function's own PEP 695 parameters.
    for scope in (target, *(owner.__mro__ if owner is not None else ())):
        for parameter in getattr(scope, "__type_params__", ()):
            names.setdefault(parameter.__name__, parameter)
    return get_type_hints(target, localns=names)


# The internal run layer exposes this selector as a type of Rebind.component.
_REVIEWED_EXPORTS = {"awere.runs": ("ComponentName",)}


def _modules() -> tuple[types.ModuleType, ...]:
    return tuple(
        importlib.import_module(name) for name in (*STABLE_MODULES, *_REVIEWED_EXPORTS)
    )


def _exports(module: types.ModuleType) -> tuple[str, ...]:
    public = tuple(cast(tuple[str, ...] | list[str], module.__all__))
    selected = _REVIEWED_EXPORTS.get(module.__name__)
    return (
        public
        if selected is None
        else tuple(name for name in public if name in selected)
    )


def _paths() -> tuple[dict[int, str], set[object]]:
    aliases: dict[int, list[str]] = {}
    values: set[object] = set()
    for module in _modules():
        for name in _exports(module):
            value = getattr(module, name)
            try:
                values.add(value)
            except TypeError:
                pass
            aliases.setdefault(id(value), []).append(f"{module.__name__}.{name}")
    paths: dict[int, str] = {}
    preference = (
        "awere.runs.",
        "awere_sdk.",
        "awere_sdk.canonical.",
        "awere.",
    )
    for identity, names in aliases.items():
        paths[identity] = min(
            names,
            key=lambda name: (
                next(
                    index
                    for index, prefix in enumerate(preference)
                    if name.startswith(prefix)
                ),
                name,
            ),
        )
    return paths, values


def _annotation(
    value: object, paths: Mapping[int, str], active: tuple[int, ...] = ()
) -> object:
    path = paths.get(id(value))
    if path is not None:
        return ("stable", path)
    if value is None or value is types.NoneType:
        return ("builtin", "None")
    if value is Path:
        # Python 3.13 defines the public pathlib.Path in pathlib._local.
        return ("type", "pathlib", "Path")
    if isinstance(value, typing.TypeVar):
        return ("typevar", value.__name__)
    if isinstance(value, TypeAliasType):
        if id(value) in active:  # a recursive alias refers to itself
            return ("alias-ref", value.__module__, value.__name__)
        return (
            "alias",
            value.__module__,
            value.__name__,
            _annotation(value.__value__, paths, (*active, id(value))),
        )
    origin = get_origin(value)
    # Python 3.14 gives both spellings of a union the same origin.
    if origin is types.UnionType or origin is typing.Union:
        return (
            "union",
            tuple(_annotation(arg, paths, active) for arg in get_args(value)),
        )
    if origin is not None:
        return (
            "generic",
            _annotation(origin, paths, active),
            tuple(_annotation(argument, paths, active) for argument in get_args(value)),
        )
    if isinstance(value, type):
        return ("type", value.__module__, value.__qualname__)
    return ("special", str(value))


def _default(value: object, paths: Mapping[int, str]) -> object:
    if value is inspect.Parameter.empty or value is MISSING:
        return ("required",)
    if value == sys.executable:  # a default that names the running interpreter
        return "<sys.executable>"
    if value is None or type(value) in (bool, int, float, str):
        return value
    if repr(value) == "<factory>":  # a dataclass default_factory in a signature
        return ("factory",)
    if isinstance(value, bytes):
        return ("bytes", value.hex())
    if isinstance(value, Fraction):
        return ("rational", str(value))
    if isinstance(value, Decimal):
        return ("decimal", str(value))
    if isinstance(value, Enum):
        return (
            "enum",
            paths.get(id(type(value)), type(value).__qualname__),
            value.name,
            value.value,
        )
    if isinstance(value, Mapping):
        return (
            "mapping",
            tuple((key, _default(item, paths)) for key, item in value.items()),
        )
    if isinstance(value, (tuple, list)):
        return ("sequence", tuple(_default(item, paths) for item in value))
    if isinstance(value, (set, frozenset)):
        return (
            "set",
            tuple(sorted((_default(item, paths) for item in value), key=str)),
        )
    if is_dataclass(value) and not isinstance(value, type):
        return (
            "record",
            paths.get(
                id(type(value)),
                f"{type(value).__module__}.{type(value).__qualname__}",
            ),
            tuple(
                (field.name, _default(getattr(value, field.name), paths))
                for field in fields(value)
            ),
        )
    path = paths.get(id(value))
    if path is not None:
        return ("stable", path)
    raise AssertionError(f"unsupported public default: {value!r}")


def _signature(
    value: object,
    path: str,
    paths: Mapping[int, str],
) -> tuple[object, ...]:
    if inspect.isclass(value) and getattr(value, "_is_protocol", False):
        return ((), ("builtin", "None"))  # a protocol has no constructor to call
    if (
        inspect.isclass(value)
        and issubclass(value, BaseException)
        and value.__init__ is Exception.__init__
        and value.__new__ is Exception.__new__
    ):
        # Record the inherited Exception constructor independently of introspection.
        return (
            (("args", "VAR_POSITIONAL", ("builtin", "object"), ("required",)),),
            ("builtin", "None"),
        )
    target = value.__init__ if inspect.isclass(value) else value
    hints = _hints(target)
    signature = inspect.signature(cast(typing.Callable[..., object], value))
    parameters = []
    for parameter in signature.parameters.values():
        # A value made only by the library has a private factory, not private arguments.
        assert not parameter.name.startswith("_"), f"{path}.{parameter.name} is private"
        if parameter.name in {"self", "cls"}:
            parameters.append(
                (
                    parameter.name,
                    parameter.kind.name,
                    ("receiver",),
                    _default(parameter.default, paths),
                )
            )
            continue
        annotation = hints.get(parameter.name)
        assert annotation is not None, f"{path}.{parameter.name} lacks an annotation"
        parameters.append(
            (
                parameter.name,
                parameter.kind.name,
                _annotation(annotation, paths),
                _default(parameter.default, paths),
            )
        )
    if inspect.isclass(value):
        result = types.NoneType
    else:
        assert "return" in hints, f"{path} lacks a return annotation"
        result = hints["return"]
    return (tuple(parameters), _annotation(result, paths))


def _defining_class(value: type[object], name: str) -> type[object] | None:
    return next((owner for owner in value.__mro__ if name in vars(owner)), None)


def _public_members(value: type[object]) -> tuple[tuple[str, object], ...]:
    result = []
    for name in dir(value):
        if name.startswith("_"):
            continue
        owner = _defining_class(value, name)
        if owner is None or not owner.__module__.startswith("awere"):
            continue
        raw = inspect.getattr_static(value, name)
        member: object | None = None
        if isinstance(raw, (classmethod, staticmethod)):
            member = getattr(value, name)
        elif isinstance(raw, property):
            member = raw.fget
        elif inspect.isfunction(raw):
            member = getattr(value, name)
        if member is not None:
            result.append((name, member))
    return tuple(result)


def _factory(value: object, paths: Mapping[int, str]) -> object:
    path = paths.get(id(value))
    if path is not None:
        return ("stable", path)
    return (
        "callable",
        getattr(value, "__module__", ""),
        getattr(value, "__qualname__", ""),
    )


def _snapshot() -> dict[str, object]:
    paths, _ = _paths()
    exports = {module.__name__: _exports(module) for module in _modules()}
    signatures: dict[str, object] = {}
    dataclasses: dict[str, object] = {}
    enums: dict[str, object] = {}
    typeddicts: dict[str, object] = {}
    class_variables: dict[str, object] = {}
    origins: dict[str, object] = {}
    seen: set[int] = set()
    for module in _modules():
        for name in _exports(module):
            value = getattr(module, name)
            path = paths[id(value)]
            # Type aliases gained __qualname__ in 3.15. Their declared name is stable.
            origins[f"{module.__name__}.{name}"] = (
                getattr(value, "__module__", None),
                value.__name__
                if isinstance(value, TypeAliasType)
                else getattr(value, "__qualname__", None),
                path,
            )
            if id(value) in seen:
                continue
            seen.add(id(value))
            if typing.is_typeddict(value):
                typeddicts[path] = (
                    sorted(getattr(value, "__required_keys__", ())),
                    tuple(
                        (key, _annotation(annotation, paths))
                        for key, annotation in _hints(value).items()
                    ),
                )
                continue
            if inspect.isfunction(value) or (
                inspect.isclass(value) and not issubclass(value, Enum)
            ):
                signatures[path] = _signature(value, path, paths)
            if inspect.isclass(value):
                for member_name, annotation in _hints(value).items():
                    if (
                        not member_name.startswith("_")
                        and get_origin(annotation) is typing.ClassVar
                    ):
                        class_variables[f"{path}.{member_name}"] = (
                            _annotation(get_args(annotation)[0], paths),
                            _default(getattr(value, member_name), paths),
                        )
                for member_name, member in _public_members(value):
                    signatures[f"{path}.{member_name}"] = _signature(
                        member, f"{path}.{member_name}", paths
                    )
                if is_dataclass(value):
                    dataclasses[path] = tuple(
                        (
                            field.name,
                            _annotation(_hints(value)[field.name], paths),
                            (
                                ("factory", _factory(field.default_factory, paths))
                                if field.default_factory is not MISSING
                                else _default(field.default, paths)
                            ),
                        )
                        for field in fields(value)
                        if not field.name.startswith("_")
                    )
                if issubclass(value, Enum):
                    enums[path] = tuple((member.name, member.value) for member in value)
    return {
        "exports": exports,
        "origins": origins,
        "signatures": signatures,
        "dataclasses": dataclasses,
        "enums": enums,
        "typeddicts": typeddicts,
        "class_variables": class_variables,
    }


def _walk_annotation(
    value: object,
    path: str,
    stable: set[object],
    seen: set[int] | None = None,
) -> None:
    if seen is None:
        seen = set()
    if id(value) in seen:
        return
    seen.add(id(value))
    if value is typing.Any:
        raise AssertionError(f"{path} exposes Any")
    if value is object:
        raise AssertionError(f"{path} exposes vague object")
    if isinstance(value, TypeAliasType):
        assert value in stable, f"{path} exposes an unstable alias"
        _walk_annotation(value.__value__, path, stable, seen)
        return
    if isinstance(value, type) and value.__module__.startswith("awere"):
        assert value in stable, f"{path} exposes {value!r} without a stable path"
    origin = get_origin(value)
    if origin is not None:
        _walk_annotation(origin, path, stable, seen)
    for argument in get_args(value):
        _walk_annotation(argument, path, stable, seen)


def test_complete_stable_api_matches_reviewed_baseline() -> None:
    expected = json.loads(
        zlib.decompress(base64.b85decode(API_SNAPSHOT_ENCODED_0_9)).decode()
    )
    observed = json.loads(
        json.dumps(_snapshot(), sort_keys=True, separators=(",", ":"))
    )
    assert observed == expected


def test_experiment_hooks_are_private_in_the_run_layer() -> None:
    from awere import runs

    assert "NameIndex" not in runs.__all__
    for function in (runs.plan, runs.start, runs.rerun):
        assert {"check_lock", "read_index"}.isdisjoint(
            inspect.signature(function).parameters
        )


def test_reviewed_export_module_origins_are_importable() -> None:
    for module in _modules():
        for name in _exports(module):
            origin = getattr(getattr(module, name), "__module__", None)
            if isinstance(origin, str):
                importlib.import_module(origin)


def open_boundaries() -> list[str]:
    """The annotations of the stable API that expose `Any`, a vague `object` or a type
    without a stable path."""
    paths, stable = _paths()
    seen: set[tuple[int, str]] = set()
    found: set[str] = set()
    for module in _modules():
        if (
            module.__name__ not in STABLE_MODULES
            or module.__name__ in OPEN_ANNOTATION_MODULES
        ):
            continue
        for name in _exports(module):
            value = getattr(module, name)
            path = paths[id(value)]
            targets: list[tuple[str, object]] = []
            if typing.is_typeddict(value):
                for key, annotation in _hints(value).items():
                    try:
                        _walk_annotation(annotation, f"{path}.{key}", stable)
                    except AssertionError as error:
                        found.add(str(error).splitlines()[0])
                continue
            if inspect.isfunction(value) or inspect.isclass(value):
                targets.append(
                    (path, value.__init__ if inspect.isclass(value) else value)
                )
            if inspect.isclass(value):
                targets.extend(
                    (f"{path}.{name}", member)
                    for name, member in _public_members(value)
                )
            for target_path, target in targets:
                marker = (id(target), target_path)
                if marker in seen:
                    continue
                seen.add(marker)
                for parameter, annotation in _hints(target).items():
                    try:
                        _walk_annotation(
                            annotation, f"{target_path}.{parameter}", stable
                        )
                    except AssertionError as error:
                        found.add(str(error).splitlines()[0])
    return sorted(found)


def test_all_stable_annotations_resolve_normally_and_are_closed() -> None:
    """Check that annotations resolve to supported types, aliases and type variables.

    The closure check rejects `Any`, bare `object` and unexported types or aliases.
    The snapshot records the annotations of `OPEN_ANNOTATION_MODULES` without
    checking closure because those SDK modules use generic value types.
    """
    assert open_boundaries() == []


def test_the_values_unit_does_not_import_framework_implementation_layers() -> None:
    root = Path(__file__).parents[2] / "src" / "awere" / "values"
    forbidden = ("awere.assembly", "awere.runtime", "awere.storage", "awere.process")
    paths = list(root.glob("*.py"))
    assert paths
    for path in paths:
        tree = ast.parse(path.read_text())
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module is not None:
                assert not node.module.startswith(forbidden), (path, node.module)


def encoded_snapshot() -> str:
    """Encode the current public Python API in the snapshot's format."""
    document = json.dumps(_snapshot(), sort_keys=True, separators=(",", ":"))
    return base64.b85encode(zlib.compress(document.encode(), 9)).decode()


if __name__ == "__main__":
    # `uv run python -m tests.unit.test_api_stability` prints the encoded baseline.
    print(encoded_snapshot())
