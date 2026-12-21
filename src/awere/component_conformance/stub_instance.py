"""The stub dynamic instance that a scenario's group of dynamic instances instantiates (S3 3.8).

A component that manages dynamic instances (a World that adds and removes them) has a
request port and a reply port of `awere.dynamic-instances`, and the framework answers its
requests from a group of the run. A package scenario has no group, so every `add`
would be refused as `unknown_group`. For such a component the check therefore adds a
group whose dynamic instances are this stub: a component of this suite that never sets a
timer, sends nothing and ignores what it gets. The framework answers `add` with `added`
(or `refused` at `max_instances`), and `remove` with `removed`, exactly as in a run with a
real component, so the subject's handling of every reply is exercised.

The stub also stands for the receivers of directed outputs (S3 3.3 item 5). A package
scenario wires no plain output port, so every `to=` would be `output_receiver_unknown`.
The stub therefore mirrors the subject's plain output ports as inputs: the check connects
them to the group's dynamic instances, and to one instance of the stub for each name of the
scenario's `receivers`.

`write_stub_instance` writes the package of the stub into a directory; like the requester
it is an ordinary component package, checked by the same runtime. Its bundle holds one
file, `host`, the fixed file `PEER_HOST` of the requester that nothing executes; the stub
is served by the suite's own host program (`awere.component_conformance.stub_instance_host`)
as a task of the `awere` process, under the launcher `peer` (`peer.py`).
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.tar import Entry, write_tar_file
from awere.component_conformance.requester import (
    CONFIG_SCHEMA,
    HOST_PROGRAM,
    PEER_HOST,
)
from awere.package.layout import BUNDLE_FILE, MANIFEST_FILE
from awere.schemas.builtin import DYNAMIC_INSTANCE_SCHEMAS

STUB = "stub-instance"
"""The key of the stub in the run spec of a check: the group's `component`."""
ENTRY = "stub-instance"
"""The stub's entry name; its host serves no other component."""
HOST_MODULE = "awere.component_conformance.stub_instance_host"
PORTS_FILE = "ports.json"
"""The stub's input ports, in its bundle, which its host restates in `hello`."""
DEFAULT_GROUP = "member"
"""The group id when the scenario names none."""
DEFAULT_MAX_INSTANCES = 3
"""The group's `max_instances` when the scenario states none: low enough that a World
that keeps adding sees `refused` (S3 3.8)."""


def declares_dynamic_instances(manifest: Mapping[str, JsonValue]) -> bool:
    """Whether the subject has a dynamic-instance request port (an output of the schema)."""
    ports = manifest.get("ports")
    for port in ports if isinstance(ports, list) else []:
        if not isinstance(port, dict) or port.get("direction") != "out":
            continue
        schema = port.get("schema")
        if isinstance(schema, dict) and schema.get("id") in DYNAMIC_INSTANCE_SCHEMAS:
            return True
    return False


def plain_outputs(subject: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
    """The subject's output ports that a directed output may use (S3 3.3 item 5):
    roles `data` and `control`, without the dynamic-instance ports."""
    ports = subject.get("ports")
    found: list[dict[str, JsonValue]] = []
    for port in ports if isinstance(ports, list) else []:
        if not isinstance(port, dict) or port.get("direction") != "out":
            continue
        schema = port.get("schema")
        if isinstance(schema, dict) and schema.get("id") in DYNAMIC_INSTANCE_SCHEMAS:
            continue
        if port.get("role", "data") in ("data", "control"):
            found.append(port)
    return found


def mirrored(outputs: Sequence[Mapping[str, JsonValue]]) -> list[JsonValue]:
    """Input ports with the names and schemas of the subject's `outputs`."""
    return [
        {
            "name": port["name"],
            "direction": "in",
            "role": "data",
            "schema": port["schema"],
        }
        for port in outputs
    ]


def manifest(ports: Sequence[JsonValue] = ()) -> dict[str, JsonValue]:
    """The stub's manifest: the mirrored `ports`, an empty configuration."""
    return {
        "format": "awere.manifest",
        "version": 1,
        "entry": ENTRY,
        "host": {"command": [HOST_PROGRAM]},
        "ports": list(ports),
        "config_schema": {"id": CONFIG_SCHEMA, "version": "1.0"},
        "deterministic": True,
        "snapshot": True,
        "protocol": {
            "versions": {"1": {"minor_min": 0, "minor_max": 0}},
            "features": [],
        },
    }


def launcher() -> bytes:
    """The stub's `host`: the fixed file of the requester, `PEER_HOST`."""
    return PEER_HOST


def write_stub_instance(directory: Path, ports: Sequence[JsonValue] = ()) -> None:
    """Write the package of the stub, with the input `ports`, into the new directory
    `directory`. The bundle carries the ports to the stub's host."""
    directory.mkdir(parents=True)
    (directory / MANIFEST_FILE).write_bytes(canonical_bytes(manifest(ports)))
    os.chmod(directory / MANIFEST_FILE, 0o644)
    write_tar_file(
        directory / BUNDLE_FILE,
        [
            Entry(HOST_PROGRAM, True, launcher()),
            Entry(PORTS_FILE, False, canonical_bytes(list(ports))),
        ],
    )
