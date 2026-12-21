"""The requester that a scenario's `requests` put beside the subject (S2 2.13 item 4).

A component that answers requests (a model gateway, a tool server) has request-role
input ports and reply-role output ports. A value injected on a request port is not a
request, so the replier could not answer it (S3 3.4). A scenario's `requests` therefore
add one more instance to the run, `requester`: a component of this suite that sends
each request at its time, as a proper request with an id, on a request port that is
connected to the subject's, and receives the replies on reply ports connected back.
The framework checks the subject's replies like those of any run: against the schema of
the reply port, and as answers to a request that the subject received (S3 3.4 item 3).

`write_requester` writes the package of the requester into a directory; it is checked
by the same runtime as any component. Its manifest is written here, and its bundle holds
two files: `host`, the fixed file `PEER_HOST` that the manifest's `host` names and that
nothing executes, and `requester.json`, the manifest and the requests that the requester
reads. The requester is served by the suite's own host program
(`awere.component_conformance.requester_host`), which runs as a task of the `awere`
process under the internal launcher `peer` (`peer.py`); no interpreter path is in the
package, so its digest does not depend on the machine. Like
every component package it carries no schemas: its ports reference the subject's
schemas, and its configuration schema is the built-in `awere.conformance.requester.config`.

The objects of a request are in `requester.json` as base64 text, so the package of the
requester holds every byte it sends: its host reads no other file and the package digest
covers them.
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from pathlib import Path

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.tar import Entry, write_tar_file
from awere.package.layout import BUNDLE_FILE, MANIFEST_FILE

REQUESTER = "requester"
"""The name of the instance (and of the component) that sends the requests."""
CONFIG_SCHEMA = "awere.conformance.requester.config"
"""The built-in schema of the requester's (empty) configuration."""
ENTRY = "requester"
"""The requester's entry name; its host serves no other component."""
HOST_PROGRAM = "host"
"""The launcher in the bundle root, which the manifest's `host` names."""
DATA_FILE = "requester.json"
"""The bundle file that holds the requester's manifest and requests."""
HOST_MODULE = "awere.component_conformance.requester_host"


def _mirrored(subject: Mapping[str, JsonValue]) -> list[dict[str, JsonValue]]:
    """The ports of the requester: for each request input port of the subject a request
    output port, and for each reply output port a reply input port, with the same
    names and schemas, so that the requester is wired to all of them as a real
    requester would be (S3 3.4 item 3)."""
    ports: list[dict[str, JsonValue]] = []
    declared = subject.get("ports")
    for port in declared if isinstance(declared, list) else []:
        if not isinstance(port, dict):
            continue
        role, direction = port.get("role"), port.get("direction")
        if (role, direction) == ("request", "in"):
            ports.append({**port, "direction": "out"})
        elif (role, direction) == ("reply", "out"):
            ports.append({**port, "direction": "in"})
    return sorted(ports, key=lambda port: str(port.get("name")))


def manifest(subject: Mapping[str, JsonValue]) -> dict[str, JsonValue]:
    """The requester's manifest for the subject whose manifest is `subject`."""
    ports: list[JsonValue] = list(_mirrored(subject))
    return {
        "format": "awere.manifest",
        "version": 1,
        "entry": ENTRY,
        "host": {"command": [HOST_PROGRAM]},
        "ports": ports,
        "config_schema": {"id": CONFIG_SCHEMA, "version": "1.0"},
        "deterministic": True,
        "snapshot": True,
        "protocol": {
            "versions": {"1": {"minor_min": 0, "minor_max": 0}},
            "features": [],
        },
    }


def connections(subject: Mapping[str, JsonValue], instance: str) -> list[JsonValue]:
    """The connections between the requester and the instance `instance` of the subject."""
    found: list[JsonValue] = []
    for port in _mirrored(subject):
        mine, theirs = f"{REQUESTER}.{port['name']}", f"{instance}.{port['name']}"
        found.append(
            {"from": mine, "to": theirs}
            if port["direction"] == "out"
            else {"from": theirs, "to": mine}
        )
    return found


PEER_HOST = (
    b"#!/bin/sh\n"
    b"# The conformance suite runs this component in its own process, under the\n"
    b"# launcher `peer` (awere.component_conformance.peer). This file only gives the\n"
    b"# manifest's `host` a program, and is never executed.\n"
    b"echo 'this component is served by the launcher peer, not by a program' >&2\n"
    b"exit 64\n"
)
"""The `host` file of the requester and of the stub: fixed bytes, in no way dependent on
the machine, so that the package digest is the same everywhere."""


def launcher() -> bytes:
    """The requester's `host`: the fixed file `PEER_HOST`."""
    return PEER_HOST


def write_requester(
    directory: Path,
    subject: Mapping[str, JsonValue],
    requests: Sequence[Mapping[str, JsonValue]],
) -> None:
    """Write the package of the requester for `subject` into the new directory
    `directory`."""
    document = manifest(subject)
    directory.mkdir(parents=True)
    (directory / MANIFEST_FILE).write_bytes(canonical_bytes(document))
    os.chmod(directory / MANIFEST_FILE, 0o644)
    data = canonical_bytes({"manifest": document, "requests": list(requests)})
    write_tar_file(
        directory / BUNDLE_FILE,
        [Entry(HOST_PROGRAM, True, launcher()), Entry(DATA_FILE, False, data)],
    )
