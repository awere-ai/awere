"""Change sets of restore and derive (S10 10.8): the typed changes a caller makes.

| Change | Restore | Derive |
|---|---|---|
| `Rebind` | strict: a new version of the same component | any compatible component |
| `SetConfig`, `MergeConfig` | refused | allowed |
| `ReplacePending` | refused | checked by S4 4.11.3 |
| `Inject` | refused | checked by S4 4.11.3 |
| `Settings` (non-causal) | allowed | allowed |

A derive that needs other component state passes `SetConfig`, which the
component's `restore()` applies.
Every refusal says what was stopped, why and the fix, and its class (S10 10.12).
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from typing import TYPE_CHECKING, cast

from awere.attempt.change_values import (
    CHANGE_SET_FORMAT,
    CHANGE_SET_VERSION,
    SetConfig,
    Settings,
)
from awere.attempt.change_values import (
    Change as EngineChange,
)
from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.duration import DurationError, parse_duration
from awere.base.lock.defaults import WATCHDOG_CALLS
from awere.base.lock.reading import (
    DeclarationError,
    digest,
    duration,
    members,
    read_format,
)
from awere.base.lock.selectors import ComponentName, NameIndex, NoNames
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.refusing import refuse
from awere.runs.refusals import declaration_refusal

if TYPE_CHECKING:
    from awere.localrun.component_pool import PackageResolver
    from awere.lock.lock import Lock


@dataclass(frozen=True, slots=True)
class Rebind:
    """Bind an instance to another version of its component.

    `component` is the new version's package directory, which is copied into the
    experiment's component pool, or the package digest (`sha256:...`) of a package
    in the pool. A restore allows only a new version of the same component (same
    ports, schemas and scheduling declarations); a derive allows any component the
    caller planned as compatible.
    """

    instance: str
    component: Path | str | ComponentName


class Keep:
    """The sentinel of an unchanged value."""

    __slots__ = ()

    def __repr__(self) -> str:
        return "KEEP"


KEEP = Keep()
"""`ReplacePending.value` when the pending input keeps its value."""


@dataclass(frozen=True, slots=True)
class Inject:
    """An ad hoc injection from `awere` into a derived run (S10 10.9).

    `at` is the time in seconds: an integer, a `Fraction`, or text `n` or `n/d`
    as in the run spec. The lock's timebase converts it to ticks, rounded up as
    planning rounds (S4 4.2). None places it at the earliest acceptable time
    (S4 4.11.3).
    """

    instance: str
    port: str
    value: JsonValue
    at: str | int | Fraction | None = None


@dataclass(frozen=True, slots=True)
class ReplacePending:
    """A pending input with a new time (`at`, in seconds) and/or a new value
    (S4 4.11.3). A `value` of `KEEP` keeps its value; `None` is a value."""

    input_id: str
    at: str | int | Fraction | None = None
    value: JsonValue | Keep = KEEP


@dataclass(frozen=True, slots=True)
class MergeConfig:
    """`set_config` with `set`: members merged into the instance's configuration in
    the lock the change set applies to. Objects merge member by member; every other
    value (a list, a number, text, null) replaces. Changes of one instance apply in
    order; a run records the merged whole configuration."""

    instance: str
    set: Mapping[str, JsonValue]


type Change = Rebind | SetConfig | MergeConfig | Inject | ReplacePending | Settings
"""One change of a change set."""


def _merged(base: JsonValue, members: Mapping[str, JsonValue]) -> JsonValue:
    merged = dict(cast(Mapping[str, JsonValue], base))
    for name, value in members.items():
        before = merged.get(name)
        merged[name] = (
            _merged(before, cast(Mapping[str, JsonValue], value))
            if isinstance(value, Mapping) and isinstance(before, Mapping)
            else value
        )
    return merged


def _seconds(value: str | int | Fraction | None, what: str) -> Fraction | None:
    if value is None:
        return None
    try:
        if isinstance(value, bool) or not isinstance(value, (str, int, Fraction)):
            raise TypeError(f"{value!r} is not a time in seconds")
        seconds = parse_duration(value) if isinstance(value, str) else Fraction(value)
        if seconds < 0:
            raise DurationError("a time is not negative")
    except (TypeError, DurationError) as error:
        refuse(
            "change_invalid",
            what,
            str(error),
            "give the time in seconds: an integer, a Fraction, or text 'n' or 'n/d'",
        )
    return seconds


def resolve_rebinds(
    changes: Sequence[Change], read_index: Callable[[], NameIndex]
) -> tuple[Change, ...]:
    """Replace named rebinds using one held index snapshot."""
    from awere.attempt.changes import resolve_rebind_name

    current: NameIndex | None = None
    resolved: list[Change] = []
    for change in changes:
        if isinstance(change, Rebind) and isinstance(change.component, ComponentName):
            if current is None:
                current = read_index()
            change = Rebind(
                change.instance,
                resolve_rebind_name(change.component, current, change.instance),
            )
        resolved.append(change)

    return tuple(resolved)


def engine_changes(
    changes: Sequence[Change], resolver: PackageResolver, lock: Lock
) -> list[EngineChange]:
    """The change set in the run layer's form, resolved against `lock` and the
    component pool of `resolver`."""
    from awere.attempt import changes as engine
    from awere.runs.components import rebind

    found: list[EngineChange] = []
    configs: dict[str, JsonValue] = {}
    for index, change in enumerate(changes):
        if isinstance(change, MergeConfig):
            locked = lock.instances.get(change.instance)
            base = configs.get(change.instance, {} if locked is None else locked.config)
            if not isinstance(base, Mapping):
                pointer = f"/changes/{index}/set"
                refuse(
                    "config_invalid",
                    f"set_config of {change.instance} at {pointer}",
                    f"the configuration of {change.instance} is not an object, so"
                    " it has no members to set",
                    "give the whole configuration with config",
                    RefusalClass.VALIDITY,
                    pointer,
                )
            configs[change.instance] = _merged(base, change.set)
            change = SetConfig(change.instance, configs[change.instance], change.set)
        elif isinstance(change, SetConfig):
            configs[change.instance] = change.config
        if isinstance(change, Rebind):
            component = change.component
            if isinstance(component, ComponentName):
                component = engine.resolve_rebind_name(
                    component, NoNames(), change.instance
                )
            found.append(rebind(resolver, change.instance, component, lock))
        elif isinstance(change, ReplacePending):
            value = change.value
            keep = isinstance(value, Keep)
            found.append(
                engine.ReplacePending(
                    change.input_id,
                    _seconds(change.at, f"replace_pending of {change.input_id}"),
                    None if isinstance(value, Keep) else value,
                    not keep,
                )
            )
        elif isinstance(change, Inject):
            found.append(
                engine.Inject(
                    change.instance,
                    change.port,
                    change.value,
                    _seconds(change.at, f"injection into {change.instance}"),
                )
            )
        elif isinstance(change, (SetConfig, Settings)):
            found.append(change)
        else:
            refuse(
                "change_invalid",
                "use of a change set",
                f"{change!r} is not a change",
                "use Rebind, SetConfig, Inject, ReplacePending or Settings",
            )
    return found


# Reading a change set --------------------------------------------------------------

_CHANGE_FIELDS: Mapping[str, tuple[frozenset[str], frozenset[str]]] = {
    "rebind": (frozenset({"instance", "component"}), frozenset()),
    "set_config": (frozenset({"instance"}), frozenset({"config", "set"})),
    "inject": (frozenset({"instance", "port", "value"}), frozenset({"at"})),
    "replace_pending": (frozenset({"input"}), frozenset({"at", "value"})),
    "settings": (
        frozenset(),
        frozenset(
            {
                "failure_preset",
                "recording",
                "durability",
                "hold_timeout",
                "watchdog",
                "retry",
            }
        ),
    ),
}


def _invalid(pointer: str, reason: str) -> DeclarationError:
    return DeclarationError(pointer, reason)


def _text(document: Mapping[str, JsonValue], key: str, pointer: str) -> str:
    value = document[key]
    if not isinstance(value, str) or not value:
        raise _invalid(f"{pointer}/{key}", "must be a non-empty string")
    return value


def _optional_time(
    document: Mapping[str, JsonValue], key: str, pointer: str
) -> str | None:
    if key not in document:
        return None
    value = document[key]
    duration(value, f"{pointer}/{key}")
    return cast(str, value)


def _text_map(value: object, pointer: str) -> dict[str, str]:
    if not isinstance(value, Mapping):
        raise _invalid(pointer, "must be an object")
    found: dict[str, str] = {}
    for name, item in value.items():
        if not isinstance(item, str):
            raise _invalid(f"{pointer}/{name}", "must be a string")
        found[name] = item
    return found


def _limits(value: object, pointer: str) -> dict[str, dict[str, int | None]]:
    if not isinstance(value, Mapping):
        raise _invalid(pointer, "must be an object")
    found: dict[str, dict[str, int | None]] = {}
    for name, item in value.items():
        if not isinstance(item, Mapping):
            raise _invalid(f"{pointer}/{name}", "must be an object")
        limits: dict[str, int | None] = {}
        for limit, seconds in item.items():
            if limit not in WATCHDOG_CALLS:
                raise _invalid(
                    f"{pointer}/{name}/{limit}",
                    "is not a call type: " + ", ".join(WATCHDOG_CALLS),
                )
            if seconds is not None and (
                isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 1
            ):
                raise _invalid(
                    f"{pointer}/{name}/{limit}",
                    "must be a whole number of seconds, at least 1, or null",
                )
            limits[limit] = seconds
        found[name] = limits
    return found


def _component(value: object, pointer: str) -> str | ComponentName:
    if isinstance(value, str) and value:
        if "\x00" in value:
            raise _invalid(pointer, "a path cannot contain NUL")
        if value.startswith("sha256:"):
            return digest(value, pointer)
        return value
    if isinstance(value, Mapping):
        if value.keys() & {"component", "version"}:
            return ComponentName.read(value, pointer, require_version=True)
        unknown = sorted(set(value) - {"package_digest", "manifest"})
        if unknown:
            raise _invalid(f"{pointer}/{unknown[0]}", "is not a member of a component")
        package_digest = value.get("package_digest")
        if not isinstance(package_digest, str) or not package_digest:
            raise _invalid(f"{pointer}/package_digest", "must be a package digest")
        return digest(package_digest, f"{pointer}/package_digest")
    raise _invalid(
        pointer,
        "must be a package directory, a package digest, or"
        " {package_digest, manifest} as the change set records it",
    )


def _read_change(document: object, pointer: str) -> Change:
    if not isinstance(document, Mapping):
        raise _invalid(pointer, "must be an object")
    kind = document.get("kind")
    if not isinstance(kind, str) or kind not in _CHANGE_FIELDS:
        raise _invalid(
            f"{pointer}/kind", "must be one of: " + ", ".join(sorted(_CHANGE_FIELDS))
        )
    required, optional = _CHANGE_FIELDS[kind]
    for key in sorted(required - set(document)):
        raise _invalid(f"{pointer}/{key}", "is required")
    for key in sorted(set(document) - required - optional - {"kind"}):
        raise _invalid(f"{pointer}/{key}", f"is not a member of {kind}")
    match kind:
        case "rebind":
            return Rebind(
                _text(document, "instance", pointer),
                _component(document["component"], f"{pointer}/component"),
            )
        case "set_config":
            return _read_set_config(document, pointer)
        case "inject":
            return Inject(
                _text(document, "instance", pointer),
                _text(document, "port", pointer),
                document["value"],
                _optional_time(document, "at", pointer),
            )
        case "replace_pending":
            return ReplacePending(
                _text(document, "input", pointer),
                _optional_time(document, "at", pointer),
                document["value"] if "value" in document else KEEP,
            )
        case _:
            return _read_settings(document, pointer)


def _read_set_config(
    document: Mapping[str, JsonValue], pointer: str
) -> SetConfig | MergeConfig:
    instance = _text(document, "instance", pointer)
    if ("config" in document) == ("set" in document):
        raise _invalid(
            f"{pointer}/{'set' if 'set' in document else 'config'}",
            "give exactly one of config (the whole configuration) and set (the"
            " members that change)",
        )
    if "config" in document:
        return SetConfig(instance, document["config"])
    members = document["set"]
    if not isinstance(members, Mapping):
        raise _invalid(f"{pointer}/set", "must be an object of the members that change")
    return MergeConfig(instance, members)


def _setting(document: Mapping[str, JsonValue], key: str, pointer: str) -> object:
    """A member of a `settings` change: absent means unchanged, `null` is refused."""
    value = document.get(key)
    if key in document and value is None:
        raise _invalid(
            f"{pointer}/{key}",
            "must not be null: leave the member out to keep the setting",
        )
    return value


def _read_settings(document: Mapping[str, JsonValue], pointer: str) -> Settings:
    texts: dict[str, str | None] = {}
    for key in ("failure_preset", "recording", "durability"):
        item = _setting(document, key, pointer)
        if item is not None and not isinstance(item, str):
            raise _invalid(f"{pointer}/{key}", "must be a string")
        texts[key] = item
    timeout = _setting(document, "hold_timeout", pointer)
    if timeout is not None and (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        raise _invalid(
            f"{pointer}/hold_timeout", "must be a positive number of seconds"
        )
    return Settings(
        failure_preset=texts["failure_preset"],
        recording=texts["recording"],
        durability=texts["durability"],
        hold_timeout=None if timeout is None else float(timeout),
        watchdog=_limits(document.get("watchdog", {}), f"{pointer}/watchdog"),
        retry=_text_map(document.get("retry", {}), f"{pointer}/retry"),
    )


class _HeaderError(DeclarationError):
    """The document lacks the `format` and `version` of a change set."""


_HEADER_FIX = (
    f'write {{"format": "{CHANGE_SET_FORMAT}", "version": {CHANGE_SET_VERSION}, '
    '"changes": [...]}, with the changes in the list'
)


def _read_document(document: object) -> list[object]:
    """The changes of a change set document, after its header."""
    if not isinstance(document, Mapping):
        raise _HeaderError(
            "",
            "a change set is an object with format, version and changes, "
            "not a bare list of changes"
            if isinstance(document, Sequence) and not isinstance(document, (str, bytes))
            else "must be an object with format, version and changes",
        )
    for key in ("format", "version"):
        if key not in document:
            raise _HeaderError(f"/{key}", "missing required member")
    body = members(
        read_format(document, "", CHANGE_SET_FORMAT, CHANGE_SET_VERSION),
        "",
        required=("format", "version", "changes"),
    )
    changes = body["changes"]
    if not isinstance(changes, list):
        raise _invalid("/changes", "must be a list of changes")
    return cast(list[object], changes)


def read_changes(
    path_or_document: Path | str | bytes | Mapping[str, JsonValue],
    *,
    base: Path | None = None,
) -> tuple[Change, ...]:
    """Read a change set (S10 10.8.1) strictly.

    A `Path` or `str` names a JSON file; bytes or a mapping give its contents. The
    document is `{"format": "awere.change-set", "version": 1, "changes": [...]}`;
    `changes` lists the typed changes in order, as the run records them (`origin`
    and attempt records), with these authoring forms:

    - `{"kind": "rebind", "instance": I, "component": C}`: `C` is a package
      directory (relative to the change set file's directory, when read from a
      file) or the package digest of a pool package, or `{"package_digest": D}` as
      recorded (a `manifest` member is accepted and ignored: the package decides
      it). A component may also be identified by its installed component name and exact version;
    - `{"kind": "set_config", "instance": I, "config": value}` (the whole
      configuration) or `{"kind": "set_config", "instance": I, "set": members}`
      (merged into the configuration, `MergeConfig`);
    - `{"kind": "inject", "instance": I, "port": P, "value": v, "at": "n/d"}`
      (`at` is optional: a time in seconds, written as in the run spec; absent is
      the earliest acceptable time);
    - `{"kind": "replace_pending", "input": ID, "at": "n/d", "value": v}` (`at`
      and `value` are optional; without `value` the input keeps its value);
    - `{"kind": "settings", ...}` with `failure_preset`, `recording`,
      `durability`, `hold_timeout`, `watchdog` and `retry`.

    Raises:
        Refused: the file is not JSON, the document has no `format` and `version`,
            or it breaks the format (a validity refusal; its `pointer` is the JSON
            pointer of the offending member).
    """
    document: object = path_or_document
    if isinstance(path_or_document, (str, Path, bytes)):
        try:
            if isinstance(path_or_document, bytes):
                raw = path_or_document
            else:
                path = Path(path_or_document)
                base = path.parent if base is None else base
                raw = path.read_bytes()
            document = parse_json_bytes(raw)
        except (OSError, ValueError) as error:
            where = (
                "" if isinstance(path_or_document, bytes) else f"{path_or_document}: "
            )
            raise declaration_refusal(
                DeclarationError("", f"{where}{error}"), "the change set"
            ) from None
    try:
        items = _read_document(document)
        changes = tuple(
            _read_change(item, f"/changes/{index}") for index, item in enumerate(items)
        )
    except _HeaderError as error:
        raise Refused(
            Refusal(
                "document_invalid",
                "reading the change set",
                error.reason,
                _HEADER_FIX,
                RefusalClass.VALIDITY,
                error.pointer,
            )
        ) from None
    except DeclarationError as error:
        raise declaration_refusal(error, "the change set") from None
    if base is None:
        return changes
    return tuple(
        Rebind(change.instance, base / change.component)
        if isinstance(change, Rebind)
        and isinstance(change.component, str)
        and not change.component.startswith("sha256:")
        else change
        for change in changes
    )
