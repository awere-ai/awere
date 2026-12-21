"""Builders and a stub resolver for the contract 1.0 manifest, run spec and lock tests."""

from __future__ import annotations

import copy
import hashlib
from dataclasses import dataclass, field
from typing import Any

from awere.base.canonical import JsonValue
from awere.base.schema.compat import SchemaRef
from awere.lock.resolver import FrameworkSupport, ResolutionError, ResolvedComponent
from awere.lock.runspec import ComponentRef

ZERO = "sha256:" + "0" * 64

SPEC_SUPPORT = FrameworkSupport(
    versions={1: (0, 0)},
    features=frozenset(
        {"shared_object_store", "wake_on", "measured", "real_component"}
    ),
    framework_version="spec",
)
"""The feature set used to plan specification fixtures."""


def digest_of(text: str) -> str:
    return "sha256:" + hashlib.sha256(text.encode()).hexdigest()


def schema_document(
    schema_id: str = "test.msg", version: str = "1.0", *, optional: tuple[str, ...] = ()
) -> dict[str, JsonValue]:
    """A small schema: root `Msg` with a required `text` and optional integer fields."""
    fields: dict[str, JsonValue] = {"text": {"type": "string"}}
    for name in optional:
        fields[name] = {"type": "int", "optional": True, "default": 0}
    return {
        "format": "awere.schema",
        "format_version": 1,
        "id": schema_id,
        "version": version,
        "root": {"type": "Msg"},
        "types": {"Msg": {"type": "struct", "fields": fields}},
    }


def config_schema_document() -> dict[str, JsonValue]:
    return {
        "format": "awere.schema",
        "format_version": 1,
        "id": "test.config",
        "version": "1.0",
        "root": {"type": "Config"},
        "types": {
            "Config": {
                "type": "struct",
                "fields": {
                    "name": {"type": "string"},
                    "scale": {"type": "int", "optional": True, "default": 1},
                },
            }
        },
    }


def port(
    name: str,
    direction: str,
    *,
    schema: str = "test.msg",
    version: str = "1.0",
    role: str = "data",
) -> dict[str, JsonValue]:
    return {
        "name": name,
        "direction": direction,
        "schema": {"id": schema, "version": version},
        "role": role,
    }


PROTOCOL = {"versions": {"1": {"minor_min": 0, "minor_max": 0}}, "features": []}


def manifest(
    ports: list[dict[str, JsonValue]] | None = None, **fields: Any
) -> dict[str, JsonValue]:
    """A manifest document of a deterministic component; `fields` override or add
    members."""
    document: dict[str, JsonValue] = {
        "format": "awere.manifest",
        "version": 1,
        "entry": "main",
        "host": {"command": ["awere-host"]},
        "ports": [*ports]
        if ports is not None
        else [port("in", "in"), port("out", "out")],
        "config_schema": {"id": "test.config", "version": "1.0"},
        "protocol": copy.deepcopy(PROTOCOL),
        "deterministic": True,
    }
    document.update(fields)
    return document


def instance(component: str = "c", **fields: Any) -> dict[str, JsonValue]:
    document: dict[str, JsonValue] = {
        "component": component,
        "config": {"name": "x"},
        "launch": {"launcher": "local"},
    }
    document.update(fields)
    return document


def run_spec(
    instances: dict[str, dict[str, JsonValue]],
    *,
    components: dict[str, str] | None = None,
    connections: list[tuple[str, str]] | None = None,
    options: dict[str, JsonValue] | None = None,
    **extra: Any,
) -> dict[str, JsonValue]:
    """A run spec; every component key `a` defaults to the path `pkg/a`."""
    keys = {i["component"] for i in instances.values()}
    keys |= {p["component"] for p in extra.get("dynamic_instances", [])}
    document: dict[str, JsonValue] = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            key: {"path": (components or {}).get(str(key), f"pkg/{key}")}
            for key in sorted(map(str, keys))
        },
        "instances": instances,
        "connections": [{"from": a, "to": b} for a, b in (connections or [])],
        "options": {"isolation": "debug"},
    }
    if options is not None:
        document["options"] = {"isolation": "debug", **options}
    document.update(extra)
    return document


@dataclass
class StubResolver:
    """Resolves paths and digests from dictionaries, schemas from documents."""

    components: dict[str, ResolvedComponent] = field(default_factory=dict)
    schemas: dict[tuple[str, str], JsonValue] = field(default_factory=dict)

    def add_component(
        self, path: str, document: dict[str, JsonValue], cited_object: str | None = None
    ) -> str:
        cited_object = cited_object or digest_of(f"object:{path}")
        self.components[path] = ResolvedComponent(cited_object, document)
        self.components[cited_object] = self.components[path]
        return cited_object

    def add_schema(self, document: dict[str, JsonValue]) -> None:
        self.schemas[(str(document["id"]), str(document["version"]))] = document

    def component(self, ref: ComponentRef) -> ResolvedComponent:
        key = ref.path if ref.path is not None else ref.digest
        if key not in self.components:
            raise ResolutionError(f"no component {key}")
        return self.components[key]

    def schema(self, ref: SchemaRef) -> JsonValue:
        key = (ref.id, str(ref.version))
        if key not in self.schemas:
            raise ResolutionError(f"no schema {ref}")
        return self.schemas[key]


def stub_resolver(**components: dict[str, JsonValue]) -> StubResolver:
    """A resolver with the test schemas and components `pkg/<name>` from keyword args."""
    resolver = StubResolver()
    resolver.add_schema(config_schema_document())
    for schema_id, version in (
        ("test.msg", "1.0"),
        ("test.msg", "2.0"),
        ("test.other", "1.0"),
        ("awere.dynamic-instances", "1.0"),
    ):
        resolver.add_schema(schema_document(schema_id, version))
    resolver.add_schema(schema_document("test.msg", "1.1", optional=("extra",)))
    resolver.add_schema(schema_document("test.msg", "1.2", optional=("extra", "more")))
    for name, document in components.items():
        resolver.add_component(f"pkg/{name}", document)
    return resolver


def lock_as_version(document: Any, version: int) -> Any:
    """Build an unsupported-version lock fixture from a planned lock."""
    result = copy.deepcopy(document)
    result["version"] = version
    groups = result["dynamic_instances"]
    for item in [*result["instances"].values(), *groups]:
        for member in ("data_bindings", "port_kinds", "deterministic"):
            item.pop(member, None)
        if version < 3:
            item.pop("network_bindings", None)
        item["launch"]["mounts"] = []
    for group in groups:
        group.pop("lookahead", None)
        group.pop("duration_source", None)
    return result
