"""Schemas, run specs and a resolver for the SDK example components (end-to-end tests).

The schemas are kept here in code. A component package carries no schemas: `ROOT` is a
copy of `sdk_components` made once per process, each component packed (`awere-sdk
pack`), and `SCHEMA_POOL` is a schema pool that holds `SCHEMAS`. `LOADED` holds the
same packages unpacked with their manifests, for tests that load a component in this
process. `resolver()` resolves the packages below `ROOT` with that pool; `local_resolver` does the same for packages a
test makes, and `import_schemas` puts `SCHEMAS` into an experiment directory's pool.
"""

from __future__ import annotations

import atexit
import tempfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from awere_sdk._engine import Engine
from awere_sdk._load import load_component, purge
from awere_sdk._manifest import FEATURES
from awere_sdk._protocol.objects import MemoryObjectBackend
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import JsonValue

from awere.base.filesystem import remove_tree
from awere.base.generated import host_protocol_1 as framework_wire
from awere.localrun.component_pool import MANIFEST_FILE, PackageResolver
from awere.localrun.wire import advance_body, sched_result
from awere.schedule.model import (
    ComponentDecl,
    Connection,
    PortKind,
    ScheduleSpec,
    TimerSet,
)
from awere.schemas.pool import SchemaPool
from tests.support.packing import pack_tree, unpacked
from tests.support.schedule_harness import start
from tests.support.schema_packages import pool_of
from tests.support.sdk_schemas import SCHEMAS

SOURCE = Path(__file__).resolve().parent / "sdk_components"
"""The SDK example packages as they are in the repository, without schemas."""


def _staged() -> tuple[Path, Path, SchemaPool]:
    base = Path(tempfile.mkdtemp(prefix="awere-sdk-components-"))
    atexit.register(remove_tree, base)
    target = base / "sdk_components"
    pack_tree(SOURCE, target)
    loaded = base / "loaded"
    for package in sorted(target.glob(f"*/{MANIFEST_FILE}")):
        unpacked(package.parent, loaded / package.parent.name)
    return target, loaded, pool_of(base / ".awere" / "schemas", SCHEMAS.values())


ROOT, LOADED, SCHEMA_POOL = _staged()
"""The SDK example packages, the same unpacked for loading in this process, and a schema
pool that holds `SCHEMAS`."""


def schema_pool(
    directory: Path, schemas: Mapping[tuple[str, str], JsonValue] | None = None
) -> SchemaPool:
    """A schema pool at `directory` holding `schemas` (default: `SCHEMAS`); in an
    experiment directory `directory` is its `schemas/`."""
    found = SCHEMAS if schemas is None else schemas
    return pool_of(directory, found.values())


def import_schemas(
    experiment: Path, schemas: Mapping[tuple[str, str], JsonValue] | None = None
) -> Path:
    """Put `schemas` (default: `SCHEMAS`) into the schema pool of the experiment
    directory `experiment` (or of the directory a `components/` pool is in);
    return `experiment`."""
    schema_pool(experiment / "schemas", schemas)
    return experiment


def local_resolver(
    base: Path, schemas: Mapping[tuple[str, str], JsonValue] | None = None
) -> PackageResolver:
    """Resolves packages below `base` in place (no component pool), with a schema pool
    of `schemas` (default: `SCHEMAS`) beside `base`."""
    if schemas is None:
        return PackageResolver(None, base, SCHEMA_POOL)
    return PackageResolver(
        None, base, schema_pool(base.parent / f"{base.name}-schemas", schemas)
    )


def resolver() -> PackageResolver:
    """Resolves the packages below `ROOT` in place (no component pool), with the
    schemas of `SCHEMA_POOL`; every package is resolved already."""
    found = PackageResolver(None, ROOT, SCHEMA_POOL)
    for manifest in sorted(ROOT.glob(f"*/{MANIFEST_FILE}")):
        found.add(manifest.parent)
    return found


def _instance(component: str, **fields: Any) -> dict[str, Any]:
    return {
        "component": component,
        "config": {},
        "launch": {"launcher": "local"},
        **fields,
    }


def turn_based_spec(end: str = "2", **options: Any) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            "world": {"path": "turn_world"},
            "agent": {"path": "turn_agent"},
        },
        "instances": {
            "world": _instance("world"),
            "agent": _instance("agent", config={"name": "ada"}),
        },
        "connections": [
            {"from": "world.observation", "to": "agent.observation"},
            {"from": "agent.action", "to": "world.action"},
        ],
        "options": {"isolation": "debug", "end": {"logical_end": end}, **options},
    }


def ask_spec(**options: Any) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            "client": {"path": "ask_client"},
            "server": {"path": "ask_server"},
        },
        "instances": {
            "client": _instance("client", run_ending=True),
            "server": _instance("server"),
        },
        "connections": [
            {"from": "client.ask", "to": "server.question"},
            {"from": "server.reply", "to": "client.answer"},
        ],
        "options": {"isolation": "debug", "end": {"logical_end": "10"}, **options},
    }


# The same components in this process, behind the scheduler harness -------------------


class InProcess:
    """An SDK component behind the scheduler harness, speaking the wire shapes."""

    def __init__(self, engine: Engine, config: object, timebase: int) -> None:
        self.engine, self.config, self.timebase = engine, config, timebase

    def initialize(self, t0: int) -> list[TimerSet]:
        timers = self.engine.initialize(
            wire.InitializeBody(
                config=cast(JsonValue, self.config),
                environment=wire.Environment(),
                t0=t0,
                timebase=self.timebase,
            )
        )
        return [TimerSet(t.id, t.at) for t in timers]

    def advance(self, request: Any) -> Any:
        # The SDK engine and the framework each have their own copy of the wire types:
        # a body crosses between them as its encoding, as on the wire.
        body = wire.AdvanceBody.decode(advance_body(request).encode())
        result = self.engine.advance(body, evidence=lambda record, objects: None)
        return sched_result(framework_wire.AdvancedBody.decode(result.encode()))


@pytest.fixture
def example_path(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("turn_world", "turn_agent", "ask_client", "ask_server"):
        monkeypatch.syspath_prepend(str(LOADED / name))
    yield
    for name in ("turn_world", "turn_agent", "ask_client", "ask_server"):
        purge(name)


def in_process(entry: str, config: object, name: str) -> InProcess:
    loaded = load_component(entry)
    engine = Engine(
        loaded.component,
        name,
        features=frozenset(FEATURES),
        objects=MemoryObjectBackend(),
    )
    return InProcess(engine, config, 10**9)


def turn_based_executor() -> Any:
    ticks = 10**8
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("agent", lookahead=ticks),
            ComponentDecl("world", lookahead=ticks),
        ),
        connections=(
            Connection("world", "observation", "agent", "observation"),
            Connection("agent", "action", "world", "action"),
        ),
        end_time=2 * 10**9,
    )
    return start(
        spec,
        {
            "world": in_process("turn_world:World", {}, "world"),
            "agent": in_process("turn_agent:Agent", {"name": "ada"}, "agent"),
        },
    )


def ask_executor() -> Any:
    spec = ScheduleSpec(
        instances=(
            ComponentDecl("client", run_ending=True, ports={"ask": PortKind.REQUEST}),
            ComponentDecl("server", lookahead=10**8, ports={"reply": PortKind.REPLY}),
        ),
        connections=(
            Connection("client", "ask", "server", "question"),
            Connection("server", "reply", "client", "answer"),
        ),
        end_time=10 * 10**9,
    )
    return start(
        spec,
        {
            "client": in_process("ask_client:Client", {}, "client"),
            "server": in_process("ask_server:Server", {}, "server"),
        },
    )
