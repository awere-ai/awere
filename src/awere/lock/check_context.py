"""The check context of planning (spec S6 6.6): what every planning check reads.

`Context` holds the run spec with its resolved components, schemas, network packages
and the framework's support; `Link` is a connection whose two ports were found. The
checks are functions of a `Context` in `component_checks`, `network_checks` and
`package_checks`, and return `Refusal` values (or `Notice` values);
`awere.lock.planning` runs them in a fixed order. Instances whose component could not
be resolved are skipped by the checks; the resolution failure is itself a refusal.
Planning resolves these network values and lists them in `awere run --plan` (S9 9.6.2).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import cast

from awere.base.canonical import JsonValue
from awere.base.lock.manifest import Manifest, PortDecl
from awere.base.lock.netpackage import NetworkPackage
from awere.base.schema.compat import SchemaRef
from awere.base.schema.model import Schema
from awere.lock.resolver import FrameworkSupport, KnownBadList
from awere.lock.runspec import ComponentRef, Connection, InstanceSpec, RunSpec


@dataclass(frozen=True, slots=True)
class Component:
    """A resolved component: package_digest, parsed manifest and manifest digest."""

    ref: ComponentRef
    package_digest: str
    manifest: Manifest
    manifest_digest: str


@dataclass(frozen=True, slots=True)
class Context:
    """Everything the checks read."""

    spec: RunSpec
    components: Mapping[str, Component]
    """Resolved components by run spec component key; failed keys are absent."""
    schemas: Mapping[SchemaRef, Schema]
    support: FrameworkSupport
    known_bad: KnownBadList
    internal_launchers: bool = False
    """Whether a run spec may name the internal launcher `peer`: only the conformance
    suite's own."""
    packages: Mapping[str, NetworkPackage] = field(default_factory=dict)
    """The manifests of the selected network packages, by key; failed keys are absent."""
    real_time: bool = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(
            self, "real_time", self.spec.options.clock.kind == "real_time"
        )

    def instance_component(self, instance: str) -> Component | None:
        return self.components.get(self.spec.instances[instance].component)

    def uses(self) -> list[tuple[str, Component, InstanceSpec | None]]:
        """Every use of a component: instances, then dynamic instances of groups."""
        result: list[tuple[str, Component, InstanceSpec | None]] = []
        for name, instance in sorted(self.spec.instances.items()):
            component = self.components.get(instance.component)
            if component is not None:
                result.append((name, component, instance))
        for group in self.spec.dynamic_instances:
            component = self.components.get(group.component)
            if component is not None:
                result.append((f"group {group.id}", component, None))
        return result

    def has_real_component(self) -> bool:
        return any(c.manifest.driving == "real" for _, c, _ in self.uses())


@dataclass(frozen=True, slots=True)
class Link:
    """A connection whose endpoints were found: both ports and their components."""

    connection: Connection
    source_instance: str
    target_instance: str
    source: PortDecl
    target: PortDecl
    source_component: Component
    target_component: Component
    owner: str
    """`run` for the run's connections, else `group <id>`."""

    def text(self) -> str:
        return f"connection {self.connection.source} -> {self.connection.target}"


@dataclass(frozen=True, slots=True)
class NetworkUse:
    """The network settings of an instance or a group of dynamic instances."""

    label: str
    """How the credential checks name it: the instance, or `group <id>`."""
    where: str
    """`instance <name>` or `group <id>`."""
    component: Component
    listed: tuple[str, ...]
    """The routes it lists (`network`)."""
    bindings: Mapping[str, str]
    granted: Mapping[str, str]
    environment: Mapping[str, str]
    allowed: bool
    """`allow_insecure_credentials`."""


@dataclass(frozen=True, slots=True)
class NetworkNeed:
    """A credential need on a network name of a manifest (S2 2.3 item 11)."""

    name: str
    """The network name."""
    route: str | None
    """The route key it reaches, including a bound name’s binding."""
    need: str
    position: Mapping[str, JsonValue]
    placeholder: Mapping[str, JsonValue]
    """`{"environment": NAME}` or `{"file": PATH}`."""


@dataclass(frozen=True, slots=True)
class DeclaredName:
    """What an instance or group declares on one network name, with what the run spec
    binds to it: the list of `awere run --plan` (S9 9.6.2)."""

    use: str
    """`instance <name>` or `group <id>`."""
    name: str
    optional: bool
    route: str | None
    """The route that reaches the name, the name itself or `*`; None for no route."""
    target: JsonValue
    """The route's target; None for no route."""
    needs: tuple[tuple[NetworkNeed, str | None], ...]
    """Each need on the name with the identity granted to it, if any."""


def network_routes(spec: RunSpec) -> Mapping[str, Mapping[str, JsonValue]]:
    routes = spec.network.get("routes", {})
    return cast(Mapping[str, Mapping[str, JsonValue]], routes)
