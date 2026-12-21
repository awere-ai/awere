"""``spec/vectors/host-protocol-1*.json`` reproduce through the reference implementation."""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from awere.base.protocol.codec import MessageCodec
from tests.support.protocol_vectors import (
    run_evidence,
    run_failure,
    run_frames,
    run_handshake,
    run_message,
    run_objects,
    run_snapshot,
    run_value,
)
from tests.support.vectors import VectorCase, load_vector_cases

_RUNNERS: dict[str, Callable[[dict[str, object]], dict[str, object]]] = {
    "frames": run_frames,
    "messages": run_message,
    "handshake": run_handshake,
    "objects": run_objects,
    "evidence": run_evidence,
    "snapshots": run_snapshot,
    "failures": run_failure,
    "values": run_value,
}


def _same(actual: object, expected: object) -> bool:
    """Equality that tells integers, floats and booleans apart."""
    if type(actual) is not type(expected):
        return False
    if isinstance(actual, dict) and isinstance(expected, dict):
        return actual.keys() == expected.keys() and all(
            _same(actual[key], expected[key]) for key in actual
        )
    if isinstance(actual, list) and isinstance(expected, list):
        return len(actual) == len(expected) and all(
            _same(a, e) for a, e in zip(actual, expected, strict=True)
        )
    return actual == expected


def _params() -> list[object]:
    return [
        pytest.param(name, case, id=f"{name}-{case.name}")
        for name in _RUNNERS
        for case in load_vector_cases(f"host-protocol-1-{name}.json")
    ]


@pytest.mark.parametrize(("group", "case"), _params())
def test_host_protocol_1_vector(group: str, case: VectorCase) -> None:
    actual = _RUNNERS[group](case.input)
    assert _same(actual, case.expected), (actual, case.expected)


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


def test_per_message_limits_on_successive_calls() -> None:
    from awere.base.generated import host_protocol_1 as wire
    from awere.base.protocol.errors import ProtocolViolation
    from awere.protocol.framework import _check_advanced

    declarations = wire.Declarations(
        retry="none",
        ports=(
            wire.PortDeclaration(
                direction="out",
                name="ask",
                role="request",
                schema=wire.SchemaReference(id="test.ask", version="1.0"),
            ),
        ),
    )
    limits = wire.FrameworkLimits(
        frame_limit=1048576,
        chunk_size=65536,
        evidence_window=1,
        max_digests=1,
        max_requests=1,
        max_timers=1,
    )
    for case in load_vector_cases("host-protocol-1-limits.json"):
        results = case.input["results"]
        assert isinstance(results, list)
        outcomes = []
        for result in results:
            message = wire.AdvancedBody.decode(json.dumps(result).encode())
            try:
                _check_advanced(message, declarations, limits)
            except ProtocolViolation as error:
                outcomes.append(error.code)
            else:
                outcomes.append("ok")
        assert {"outcomes": outcomes} == case.expected
