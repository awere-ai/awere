"""The exact encoding of component state in a snapshot (docs/reference/sdk-state.md, Python state values and Records).

A component's state is a tree of plain values. Besides the portable JSON values it
may hold `tuple`, `set`, `frozenset`, `Fraction`, `bytes`, `bytearray`, `sdk.Object`,
`sdk.FileState`, `sdk.DirectoryState`, `sdk.ABSENT` and instances of dataclasses (schema
classes and `sdk.Pending` included), recorded by `module:qualname` and restored field by field
without calling `__init__`. The encoder turns such a tree into

- the plain tree, which is a JSON value (a special position holds null, a tuple or a
  set holds a list), and
- a list of records, one for each special position, that say what the position was:
  its JSON pointer, its kind and, for the kinds that carry bytes, where the bytes
  are (an entry of the snapshot and a member of it).

The decoder puts the tree back together exactly. The records are the SDK's own state
(the framework never reads them), so the types are not marked inside the value.

A `Fraction` (the type of every time in the SDK) is kept exactly as the text
``"numerator/denominator"`` in lowest terms, so `sdk.Input`, `sdk.Requested` and
`sdk.Reply` may stay in the state.

A map keeps its key order: the framework stores JSON in canonical form (keys sorted),
so a map whose keys are not in sorted order has a record `order`, the position of each
key, in the captured order, in the sorted list of its keys.

Only exact types are encoded: a subclass (an `OrderedDict`, a named tuple) would come
back as its base type, so it is refused. A list or map that the state reaches twice
would come back as two, so that is refused too, naming both positions.
"""

from __future__ import annotations

import dataclasses
import re
import sys
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from types import ModuleType
from typing import Any, Protocol, cast

from awere_sdk._errors import AuthorError
from awere_sdk._values import ABSENT, DirectoryState, FileState, Object
from awere_sdk.canonical import canonical_bytes

PLAIN_KINDS = (
    "tuple",
    "set",
    "frozenset",
    "fraction",
    "order",
    "dataclass",
    "absent",
)
TREE_KINDS = ("file", "directory")

_SCALARS = (bool, int, float, str)

_FRACTION_TEXT = re.compile(r"-?(?:0|[1-9][0-9]*)/[1-9][0-9]*")
"""The plain form of a `Fraction`: a numerator and a positive denominator in lowest
terms, as decimal text (text has no integer range, which a canonical number has)."""


@dataclass
class Payload:
    """Bytes that a snapshot holds outside the JSON: an in-memory value or a file."""

    size: int
    media_type: str
    digest: str | None = None
    data: bytes | None = None
    path: str | None = None
    signature: tuple[int, ...] | None = None
    """For a file: its identity and times when it was read."""
    executable: bool = False
    key: bytes = b""
    """The position key (set when the payload is placed): it names the payload."""
    entry: str = ""
    member: str | None = None


@dataclass
class Rec:
    """One special position of the state."""

    pointer: str
    kind: str
    payload: Payload | None = None
    reference: Path | None = None
    """For a file or directory: the path the component gave."""
    extra: dict[str, Any] = field(default_factory=dict)

    def document(self, prefix: str = "") -> dict[str, Any]:
        """The record as the SDK state holds it; `prefix` moves its position under
        another root."""
        result: dict[str, Any] = {"pointer": prefix + self.pointer, "kind": self.kind}
        if self.payload is not None:
            result["size"] = self.payload.size
            result["entry"] = self.payload.entry
            result["member"] = self.payload.member
        result.update(self.extra)
        return result


def token(key: str) -> str:
    """A JSON pointer token (RFC 6901)."""
    return key.replace("~", "~0").replace("/", "~1")


def tokens(pointer: str) -> list[str]:
    if pointer == "":
        return []
    if not pointer.startswith("/"):
        raise ValueError(f"{pointer!r} is not a JSON pointer")
    return [
        part.replace("~1", "/").replace("~0", "~") for part in pointer[1:].split("/")
    ]


type _Path = tuple[_Path, str] | None
"""A position as a chain of tokens, rendered only when a message or a record needs it."""

_SCALAR_TYPES = frozenset({bool, int, float, str, type(None)})


def key_order(keys: list[str]) -> list[int] | None:
    """The position of each of `keys`, in their order, in the sorted list of them; None
    when they are sorted already (the canonical order that JSON storage keeps)."""
    ordered = sorted(keys)
    if ordered == keys:
        return None
    index = {key: number for number, key in enumerate(ordered)}
    return [index[key] for key in keys]


def in_order(node: dict[str, Any], order: object, where: str) -> dict[str, Any]:
    """`node` with its keys in the captured `order` (see `key_order`).

    Raises:
        ValueError: `order` is not a permutation of the keys of `node`.
    """
    ordered = sorted(node)
    if (
        not isinstance(order, list)
        or len(order) != len(ordered)
        or any(type(number) is not int for number in order)
        or sorted(order) != list(range(len(ordered)))
    ):
        raise ValueError(f"the key order recorded at {where!r} does not fit the map")
    return {ordered[number]: node[ordered[number]] for number in order}


def _render(path: _Path) -> str:
    parts: list[str] = []
    while path is not None:
        path, last = path
        parts.append(last)
    return "".join(f"/{part}" for part in reversed(parts))


class Encoder:
    """Encodes the values of one capture. One encoder spans all of them, so that a
    list reached from two fields is found."""

    @staticmethod
    def class_name(cls: type) -> str:
        """`module:qualname` of a dataclass that the state holds; the class must be
        bound to that name in a loaded module of the bundle or SDK."""
        module, qualname = cls.__module__, cls.__qualname__
        if ":" in module or ":" in qualname:
            raise AuthorError(
                "a state class name cannot contain the module separator ':'"
            )
        if module == "__main__" or "<locals>" in qualname:
            raise AuthorError(
                f"the state holds a {qualname} defined in {module}"
                f"{' inside a function' if '<locals>' in qualname else ''}; a restore"
                " looks up the class by its module and name, so define it at the"
                " top level of a module of the component"
            )
        return f"{module}:{qualname}"

    def __init__(self, digest_of: Callable[[bytes | bytearray | Object], str]) -> None:
        self._digest_of = digest_of
        self._seen: dict[int, tuple[str, _Path]] = {}
        self._active: set[int] = set()

    def encode(self, value: object, role: str) -> tuple[object, list[Rec]]:
        """The plain tree of `value` and its records. `role` names the value in
        messages (for example ``state field 'x'``)."""
        records: list[Rec] = []
        try:
            plain = self._walk(value, None, role, False, records)
        except RecursionError:
            raise AuthorError(
                f"{role} is nested too deeply to be captured; keep the state flatter"
            ) from None
        records.sort(key=lambda record: (record.pointer, record.kind))
        return plain, records

    # Walking ------------------------------------------------------------------------

    @staticmethod
    def _where(role: str, path: _Path) -> str:
        return role if path is None else f"{role} at {_render(path)}"

    def _claim(self, value: object, role: str, path: _Path) -> None:
        """Mutable containers must be reached once."""
        first = self._seen.get(id(value))
        if first is not None:
            here = self._where(role, path)
            before = self._where(*first)
            if id(value) in self._active:
                raise AuthorError(
                    f"the state refers back to itself: {here} is the {type(value).__name__} "
                    f"that holds it ({before}). A restore could not rebuild that; "
                    "keep a tree"
                )
            raise AuthorError(
                f"the state reaches one {type(value).__name__} from two places: "
                f"{before} and {here}. A restore would make two of them, so the "
                "component would no longer share it; keep one place, or copy it"
            )
        self._seen[id(value)] = (role, path)
        self._active.add(id(value))

    def _refuse(
        self, value: object, role: str, path: _Path, hint: str = ""
    ) -> AuthorError:
        return AuthorError(
            f"{self._where(role, path)} is a {type(value).__name__}, which a snapshot "
            f"cannot keep exactly{hint}; keep portable values (None, bool, int, float, "
            "str, list, dict with text keys, tuple, set, frozenset, Fraction, bytes, bytearray, "
            "sdk.Object, sdk.FileState, sdk.DirectoryState, dataclasses) in the state"
        )

    def _walk(
        self, value: object, path: _Path, role: str, in_set: bool, out: list[Rec]
    ) -> object:
        """The plain form of `value`; the records of its special positions are
        appended to `out`."""
        kind = type(value)
        if kind in _SCALAR_TYPES:
            return value
        if kind is list or kind is dict or kind is tuple:
            if kind is tuple:
                out.append(Rec(_render(path), "tuple"))
            else:
                self._claim(value, role, path)
            walk = self._walk
            if kind is dict:
                plain_map: dict[str, object] = {}
                for key, member in cast(dict[Any, Any], value).items():
                    if type(key) is not str:
                        raise AuthorError(
                            f"{self._where(role, path)} has the key {key!r}: map keys "
                            "are text (JSON objects), so a snapshot cannot keep it; use "
                            "text keys"
                        )
                    if type(member) in _SCALAR_TYPES:
                        plain_map[key] = member
                    else:
                        plain_map[key] = walk(
                            member, (path, token(key)), role, in_set, out
                        )
                self._active.discard(id(value))
                if len(plain_map) > 1:
                    order = key_order(list(plain_map))
                    if order is not None:
                        out.append(Rec(_render(path), "order", extra={"order": order}))
                return plain_map
            plain_items: list[object] = []
            for index, member in enumerate(cast(list[Any], value)):
                if type(member) in _SCALAR_TYPES:
                    plain_items.append(member)
                else:
                    plain_items.append(
                        walk(member, (path, str(index)), role, in_set, out)
                    )
            if kind is list:
                self._active.discard(id(value))
            return plain_items
        if value is ABSENT:
            out.append(Rec(_render(path), "absent"))
            return None
        if kind is set or kind is frozenset:
            if kind is set:
                self._claim(value, role, path)
            encoded: list[tuple[bytes, object, list[Rec]]] = []
            member_label = f"{self._where(role, path)} (a member of the set)"
            for member in cast(set[Any], value):
                found: list[Rec] = []
                child = self._walk(member, None, member_label, True, found)
                encoded.append((self._order_key(child, found), child, found))
            encoded.sort(key=lambda item: item[0])
            base = _render(path)
            out.append(Rec(base, kind.__name__))
            members: list[object] = []
            for index, (_, child, found) in enumerate(encoded):
                members.append(child)
                for record in found:
                    record.pointer = f"{base}/{index}{record.pointer}"
                out.extend(found)
            if kind is set:
                self._active.discard(id(value))
            return members
        if kind is Fraction:
            fraction = cast(Fraction, value)
            out.append(Rec(_render(path), "fraction"))
            return f"{fraction.numerator}/{fraction.denominator}"
        if kind is bytes or kind is bytearray:
            if kind is bytearray:
                self._claim(value, role, path)
                self._active.discard(id(value))
            data = bytes(cast(bytes, value))
            payload = Payload(
                size=len(data),
                media_type="application/octet-stream",
                # A bytearray is hashed, not memoized: the memo would keep a copy.
                digest=self._digest_of(cast(bytes, value)),
                data=data,
            )
            out.append(Rec(_render(path), kind.__name__, payload=payload))
            return None
        if kind is Object:
            if in_set:
                raise self._refuse(value, role, path, " as a member of a set")
            assert isinstance(value, Object)
            payload = Payload(
                size=len(value.data),
                media_type=value.media_type,
                digest=self._digest_of(value),
                data=value.data,
            )
            out.append(
                Rec(
                    _render(path),
                    "object",
                    payload=payload,
                    extra={"media_type": value.media_type},
                )
            )
            return None
        if kind is FileState or kind is DirectoryState:
            if in_set:
                raise self._refuse(value, role, path, " as a member of a set")
            assert isinstance(value, (FileState, DirectoryState))
            name = "file" if kind is FileState else "directory"
            out.append(Rec(_render(path), name, reference=value.path))
            return None
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            parameters = getattr(kind, "__dataclass_params__", None)
            mutable = parameters is None or not parameters.frozen
            if mutable:
                self._claim(value, role, path)
            out.append(
                Rec(
                    _render(path),
                    "dataclass",
                    extra={"class": self.class_name(kind)},
                )
            )
            plain_fields: dict[str, object] = {}
            for item in dataclasses.fields(value):
                member = getattr(value, item.name)
                plain_fields[item.name] = (
                    member
                    if type(member) in _SCALAR_TYPES
                    else self._walk(member, (path, token(item.name)), role, in_set, out)
                )
            if mutable:
                self._active.discard(id(value))
            return plain_fields
        raise self._refuse(value, role, path)

    @staticmethod
    def _order_key(plain: object, records: Sequence[Rec]) -> bytes:
        """The order of a set's members: by their encoded form, so that two equal
        sets are saved the same way."""
        description = [
            [
                record.pointer,
                record.kind,
                record.extra,
                None if record.payload is None else record.payload.digest,
                None if record.payload is None else record.payload.media_type,
            ]
            for record in sorted(records, key=lambda r: (r.pointer, r.kind))
        ]
        try:
            return canonical_bytes([plain, description])
        except (TypeError, ValueError) as error:
            raise AuthorError(
                f"a set holds a member that is not plain data ({error}); keep text, "
                "numbers, bytes, tuples and frozensets in sets"
            ) from None


# Decoding -------------------------------------------------------------------------


class Source(Protocol):
    """Where the decoder gets what a record refers to."""

    types: StateTypes

    def blob(self, record: dict[str, Any]) -> bytes: ...

    def reference(self, record: dict[str, Any]) -> Path: ...


def _depth(record: dict[str, Any]) -> int:
    return str(record["pointer"]).count("/")


def _step(node: object, key: str, where: str) -> object:
    try:
        if isinstance(node, list):
            return node[int(key)]
        if isinstance(node, dict):
            return node[key]
    except (KeyError, IndexError, ValueError):
        pass
    raise ValueError(f"the record at {where!r} names a position the value lacks")


def _put(root: object, pointer: str, new: object) -> object:
    """`root` with `new` at `pointer` (the root itself for the empty pointer)."""
    parts = tokens(pointer)
    if not parts:
        return new
    node = root
    for part in parts[:-1]:
        node = _step(node, part, pointer)
    last = parts[-1]
    if isinstance(node, list):
        try:
            node[int(last)] = new
        except (IndexError, ValueError):
            raise ValueError(
                f"the record at {pointer!r} names a position the value lacks"
            ) from None
    elif isinstance(node, dict) and last in node:
        node[last] = new
    else:
        raise ValueError(f"the record at {pointer!r} names a position the value lacks")
    return root


def _get(root: object, pointer: str) -> object:
    node = root
    for part in tokens(pointer):
        node = _step(node, part, pointer)
    return node


def decode(plain: object, records: Sequence[dict[str, Any]], source: Source) -> object:
    """The state that `plain` and its records stand for. `plain` is consumed.

    Raises:
        ValueError: A record does not fit the value or names an unknown kind.
    """
    value = plain
    for record in sorted(records, key=_depth, reverse=True):
        kind = record.get("kind")
        pointer = record.get("pointer")
        if not isinstance(pointer, str):
            raise ValueError("a record has no position")
        node = _get(value, pointer)
        converted: object
        if kind == "order":
            if not isinstance(node, dict):
                raise ValueError(f"the record at {pointer!r} expects a map")
            converted = in_order(node, record.get("order"), pointer)
        elif kind == "tuple":
            converted = tuple(_as_list(node, pointer))
        elif kind == "set":
            converted = set(_as_list(node, pointer))
        elif kind == "frozenset":
            converted = frozenset(_as_list(node, pointer))
        elif kind == "fraction":
            converted = _fraction(node, pointer)
        elif kind == "bytes":
            converted = source.blob(record)
        elif kind == "bytearray":
            converted = bytearray(source.blob(record))
        elif kind == "object":
            media_type = record.get("media_type")
            if not isinstance(media_type, str):
                raise ValueError(f"the object at {pointer!r} has no media type")
            converted = Object(source.blob(record), media_type)
        elif kind == "absent":
            converted = ABSENT
        elif kind == "dataclass":
            if not isinstance(node, dict):
                raise ValueError(f"the record at {pointer!r} expects a map")
            converted = source.types.build(record["class"], node)
        elif kind == "file":
            converted = FileState(source.reference(record))
        elif kind == "directory":
            converted = DirectoryState(source.reference(record))
        else:
            raise ValueError(f"the record at {pointer!r} has the unknown kind {kind!r}")
        value = _put(value, pointer, converted)
    return value


def _as_list(node: object, pointer: str) -> list[object]:
    if not isinstance(node, list):
        raise ValueError(f"the record at {pointer!r} expects a list")
    return node


def _fraction(node: object, pointer: str) -> Fraction:
    """The `Fraction` that the text `node` stands for, in the form the encoder writes."""
    if not isinstance(node, str) or _FRACTION_TEXT.fullmatch(node) is None:
        raise ValueError(f"the record at {pointer!r} expects a fraction as 'n/d' text")
    numerator, _, denominator = node.partition("/")
    result = Fraction(int(numerator), int(denominator))
    if f"{result.numerator}/{result.denominator}" != node:
        raise ValueError(f"the fraction at {pointer!r} is not in lowest terms")
    return result


class StateFieldError(ValueError):
    """A snapshot's dataclass fields cannot be evolved into the current class."""


class StateTypes:
    """Resolve all recorded names in loaded bundle and SDK modules before decoding."""

    def __init__(self, component: type, bundle: Path | None) -> None:
        self.roots = [Path(__file__).resolve().parent]
        if bundle is not None:
            self.roots.append(bundle.resolve())
        else:
            # In a Driver the component's package takes the place of the bundle.
            package = sys.modules.get(component.__module__.partition(".")[0])
            if origin := getattr(package, "__file__", None):
                self.roots.append(Path(origin).resolve().parent)
        self.classes: dict[str, tuple[type, dict[str, dataclasses.Field[Any]]]] = {}

    def _module(self, name: str) -> ModuleType | None:
        module = sys.modules.get(name)
        if type(module) is ModuleType:
            origin = vars(module).get("__file__")
            if isinstance(origin, str) and any(
                Path(origin).resolve().is_relative_to(root) for root in self.roots
            ):
                return module
        return None

    def check_part(self, plain: object, records: Sequence[dict[str, Any]]) -> None:
        for record in records:
            if record["kind"] == "dataclass":
                pointer = record.get("pointer")
                if not isinstance(pointer, str):
                    raise ValueError("a record has no position")
                self.check(record["class"], _get(plain, pointer))

    def check(self, name: str, fields: object) -> None:
        if not isinstance(name, str) or not isinstance(fields, dict):
            raise ValueError("a state class needs a name and a map of fields")
        if name not in self.classes:
            module, _, qualname = name.partition(":")
            target: Any = self._module(module)
            for part in qualname.split("."):
                if target is None:
                    break
                target = vars(target).get(part)
                if not isinstance(target, type):
                    break
            else:
                if self._module(
                    target.__module__
                ) is not None and dataclasses.is_dataclass(target):
                    self.classes[name] = (
                        target,
                        {item.name: item for item in dataclasses.fields(target)},
                    )
            if name not in self.classes:
                raise ValueError(
                    f"the state's class {name} is not a loaded dataclass of the bundle or SDK; "
                    "keep the old name bound to the current class"
                )
        _, expected = self.classes[name]
        unknown = sorted(fields.keys() - expected.keys())
        if unknown:
            raise StateFieldError(
                f"state_field_unknown: the snapshot's {name} has the field {unknown[0]!r},"
                " which the class lacks; keep the field (with a default) until no"
                " snapshot holds it, and move its value in restore()"
            )
        for key, item in expected.items():
            if (
                key not in fields
                and item.default is dataclasses.MISSING
                and item.default_factory is dataclasses.MISSING
            ):
                raise StateFieldError(
                    f"state_field_missing: {name} has the field {key!r} without a default,"
                    " which the snapshot lacks; give it a default"
                )

    def build(self, name: str, fields: dict[str, Any]) -> object:
        target, expected = self.classes[name]
        instance = object.__new__(target)
        for item in expected.values():
            if item.name in fields:
                value = fields[item.name]
            elif item.default is not dataclasses.MISSING:
                value = item.default
            else:
                assert item.default_factory is not dataclasses.MISSING
                value = item.default_factory()
            object.__setattr__(instance, item.name, value)
        return instance
