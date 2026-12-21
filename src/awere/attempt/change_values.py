"""Values of a change set and their journal documents."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from fractions import Fraction

from awere.base.canonical import JsonValue
from awere.base.duration import format_duration
from awere.base.lock.manifest import Manifest


@dataclass(frozen=True, slots=True)
class Rebind:
    """Bind an instance to another component version (S10 10.8).

    `previous` and `manifest` are the manifests of the old and new versions.
    """

    instance: str
    package_digest: str
    manifest_digest: str
    manifest: Manifest
    previous: Manifest

    def document(self) -> dict[str, JsonValue]:
        return {
            "kind": "rebind",
            "instance": self.instance,
            "component": {
                "package_digest": self.package_digest,
                "manifest": self.manifest_digest,
            },
        }


@dataclass(frozen=True, slots=True)
class SetConfig:
    """A new configuration of an instance (S10 10.8.1).

    `config` is the whole configuration, and the run records it. A change written
    with `set` keeps those members in `set` (`awere.runs.changes.engine_changes`
    merged them into `config`), so that a refusal of the configuration points into
    them.
    """

    instance: str
    config: JsonValue
    set: Mapping[str, JsonValue] | None = None

    def document(self) -> dict[str, JsonValue]:
        return {"kind": "set_config", "instance": self.instance, "config": self.config}


@dataclass(frozen=True, slots=True)
class Inject:
    """An ad hoc injection from `awere` (S10 10.9).

    `at` is a time in seconds, which the lock's timebase converts to ticks
    (rounded up, as planning rounds); None places it at the earliest acceptable
    time.
    """

    instance: str
    port: str
    value: JsonValue
    at: Fraction | None = None

    def document(self) -> dict[str, JsonValue]:
        document: dict[str, JsonValue] = {
            "kind": "inject",
            "instance": self.instance,
            "port": self.port,
            "value": self.value,
        }
        if self.at is not None:
            document["at"] = format_duration(self.at)
        return document


@dataclass(frozen=True, slots=True)
class ReplacePending:
    """A pending input with a new time (`at`, in seconds) and/or a new value
    (S4 4.11.3)."""

    input_id: str
    at: Fraction | None = None
    value: JsonValue = None
    replace_value: bool = False

    def document(self) -> dict[str, JsonValue]:
        document: dict[str, JsonValue] = {
            "kind": "replace_pending",
            "input": self.input_id,
        }
        if self.at is not None:
            document["at"] = format_duration(self.at)
        if self.replace_value:
            document["value"] = self.value
        return document


@dataclass(frozen=True, slots=True)
class Settings:
    """Restore settings (S10 10.8.1).

    Each field left None is unchanged. `watchdog` and `retry` are per instance;
    `retry` may only be lowered to `none` (S6 6.3.2).
    """

    failure_preset: str | None = None
    recording: str | None = None
    durability: str | None = None
    hold_timeout: float | None = None
    watchdog: Mapping[str, Mapping[str, int | None]] = field(default_factory=dict)
    retry: Mapping[str, str] = field(default_factory=dict)

    def document(self) -> dict[str, JsonValue]:
        document: dict[str, JsonValue] = {"kind": "settings"}
        for name in (
            "failure_preset",
            "recording",
            "durability",
            "hold_timeout",
        ):
            value = getattr(self, name)
            if value is not None:
                document[name] = value
        for name in ("watchdog", "retry"):
            value = getattr(self, name)
            if value:
                document[name] = {k: value[k] for k in sorted(value)}
        return document


type Change = Rebind | SetConfig | Inject | ReplacePending | Settings


CHANGE_SET_FORMAT = "awere.change-set"
CHANGE_SET_VERSION = 1
