"""Helpers of the engine and state tests: schemas, a base component and the calls of
the lifecycle on wire bodies (`awere_sdk._wire.host_protocol_1`).

The tests import it as `engine_support`: pytest puts this directory on the import path
when it imports the test modules here (they are not a package).
"""

from __future__ import annotations

import dataclasses
from typing import Annotated, Any

import awere_sdk as sdk
from awere_sdk._engine import Engine
from awere_sdk._protocol.objects import HostObjects
from awere_sdk._wire import host_protocol_1 as wire

R = 10
"""Ticks per second in these tests: 0.1 s is one tick."""

AnyValue = sdk.alias("t.any", "1.0", sdk.JsonValue)
"""The schema of ports that carry arbitrary JSON."""

Blob = sdk.alias(
    "t.blob",
    "1.0",
    Annotated[
        sdk.Object,
        sdk.MediaTypes("application/octet-stream", "image/gif", "image/png"),
    ],
)
"""The schema of ports that carry one object."""

type Image = Annotated[sdk.Object, sdk.MediaTypes("image/gif", "image/png")]


class Part(sdk.Struct):
    text: str | None = None
    image: Image | None = None


@sdk.schema(id="t.gallery", version="1.0")
class Gallery(sdk.Struct):
    """Objects at several depths, under keys that need escaping in a JSON pointer."""

    parts: list[Part] = []
    named: dict[str, dict[str, Image]] = {}
    note: sdk.JsonValue | sdk.Absent = sdk.ABSENT


@sdk.schema(id="t.config", version="1.0")
class Config(sdk.Struct):
    name: str = "ada"


class Base(sdk.Component[Config, Any]):
    """The port `in` and `out` (arbitrary JSON); its state is None. Subclasses override
    `on_in` and `initialize`, and add what else they need."""

    inp = sdk.In(AnyValue, name="in")
    out = sdk.Out(AnyValue)

    def initialize(self, ctx: sdk.Context, config: Config) -> Any:
        return None

    @inp.handler
    def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        pass


class Holds(Base):
    """Starts with the state it is given."""

    def __init__(self, state: object = None) -> None:
        self.initial = state

    def initialize(self, ctx: sdk.Context, config: Config) -> Any:
        return self.initial


_FIELD_CLASSES: dict[tuple[str, ...], type] = {}


def fields(**values: object) -> Any:
    """A dataclass instance with one field per keyword, in that order. Its class is a
    top-level name of this module (one per field list), so that a restore can find it."""
    names = tuple(values)
    cls = _FIELD_CLASSES.get(names)
    if cls is None:
        qualname = "Fields__" + "__".join(names)
        cls = dataclasses.make_dataclass(qualname, list(names), module=__name__)
        globals()[qualname] = cls
        _FIELD_CLASSES[names] = cls
    return cls(**values)


# The lifecycle calls --------------------------------------------------------------------


def environment(
    scratch: object = None, workspace: dict[str, str] | None = None
) -> wire.Environment:
    return wire.Environment(
        scratch=None if scratch is None else str(scratch), workspace=workspace or {}
    )


def new_engine(
    component: sdk.Component[Any, Any],
    *,
    instance: str = "inst",
    wake_on: bool = True,
    objects: HostObjects | None = None,
    absolute_paths: bool = False,
    credentials: dict[str, str] | None = None,
) -> Engine:
    engine = Engine(
        component,
        instance,
        features=frozenset({"wake_on"}) if wake_on else frozenset(),
        objects=objects,
        absolute_paths=absolute_paths,
    )
    if credentials is not None:
        engine.credentials = credentials
    return engine


def make(
    component: sdk.Component[Any, Any],
    *,
    config: object = None,
    scratch: object = None,
    workspace: dict[str, str] | None = None,
    t0: int = 0,
    **options: Any,
) -> Engine:
    """An engine of `component`, initialized."""
    engine = new_engine(component, **options)
    engine.initialize(
        wire.InitializeBody(
            config={} if config is None else config,
            environment=environment(scratch, workspace),
            t0=t0,
            timebase=R,
        )
    )
    return engine


def restore(
    engine: Engine,
    entries: dict[str, wire.SnapshotEntry],
    *,
    config: object = None,
    scratch: object = None,
    workspace: dict[str, str] | None = None,
    t: int = 0,
) -> str | None:
    return engine.restore(
        wire.RestoreBody(
            config={} if config is None else config,
            environment=environment(scratch, workspace),
            snapshot=wire.Snapshot(entries=entries),
            t=t,
            timebase=R,
        )
    )


def item(
    id: str = "i1",
    port: str = "in",
    at: int = 0,
    value: object = None,
    reply_to: str | None = None,
) -> wire.Input:
    return wire.Input(
        effective=at,
        sender="peer",
        id=id,
        port=port,
        stamp=at,
        value=value,
        reply_to=reply_to,
    )


def call(
    engine: Engine,
    *,
    t: int = 0,
    bound: int | None = None,
    inputs: tuple[wire.Input, ...] = (),
    timers: tuple[tuple[str, int], ...] = (),
) -> wire.AdvancedBody:
    return engine.advance(
        wire.AdvanceBody(
            bound=wire.BoundNone() if bound is None else wire.BoundTime(at=bound),
            execution="e",
            inputs=inputs,
            t=t,
            timers_due=tuple(wire.Timer(at=at, id=name) for name, at in timers),
        )
    )


def outs(body: wire.AdvancedBody) -> list[tuple[str, object]]:
    return [(o.port, o.value) for o in body.outputs if isinstance(o, wire.Output)]


def timers_of(body: wire.AdvancedBody) -> dict[str, int]:
    return {} if body.timers is None else {t.id: t.at for t in body.timers.set}


# Snapshot entries ------------------------------------------------------------------------


def part(entries: dict[str, wire.SnapshotEntry], key: str = "author") -> Any:
    """The value of a JSON entry: for a part of the author state its
    ``{"records", "value"}`` document."""
    entry = entries[key]
    assert isinstance(entry, wire.SnapshotEntryJson)
    return entry.value


def records(entries: dict[str, wire.SnapshotEntry]) -> dict[str, dict[str, Any]]:
    """The records of the `author` entry by position."""
    return {r["pointer"]: r for r in part(entries)["records"]}


def copy_objects(
    source: Any, target: Any, entries: dict[str, wire.SnapshotEntry]
) -> None:
    """Copy the binary entries from one file backend to another, as the framework
    fetches them before a restore."""
    for entry in entries.values():
        if isinstance(entry, wire.SnapshotEntryBinary):
            reader = source.open(entry.object)
            assert reader is not None
            writer = target.begin(entry.object)
            writer.write(reader.read(0, entry.object.size))
            writer.commit()
            reader.close()


def sdk_bootstrap(instance: str = "pilot") -> Any:
    """A bootstrap of the SDK's own type, as the SDK host reads one."""
    from awere_sdk._launch.bootstrap import Bootstrap, Connection

    return Bootstrap(1, 0, 0, Connection("fd", fd=0), 1 << 20, instance, "m:C", 10**9)
