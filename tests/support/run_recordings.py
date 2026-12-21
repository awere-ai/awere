"""Recorded-input fixtures and exports from real preparatory mediator runs.

Socket-free unit inputs use the actual client encoder and mediator admission;
L2 comparisons always install a recording exported from a real preparation run.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from fractions import Fraction
from pathlib import Path
from typing import Any

from awere.attempt.recordings import RecordingObjects, body_refs
from awere.base.canonical import canonical_bytes
from awere.network.attempt import payload_of
from awere.network.replay import entries
from awere.network.table import Route, RouteTable
from awere.network.wire import record
from awere.runs.history import open_run, source_recording
from tests.support.run_properties import Case
from tests.support.run_property_requests import encoded_request

ROUTE = "plain.test"


def url(case: Case) -> str:
    return (
        "http://plain.test/value"
        if case.repeated_requests
        else "http://plain.test/{n}/{step}"
    )


def body_ref(data: bytes) -> dict[str, Any]:
    return {
        "digest": "sha256:" + hashlib.sha256(data).hexdigest(),
        "size": len(data),
        "media_type": "application/octet-stream",
    }


def make_recording(case: Case) -> RecordingObjects:
    bodies: dict[str, bytes] = {}

    def put(data: bytes) -> Mapping[str, object]:
        ref = body_ref(data)
        bodies[ref["digest"]] = data
        return ref

    table = RouteTable(
        (
            Route(
                0,
                ROUTE,
                scheme="http",
                host=ROUTE,
                port=80,
                duration=Fraction(case.network_duration),
            ),
        ),
        {"n0": (0,)},
    )
    records = []
    for cursor, _ in enumerate(case.actions):
        for step in ("a", "b"):
            index = len(records)
            status = case.statuses[index % len(case.statuses)]
            tag = (
                (str(cursor + 1), 1 if step == "a" else 3)
                if case.network in ("tagged", "open-task")
                else None
            )
            effective = encoded_request(
                table, "GET", url(case).format(n=cursor, step=step), tag=tag
            ).effective
            message = record(
                network=index + 1,
                phase="settled",
                source="n0",
                execution=f"prepare-{cursor}",
                route=1,
                scheme=effective.scheme,
                host=effective.host,
                port=effective.port,
                method=effective.method,
                target=effective.target,
                headers=tuple(
                    (k.encode("latin-1"), v.encode("latin-1"))
                    for k, v in effective.headers
                ),
                body=effective.body,
                outcome="ok",
                resolved=1,
                status=status,
                response_body=case.bodies[index % len(case.bodies)].encode(),
                task=str(cursor + 1) if case.network in ("tagged", "open-task") else "",
                sent=(1 if step == "a" else 3)
                if case.network in ("tagged", "open-task")
                else 0,
                start=10 * index + 1,
                end=10 * index + 2,
                first=10 * index + 1,
                last=10 * index + 2,
            )
            records.append(("prepare", payload_of(message, table, put, t=cursor)))
    exchanges = [
        entry.exchange()
        for entry in entries(records, lambda ref: bodies[str(ref["digest"])])
    ]
    return RecordingObjects(
        canonical_bytes(exchanges),
        {digest: (ref, bodies[digest]) for digest, ref in body_refs(exchanges).items()},
    )


def recorded_document(
    case: Case, base: dict[str, Any], source_run: str
) -> dict[str, Any]:
    """A recording target is always recorded, including restore's fresh suffix."""
    if case.network == "none":
        return base
    if case.network != "sequential":
        base["components"]["routed"] = {"path": "packages/routed"}
        base["instances"]["n0"]["component"] = "routed"
    source = base["instances"]["n0"]
    source["network"] = [ROUTE]
    # A fixture mismatch should fail at its first request, not retry/shrink for minutes.
    source["retry"] = "none"
    source["config"]["mode"] = (
        "untagged" if case.network == "sequential" else case.network
    )
    source["config"]["url"] = url(case)
    base["network"] = {
        "routes": {
            ROUTE: {
                "target": {"recording": {"run": source_run}},
                "scheme": "http",
                "duration_source": {
                    "kind": "declared",
                    "duration": case.network_duration,
                },
            }
        }
    }
    return base


def live_document(
    case: Case, base: dict[str, Any], *, requests: int | str = "none"
) -> dict[str, Any]:
    """Complete live route declaration for preparation and negative witnesses."""
    result = recorded_document(case, base, "unused-preparation-recording")
    result["network"]["routes"][ROUTE] = {
        "target": "real",
        "scheme": "http",
        "timeout": "5",
        "limits": {"requests": requests, "bytes": "none"},
        "side_effects": False,
        "duration_source": {"kind": "declared", "duration": case.network_duration},
    }
    return result


def recording_from(source: Path) -> RecordingObjects:
    """Read the recorded route of a completed preparatory run."""
    with open_run(source) as history:
        return source_recording(history, ROUTE)
