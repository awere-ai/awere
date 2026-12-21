"""The declarations of a component class: their checks at class creation, and what
they come to (S2 2.3).

The declaration types themselves (`sdk.In`, `sdk.Out`, `sdk.Request`, `sdk.Serve`,
`sdk.Timer`, `sdk.Credential`, `sdk.Data`), their descriptor bases and bound forms, and
`sdk.Component` are the author's API and live in `awere_sdk._component` (the API
stability test pins their module, and the base `_Declaration` in the bound types'
constructors). Its `declare` runs the phases in their order when a component class is
created and keeps the steps that tell the declaration types apart or read
`Component[C, S]` (the configuration checks). This module may not import them (the
SDK's module graph is acyclic): it works on the values the declarations carry, and a
check that must recognise a declaration takes the base type from `declare`. It holds:

- the rules of names, mounts and port schemas that the declaration types apply;
- the checks of a whole class (reserved names, handlers, task mode,
  data mounts, snapshot and output directories);
- `Declared`, the declarations of a class as the SDK reads them: the internal interface
  from which the manifest, `hello`, the engine, the tasks and the test driver work.
  `declared_of` returns it; `PortDecl`, `CredentialNeed`, `DataEntry` and
  `ImageEntry` name what its members provide.
"""

from __future__ import annotations

import inspect
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import FunctionType
from typing import Any, Literal, Protocol

from awere_sdk._errors import AuthorError, DeclarationError, SchemaPythonError
from awere_sdk._schemas import Schema, has_objects, json_form, model_of, root_of
from awere_sdk._schemas.declarations import default_schema_id
from awere_sdk.canonical import JsonValue

# What a class's declarations come to ------------------------------------------------


@dataclass(frozen=True)
class PortDecl:
    """A port of the class: its wire name, direction, role and schema."""

    name: str
    direction: Literal["in", "out"]
    role: str
    schema: Schema[Any]


class CredentialNeed(Protocol):
    """A credential need of the class (`sdk.Credential`)."""

    @property
    def name(self) -> str: ...
    @property
    def use(self) -> str: ...
    def document(self) -> dict[str, JsonValue]:
        """The manifest's credential need."""
        ...


class DataEntry(Protocol):
    """A data entry of the class (`sdk.Data`)."""

    @property
    def name(self) -> str: ...
    @property
    def mount(self) -> str: ...
    @property
    def mode(self) -> str: ...
    @property
    def bound(self) -> bool: ...
    @property
    def optional(self) -> bool: ...
    def document(self) -> dict[str, JsonValue]:
        """The manifest's data entry."""
        ...


class ImageEntry(Protocol):
    """The image of the class (`sdk.Image`)."""

    def document(self) -> dict[str, JsonValue]:
        """The manifest's `image` member."""
        ...


@dataclass
class Declared:
    """The declarations of a component class, read when the class is created
    (`declared_of`)."""

    ports: dict[str, PortDecl] = field(default_factory=dict)
    handlers: dict[str, tuple[str, str]] = field(default_factory=dict)
    """Input port -> (method name, kind: input, reply or request)."""
    reply_ports: dict[str, str] = field(default_factory=dict)
    """A served request port -> its reply port."""
    request_ports: dict[str, str] = field(default_factory=dict)
    """A reply port -> its request port."""
    timers: dict[str, str | None] = field(default_factory=dict)
    credentials: dict[str, CredentialNeed] = field(default_factory=dict)
    data: dict[str, DataEntry] = field(default_factory=dict)
    own_advance: bool = False
    coroutines: frozenset[str] = frozenset()
    """The coroutine handlers (`async def`) and the `@sdk.task` methods: each call is a task."""
    spawn_targets: dict[str, FunctionType] = field(default_factory=dict)
    """Methods declared with `@sdk.task`, keyed by their name in a snapshot."""
    task_mode: str = "serial"
    image: ImageEntry | None = None
    snapshot_directories: tuple[str, ...] = ()
    output_directories: tuple[str, ...] = ()


DECLARED = "__awere_component__"
"""The attribute under which a component class keeps its `Declared`."""


def declared_of(cls: type) -> Declared:
    """The declarations of the component class `cls`."""
    found = cls.__dict__.get(DECLARED)
    if not isinstance(found, Declared):
        raise AuthorError(f"{cls.__name__} is not an sdk.Component class")
    return found


# The rules the declaration types apply ----------------------------------------------

PORT_NAME = re.compile(r"[A-Za-z][A-Za-z0-9_-]*", re.ASCII)
DATA_NAME = re.compile(r"[a-z][a-z0-9-]*", re.ASCII)


def mount_problem(mount: str) -> str | None:
    """Why `mount` is not a mount location, or None: a relative path without `.`,
    `..` or empty segments, or such a path after a leading `/` (absolute)."""
    if not mount or "\0" in mount or "\\" in mount:
        return "the mount is empty or holds a NUL or a backslash"
    relative = mount[1:] if mount.startswith("/") else mount
    if any(part in ("", ".", "..") for part in relative.split("/")):
        return "the mount path has an empty, '.' or '..' segment"
    return None


def _schema(item: object, what: str) -> Schema[Any]:
    found = root_of(item)
    if found is None:
        decorator = "@sdk.schema"
        if isinstance(item, type):
            try:
                decorator += f" (id {default_schema_id(item)}, version 1.0)"
            except SchemaPythonError:
                decorator += "(id=...)"
        raise AuthorError(
            f"{what}: {item!r} is not a schema root; decorate the class with"
            f" {decorator} or use sdk.alias(...)"
        )
    if found.kind == "library":
        raise AuthorError(f"{what}: {found} has no root, so it types no value")
    return found


def port_schema(item: object, what: str, json: bool) -> Schema[Any]:
    """The schema of a port: the form of its values is the schema class's, or, with
    `json=True`, the JSON form."""
    found = _schema(item, what)
    if not isinstance(json, bool):
        raise AuthorError(f"{what}: json is True or False, not {json!r}")
    if not json:
        return found
    if has_objects(model_of(found).document):
        raise DeclarationError(
            f"{what}(..., json=True): the schema {found.id} {found.version} has an"
            " object position",
            "a port with object positions takes the schema class; drop json=True",
        )
    return json_form(found)


# The checks of a class --------------------------------------------------------------
#
# `awere_sdk._component.declare` runs them, with the reading of each declaration type,
# in the order that fixes the refusal an author sees first.

_RESERVED = {
    "_awere_data_paths": "holds the SDK's data directories for the current attempt",
    "config": "is the SDK's self.config, the configuration in force",
    "state": "is the SDK's self.state, the state a snapshot captures",
}
"""Attributes that the SDK sets on a component: a declaration of the same name would
be shadowed by the value the SDK assigns."""


def declarations_of[D](cls: type, declaration: type[D]) -> dict[str, D]:
    """The declarations (instances of `declaration`) of a class by attribute, bases
    first; a subclass's attribute replaces the one it overrides, in that one's place."""
    declarations: dict[str, D] = {}
    for base in reversed(cls.__mro__):
        for attribute, value in base.__dict__.items():
            if isinstance(value, declaration):
                declarations[attribute] = value
            else:
                declarations.pop(attribute, None)
    return declarations


def check_reserved(cls: type, attribute: str) -> None:
    """Refuse a declaration on an attribute that the SDK sets (`_RESERVED`)."""
    if attribute in _RESERVED:
        raise DeclarationError(
            f"{cls.__qualname__}.{attribute} is a declaration named {attribute!r},"
            f" which {_RESERVED[attribute]}",
            "give the declaration another attribute name; name= still gives it the"
            f" wire name {attribute!r}",
        )


def claim(cls: type, registry: Mapping[str, object], name: str, what: str) -> None:
    """Refuse a declaration without a name, or with a name that `registry` holds."""
    if not name:
        raise AuthorError(f"{cls.__qualname__}: a {what} has no name")
    if name in registry:
        raise AuthorError(f"{cls.__qualname__}: two {what}s are named {name!r}")


def read_timer(
    cls: type, declared: Declared, attribute: str, name: str, handler: str | None
) -> None:
    """The timer `name` and the name of its handler method (None: no handler)."""
    claim(cls, declared.timers, name, "timer")
    if name.startswith("~") or "/" in name:
        raise AuthorError(
            f"{cls.__qualname__}.{attribute}: a timer's name has no '/' and"
            " does not start with '~'"
        )
    declared.timers[name] = handler


def read_data(cls: type, declared: Declared, attribute: str, item: DataEntry) -> None:
    """The data entry `item`; its name is [a-z][a-z0-9-]*."""
    claim(cls, declared.data, item.name, "data entry")
    if DATA_NAME.fullmatch(item.name) is None:
        raise AuthorError(
            f"{cls.__qualname__}.{attribute}: the data entry's name"
            f" {item.name!r} is not [a-z][a-z0-9-]*; give name="
        )
    declared.data[item.name] = item


def add_handler(declared: Declared, port: str, handler: str | None, kind: str) -> None:
    """Enter the name of the handler method of the input port `port` (None: none)."""
    declared.handlers[port] = (handler or "", kind)


def check_mounts(cls: type, declared: Declared) -> None:
    """Refuse two data entries mounted one inside the other."""
    entries = sorted(declared.data.values(), key=lambda d: d.name)
    for index, entry in enumerate(entries):
        for other in entries[:index]:
            if entry.mount.startswith("/") != other.mount.startswith("/"):
                continue
            first, second = entry.mount.split("/"), other.mount.split("/")
            shorter = min(len(first), len(second))
            if first[:shorter] == second[:shorter]:
                raise AuthorError(
                    f"{cls.__qualname__}: the data entries {other.name} and"
                    f" {entry.name} are mounted inside one another ({other.mount},"
                    f" {entry.mount})"
                )


def read_directories(cls: type, declared: Declared, declaration: type) -> None:
    """The snapshot and output directories of a class (S2 2.3 items 10 and 12). An
    attribute of these names that is a `declaration` (a port named
    `snapshot_directories`) is the author's own and declares no directories."""
    absolute_rw = [
        entry.mount for entry in declared.data.values() if entry.mode == "rw"
    ]
    snapshot = _directories(cls, "snapshot_directories", absolute_rw, declaration)
    output = _directories(cls, "output_directories", absolute_rw, declaration)
    if snapshot is not None:
        declared.snapshot_directories = snapshot
    if output is not None:
        declared.output_directories = output
    for inner in output or ():
        for outer in snapshot or ():
            if inner == outer:
                raise AuthorError(
                    f"{cls.__qualname__}: {inner!r} is both a snapshot directory and"
                    " an output directory"
                )
            if inner.startswith(outer + "/") or outer.startswith(inner + "/"):
                raise AuthorError(
                    f"{cls.__qualname__}: the output directory {inner!r} and the"
                    f" snapshot directory {outer!r} lie one inside the other"
                )


def _directories(
    cls: type, name: str, absolute_rw: list[str], declaration: type
) -> tuple[str, ...] | None:
    """The checked paths of a directory declaration, or None when the class declares none
    (or the attribute is a port's own)."""
    found = getattr(cls, name, ())
    if isinstance(found, declaration):
        return None
    if isinstance(found, str) or not isinstance(found, (tuple, list)):
        raise AuthorError(
            f"{cls.__qualname__}.{name} is a tuple of directories, such"
            f' as ("workspace",), not {found!r}'
        )
    seen: list[str] = []
    for item in found:
        problem = mount_problem(item) if isinstance(item, str) else "it is no text"
        if problem is not None:
            raise AuthorError(f"{cls.__qualname__}.{name} {item!r}: {problem}")
        if item.startswith("/") and not any(
            item == mount or item.startswith(mount + "/")
            for mount in absolute_rw
            if mount.startswith("/")
        ):
            raise AuthorError(
                f"{cls.__qualname__}.{name} {item!r} is absolute, and"
                " lies at or below no absolute sdk.Data mount with mode 'rw'; use a"
                " path relative to the working directory"
            )
        if item in seen:
            raise AuthorError(f"{cls.__qualname__}.{name} names {item!r} twice")
        seen.append(item)
    for inner in seen:
        for outer in seen:
            if inner != outer and inner.startswith(outer + "/"):
                raise AuthorError(
                    f"{cls.__qualname__}.{name}: {inner!r} lies inside {outer!r}"
                )
    return tuple(seen)


_LIFECYCLE = ("initialize", "restore", "snapshot", "advance", "close")


def _read_tasks(cls: type, declared: Declared, handlers: set[str]) -> None:
    """Read effective attributes without binding descriptors on the component."""
    for name, member in declarations_of(cls, object).items():
        method = (
            member.__func__
            if isinstance(member, (staticmethod, classmethod))
            else member
        )
        if not isinstance(method, FunctionType):
            continue
        if not (
            getattr(method, "__awere_task__", False)
            or getattr(member, "__awere_task__", False)
        ):
            continue
        where = f"{cls.__qualname__}.{name}"
        if name in handlers:
            raise DeclarationError(
                f"{where} is already a port or timer handler",
                "remove @sdk.task and declare a separate method for ctx.spawn",
            )
        if member is not method or not inspect.iscoroutinefunction(method):
            raise DeclarationError(
                f"{where} is marked with @sdk.task",
                "use async def for an instance method or remove @sdk.task",
            )
        parameters = inspect.signature(method).parameters.values()
        if len(parameters) != 3 or any(
            p.kind not in (p.POSITIONAL_ONLY, p.POSITIONAL_OR_KEYWORD)
            for p in parameters
        ):
            raise DeclarationError(
                f"{where} has the wrong parameters for @sdk.task",
                "define three positional parameters (self, ctx, value)",
            )
        declared.spawn_targets[name] = method


def check_tasks(cls: type, declared: Declared, mode: object) -> None:
    """The task mode and the coroutine handlers of a class, and what they rule out."""
    if mode is None:
        # A class that does not name the mode keeps its component base's.
        mode = next(
            (
                found.task_mode
                for base in cls.__mro__[1:]
                if (found := base.__dict__.get(DECLARED)) is not None
            ),
            "serial",
        )
    if mode not in ("serial", "concurrent"):
        raise DeclarationError(
            f"{cls.__qualname__} has the task mode tasks={mode!r}",
            "name the mode with the class keyword tasks='serial' (the default) or"
            " tasks='concurrent': class Agent(sdk.Component[C, S], tasks='concurrent')",
        )
    for name in _LIFECYCLE:
        if inspect.iscoroutinefunction(getattr(cls, name, None)):
            raise DeclarationError(
                f"{cls.__qualname__}.{name} is a coroutine function",
                f"define {name}() with def: only handlers may be async def, and"
                " initialize and restore start no task (set a timer in initialize to"
                " start one)",
            )
    methods = [method for method, _ in declared.handlers.values() if method]
    methods += [method for method in declared.timers.values() if method]
    _read_tasks(cls, declared, set(methods))
    coroutines = frozenset(
        method
        for method in methods
        if inspect.iscoroutinefunction(getattr(cls, method, None))
    )
    coroutines = coroutines.union(declared.spawn_targets)
    if coroutines and declared.own_advance:
        raise DeclarationError(
            f"{cls.__qualname__} defines advance() and the coroutine handlers"
            f" {', '.join(sorted(coroutines))}",
            "remove advance(): the SDK's dispatcher runs tasks, and an own advance()"
            " would never start them",
        )
    declared.coroutines = coroutines
    declared.task_mode = str(mode)


def check_handlers(cls: type, declared: Declared) -> None:
    """Every input and timer has its handler, or `advance()` replaces them all."""
    handled = {name for name, (method, _) in declared.handlers.items() if method}
    if declared.coroutines:
        # A request port used only with ctx.call needs no handler of its replies.
        handled |= set(declared.request_ports)
    if declared.own_advance:
        named = sorted(
            [f"port {name!r}" for name in handled]
            + [f"timer {name!r}" for name, method in declared.timers.items() if method]
        )
        if named:
            raise AuthorError(
                f"{cls.__qualname__} defines advance(), which replaces the SDK's"
                " dispatcher, so these handlers would never run: " + ", ".join(named)
            )
    else:
        missing = sorted(
            [
                f"port {port.name!r}"
                for port in declared.ports.values()
                if port.direction == "in" and port.name not in handled
            ]
            + [
                f"timer {name!r}"
                for name, method in declared.timers.items()
                if not method
            ]
        )
        if missing:
            raise AuthorError(
                f"{cls.__qualname__} has no handler for "
                + ", ".join(missing)
                + "; register one with @<declaration>.handler, or define advance()"
            )
