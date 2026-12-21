"""``spec/vectors/host-protocol-1*.json`` reproduce through the SDK's protocol code.

Failure cases check how the SDK decodes the envelope and its body. The framework
suite checks the window ledger and which failure classes a host can send.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest
from sdk_vectors import (
    VectorCase,
    decode_failure,
    load_vector_cases,
    run_frames,
    run_handshake,
    run_message,
    run_objects,
    run_snapshot,
    run_value,
    same,
)

from awere_sdk._protocol.codec import MessageCodec

_RUNNERS: dict[str, Callable[[dict[str, object]], dict[str, object]]] = {
    "frames": run_frames,
    "messages": run_message,
    "handshake": run_handshake,
    "objects": run_objects,
    "snapshots": run_snapshot,
    "values": run_value,
}
_GROUPS = (*_RUNNERS, "failures")


def _params() -> list[object]:
    return [
        pytest.param(name, case, id=f"{name}-{case.name}")
        for name in _GROUPS
        for case in load_vector_cases(f"host-protocol-1-{name}.json")
    ]


@pytest.mark.parametrize(("group", "case"), _params())
def test_host_protocol_1_vector(group: str, case: VectorCase) -> None:
    if group == "failures":
        actual = decode_failure(case.input)
        if isinstance(case.expected, dict) and case.expected.get("error") == (
            "failure_class_invalid"
        ):
            assert "ok" in actual, actual
        else:
            assert same(actual, case.expected), (actual, case.expected)
        return
    actual = _RUNNERS[group](case.input)
    assert same(actual, case.expected), (actual, case.expected)


def test_every_message_kind_has_a_vector() -> None:
    kinds = set(MessageCodec("framework").catalogue.kinds)
    seen: set[str] = set()
    for case in load_vector_cases("host-protocol-1-messages.json"):
        text = case.input.get("json")
        if (
            isinstance(text, str)
            and isinstance(case.expected, dict)
            and "ok" in case.expected
        ):
            seen.add(json.loads(text)["kind"])
    assert seen == kinds
