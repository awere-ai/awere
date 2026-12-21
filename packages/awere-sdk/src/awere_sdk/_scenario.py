"""Conformance scenarios in Python (`conformance.py` of a project).

A `Scenario` says how `awere component check` exercises one component class alone: its
configuration, the injections and requests and the end. `awere-sdk pack` writes it as
the development form of `conformance.json` (S2 2.13 item 4), with each `sdk.Object` of
a request value as a file `conformance-objects/sha256-<hex>`; `awere component pack`
converts that into the package form.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Any

from awere_sdk._component import Component, In, Serve, class_port
from awere_sdk._duration import format_duration
from awere_sdk._errors import AuthorError
from awere_sdk._schemas import Schema, codec_of
from awere_sdk._values import Duration, seconds, split_objects
from awere_sdk.canonical import JsonValue

OBJECTS_DIRECTORY = "conformance-objects"


@dataclass(frozen=True)
class Injection:
    """A value on an input port at a time of the scenario (`sdk.inject`)."""

    port: In[Any]
    value: object
    at: Fraction


@dataclass(frozen=True)
class ScenarioRequest:
    """A scheduled request to a served port in a conformance scenario."""

    port: Serve[Any, Any]
    value: object
    at: Fraction


def inject[T](port: In[T], value: T, /, *, at: Duration) -> Injection:
    """Schedule an input in a conformance scenario.

    Args:
        port: Input port read through the component class.
        value: Message in the input port's declared form.
        at: Nonnegative logical time in seconds.

    Raises:
        AuthorError: If the port type or time is invalid.
    """
    if not isinstance(port, In):
        raise AuthorError(f"sdk.inject takes an input port of the class, not {port!r}")
    return Injection(port, value, seconds(at))


def send_request[Q, R](
    port: Serve[Q, R], value: Q, /, *, at: Duration
) -> ScenarioRequest:
    """Schedule a request whose reply the conformance suite checks.

    Args:
        port: Served port read through the component class.
        value: Request payload in the served port's declared form.
        at: Nonnegative logical time in seconds.

    Raises:
        AuthorError: If the port type or time is invalid.
    """
    if not isinstance(port, Serve):
        raise AuthorError(
            f"sdk.send_request takes a served request port of the class, not {port!r}"
        )
    return ScenarioRequest(port, value, seconds(at))


DEFAULT_DYNAMIC_GROUP = "member"
"""The group that `awere-sdk check` declares for a component with a dynamic-instance
request port when the scenario names none."""
DEFAULT_MAX_INSTANCES = 3
"""The `max_instances` of that group when the scenario states none."""


class Scenario[C]:
    """The conformance scenario of one component class.

    A component with a dynamic-instance request port (an `sdk.Out` of
    `awere_sdk.dynamic_instances.DynamicInstance`) is checked with a group of dynamic
    instances: its `add` requests are answered `added` (or `refused` at `max_instances`)
    and its `remove` requests `removed`, as in a run. The group is named `dynamic_group`
    (default `"member"`) and holds at most `max_instances` instances at once (default 3).

    A scenario wires no plain output port, so `ctx.emit(..., to=)` needs a receiver to
    name: `receivers` lists instance names, and the check adds a stub instance for each,
    connected from every plain output port of the component. The dynamic instances of
    the group are connected from those ports too.

    Args:
        component: Component class the suite checks.
        config: Configuration supplied to that component.
        end: End time of the test in logical seconds.
        injections: Scheduled plain inputs.
        requests: Scheduled requests to served ports.
        deterministic: Whether the suite checks repeatability.
        run_ending: Whether the test requires the component to end the run.
        receivers: Stub receiver instance names for directed outputs.
        dynamic_group: Group name used to test dynamic-instance requests.
        max_instances: Maximum concurrent dynamic instances in the test group.

    Raises:
        AuthorError: If the end time is invalid.
    """

    def __init__(
        self,
        component: type[Component[C, Any]],
        /,
        *,
        config: C,
        end: Duration,
        injections: Sequence[Injection] = (),
        requests: Sequence[ScenarioRequest] = (),
        deterministic: bool = False,
        run_ending: bool = False,
        receivers: Sequence[str] = (),
        dynamic_group: str = DEFAULT_DYNAMIC_GROUP,
        max_instances: int = DEFAULT_MAX_INSTANCES,
    ) -> None:
        self.component = component
        self.config = config
        self.end = seconds(end)
        self.injections = tuple(injections)
        self.requests = tuple(requests)
        self.deterministic = deterministic
        self.run_ending = run_ending
        self.dynamic_group = dynamic_group
        self.max_instances = max_instances
        self.receivers = tuple(receivers)

    def document(
        self, config_schema: Schema[Any]
    ) -> tuple[dict[str, JsonValue], dict[str, bytes]]:
        """Encode the scenario and collect the bytes of its referenced objects.

        Args:
            config_schema: The schema through which the configuration is encoded.

        Returns:
            The scenario document and object bytes by file name under
            `conformance-objects/`.

        Raises:
            AuthorError: If a port is invalid or an injection or the config holds an object.
            SchemaError: If a value violates its schema.
        """
        objects: dict[str, bytes] = {}
        config = codec_of(config_schema).to_value(self.config)
        _, held = split_objects(config, "the scenario's config")
        if held:
            raise AuthorError("a scenario's config holds no object")
        injections: list[JsonValue] = []
        for item in self.injections:
            port = class_port(self.component, item.port, In)
            value = codec_of(port.schema).to_value(item.value)
            plain, held = split_objects(value, f"the injection on {port.name!r}")
            if held:
                raise AuthorError(
                    f"the injection on {port.name!r} holds an object; injections carry"
                    " no objects (S10 10.9): send it as a request, or leave it out",
                )
            injections.append(
                {"at": format_duration(item.at), "port": port.name, "value": plain}
            )
        requests: list[JsonValue] = []
        for item in self.requests:
            port = class_port(self.component, item.port, Serve)
            value = codec_of(port.schema).to_value(item.value)
            plain, held = split_objects(value, f"the request on {port.name!r}")
            body: dict[str, JsonValue] = {
                "at": format_duration(item.at),
                "port": port.name,
                "value": _nulled(plain, [at for at, _ in held]),
            }
            if held:
                listed: list[JsonValue] = []
                for at, found in held:
                    name = "sha256-" + found.digest.removeprefix("sha256:")
                    objects[name] = found.data
                    listed.append(
                        {
                            "pointer": at,
                            "file": f"{OBJECTS_DIRECTORY}/{name}",
                            "media_type": found.media_type,
                        }
                    )
                body["objects"] = listed
            requests.append(body)
        document: dict[str, JsonValue] = {
            "format": "awere.conformance-scenario",
            "version": 1,
            "config": config,
            "end": format_duration(self.end),
        }
        if injections:
            document["injections"] = injections
        if requests:
            document["requests"] = requests
        if self.deterministic:
            document["deterministic"] = True
        if self.run_ending:
            document["run_ending"] = True
        if (self.dynamic_group, self.max_instances) != (
            DEFAULT_DYNAMIC_GROUP,
            DEFAULT_MAX_INSTANCES,
        ):
            document["dynamic_instances"] = {
                "group": self.dynamic_group,
                "max_instances": self.max_instances,
            }
        if self.receivers:
            document["receivers"] = list(self.receivers)
        return document, objects


def _nulled(value: JsonValue, pointers: list[str]) -> JsonValue:
    """`value` with null at each pointer (the development form's object positions)."""
    if "" in pointers:
        return None
    for pointer in pointers:
        parts = [
            p.replace("~1", "/").replace("~0", "~") for p in pointer[1:].split("/")
        ]
        node: Any = value
        for part in parts[:-1]:
            node = node[int(part)] if isinstance(node, list) else node[part]
        last = parts[-1]
        if isinstance(node, list):
            node[int(last)] = None
        else:
            node[last] = None
    return value
