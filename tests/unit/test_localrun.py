"""The local runner's pieces: the scheduler view of a lock, port conformance of
objects, object-rooted schemas, object values in portable documents, and the
call watchdog's clock."""

from __future__ import annotations

import dataclasses
import json
from typing import cast

import pytest

from awere.base.canonical import JsonValue
from awere.base.generated import host_protocol_1 as wire
from awere.base.lock.manifest import Manifest
from awere.base.protocol.errors import ProtocolViolation
from awere.base.refusal import Notice
from awere.base.schema import (
    SchemaDocumentError,
    ValidationError,
    schema_from_value,
    validate,
)
from awere.localrun.component_pool import PackageResolver
from awere.localrun.hosts import PortSchemas
from awere.localrun.plan import plan_run, scheduler_spec
from awere.localrun.run import _continuation_port_notices
from awere.localrun.wire import advance_body, sched_result
from awere.logical_time.position import Position
from awere.schedule.model import (
    INSTANCE,
    CallRequest,
    InputView,
    ObjectReference,
    PortKind,
    get_objects,
    get_value,
    put_value,
)
from awere.schedule.state import decode_input, encode_input
from tests.support.sdk_examples import ROOT, SCHEMAS, resolver, turn_based_spec

REF = ObjectReference("sha256:" + "a" * 64, 3, "application/octet-stream")


def test_continuation_counts_injected_inputs_for_their_exact_ports() -> None:
    noticed = tuple(
        Notice("port_unconnected", f"{port} is unused", (port,))
        for port in ("agent.input", "agent.arm", "agent.misc")
    )
    state = {
        "components": {
            "agent": {
                "pending": [{"sender": "awere", "port": "input"}],
                "held": [
                    {"sender": "awere", "port": "arm"},
                    {"sender": "world", "port": "misc"},
                ],
            },
            "group-1": {
                "pending": [{"sender": "awere", "port": "misc"}],
                "held": [],
            },
        },
    }
    assert _continuation_port_notices(noticed, state) == (noticed[2],)


def _resolver() -> PackageResolver:
    return resolver()


def _manifest(name: str) -> Manifest:
    return Manifest.from_document(
        json.loads((ROOT / name / "manifest.json").read_text())
    )


def test_the_scheduler_view_has_populations_and_planned_injections() -> None:
    resolver = _resolver()
    document = {
        "format": "awere.run-spec",
        "version": 1,
        "credential_identities": {
            "token": {"use": "insecure_plaintext", "scope": "external-resource"}
        },
        "components": {"spawner": {"path": "spawner"}, "m": {"path": "pop_member"}},
        "instances": {
            "world": {
                "component": "spawner",
                "config": {},
                "launch": {"launcher": "local"},
            }
        },
        "dynamic_instances": [
            {
                "id": "agents",
                "component": "m",
                "connections": [
                    {"from": "world.obs", "to": "instance.obs"},
                    {"from": "instance.act", "to": "world.act"},
                ],
                "max_instances": 1,
                "managers": ["world"],
                "credentials": {"token": "token"},
                "allow_insecure_credentials": True,
            }
        ],
        "options": {
            "isolation": "debug",
            "end": {"logical_end": "3"},
            "injections": [
                {
                    "at": "1/2",
                    "instance": "world",
                    "port": "act",
                    "value": {"agent": "x", "action": 1, "observed": 0},
                }
            ],
        },
    }
    planned = plan_run(document, resolver, seed=1)
    assert planned.lock is not None, planned.refusals
    lock = planned.lock
    spec = scheduler_spec(lock, resolver.manifests())
    (group,) = spec.dynamic_instances
    assert group.managers == ("world",)
    assert group.instance.lookahead == lock.timebase // 10
    assert {(c.sender, c.receiver) for c in group.connections} == {
        ("world", INSTANCE),
        (INSTANCE, "world"),
    }
    (world,) = spec.instances
    assert world.ports == {
        "pop": PortKind.DYNAMIC_INSTANCE_REQUEST,
        "pop_reply": PortKind.DYNAMIC_INSTANCE_REPLY,
    }
    (injection,) = spec.injections
    assert injection.position == Position(lock.timebase // 2, 0)
    assert injection.instance == "world" and injection.port == "act"


def _whole(reference: wire.ObjectReference) -> wire.Output:
    return wire.Output(
        port="blob",
        object_pointers=("",),
        value=dataclasses.asdict(reference),
    )


def test_an_object_goes_only_to_a_port_that_declares_it() -> None:
    resolver = _resolver()
    blob = PortSchemas(_manifest("blob_source"), resolver)
    good = wire.ObjectReference(
        digest=REF.digest, media_type="application/octet-stream", size=3
    )
    blob.check(_whole(good))
    with pytest.raises(ProtocolViolation, match="media_type"):
        blob.check(_whole(dataclasses.replace(good, media_type="image/png")))
    with pytest.raises(ProtocolViolation, match="unknown field"):
        blob.check(wire.Output(port="blob", value={"x": 1}))
    with pytest.raises(ProtocolViolation, match="schema finds \\[''\\]"):
        blob.check(wire.Output(port="blob", value=dataclasses.asdict(good)))
    chaos = PortSchemas(_manifest("chaos"), resolver)
    with pytest.raises(ProtocolViolation, match="output_schema|out"):
        chaos.check(dataclasses.replace(_whole(good), port="out"))


def test_the_objects_of_a_value_are_exactly_those_its_schema_finds() -> None:
    """The framework compares the listed objects with the references at the
    positions where the port schema declares an object (S5 5.7.2, 5.14): one that
    is missing, extra, at another pointer or out of order is a protocol violation;
    a reference-shaped map in a `portable` member is exact data."""
    document = SCHEMAS[("doc.data", "1.0")]
    schemas = PortSchemas.__new__(PortSchemas)
    schemas.ports = {"doc": (schema_from_value(document), True)}
    png = wire.ObjectReference(digest=REF.digest, media_type="image/png", size=3)
    other = wire.ObjectReference(
        digest="sha256:" + "b" * 64, media_type="image/png", size=4
    )
    ref, ref2 = dataclasses.asdict(png), dataclasses.asdict(other)
    value = {
        "caption": "c",
        "image": ref,
        "gallery": {"a/b": ref2},
        "note": {"looks": ref},
    }
    listed = ("/gallery/a~1b", "/image")
    schemas.check(wire.Output(port="doc", object_pointers=listed, value=value))
    for objects in (
        listed[:1],
        (*listed, "/note/looks"),
        (listed[1], listed[0]),
        ("/gallery/a/b", listed[1]),
        (),
    ):
        with pytest.raises(ProtocolViolation, match="output_objects|its schema finds"):
            schemas.check(wire.Output(port="doc", object_pointers=objects, value=value))


def test_a_port_schema_without_a_root_lists_no_object() -> None:
    """Planning refuses such a schema; were one to reach the check, its port still
    lists no object (S5 5.7.2 item 2)."""
    schemas = PortSchemas.__new__(PortSchemas)
    schemas.ports = {"doc": (schema_from_value(SCHEMAS[("doc.data", "1.0")]), False)}
    schemas.check(wire.Output(port="doc", value={"anything": 1}))
    listed = ("/image",)
    with pytest.raises(ProtocolViolation, match="no root"):
        schemas.check(
            wire.Output(port="doc", object_pointers=listed, value={"image": 1})
        )


def test_a_schema_root_may_be_one_object() -> None:
    schema = schema_from_value(SCHEMAS[("blob.data", "1.0")])
    value = {"digest": REF.digest, "media_type": REF.media_type, "size": 3}
    assert validate(schema, value) == value
    with pytest.raises(ValidationError):
        validate(schema, {**value, "media_type": "text/plain"})
    broken = dict(cast(dict[str, object], SCHEMAS[("blob.data", "1.0")]))
    broken["root"] = {"type": "object", "media_types": ["b/a", "a/b"]}
    with pytest.raises(SchemaDocumentError):
        schema_from_value(cast(JsonValue, broken))


def test_objects_are_listed_next_to_values_in_documents_and_on_the_wire() -> None:
    at_root = ("",)
    assert put_value({}, 5) == {"value": 5}
    assert put_value({}, REF.to_json(), at_root) == {
        "value": REF.to_json(),
        "object_pointers": [""],
    }
    assert get_objects({"value": 1}) == ()
    assert get_objects({"object_pointers": [""]}) == at_root
    assert get_value({"value": None}) is None
    for malformed in (["/b", "/a"], ["/a", "/a"], [{"at": "", "ref": REF.to_json()}]):
        with pytest.raises(ValueError):
            get_objects({"object_pointers": malformed})
    request = CallRequest(
        component="b",
        execution="e",
        t=0,
        bound=None,
        timers=(),
        inputs=(
            InputView(
                "i",
                "in",
                0,
                0,
                {"x": REF.to_json()},
                "a",
                object_pointers=("/x",),
            ),
        ),
        batch_position=Position(0, 0),
        bound_position=None,
    )
    (item,) = advance_body(request).inputs
    assert item.value == {"x": REF.to_json()}
    assert list(item.object_pointers) == ["/x"]
    result = sched_result(
        wire.AdvancedBody(
            t_end=0,
            outputs=(
                wire.Output(
                    port="out",
                    object_pointers=("",),
                    value=REF.to_json(),
                ),
            ),
        )
    )
    assert result.outputs[0].value == REF.to_json()
    assert tuple(result.outputs[0].object_pointers) == at_root


def test_the_planned_turn_based_example_keeps_its_lookahead_in_ticks() -> None:
    resolver = _resolver()
    planned = plan_run(turn_based_spec(), resolver, seed=1)
    assert planned.lock is not None
    spec = scheduler_spec(planned.lock, resolver.manifests())
    assert {c.name: c.lookahead for c in spec.instances} == {
        "agent": planned.lock.timebase // 10,
        "world": planned.lock.timebase // 10,
    }


def test_encoded_inputs_round_trip_objects() -> None:
    from awere.schedule.state import InputItem

    item = InputItem(
        id="i",
        receiver="b",
        port="in",
        sender="a",
        emission=(0, 0),
        origin=Position(0, 0),
        stamp=0,
        effective=Position(0, 1),
        value=REF.to_json(),
        object_pointers=("",),
    )
    document = encode_input(item)
    assert document["value"] == REF.to_json()
    assert document["object_pointers"] == [""]
    assert decode_input(document) == item
    assert "object_pointers" not in encode_input(
        dataclasses.replace(item, object_pointers=())
    )


def test_a_measured_duration_subtracts_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """S4 4.8 item 2 defines d from the request written to the result received;
    the watchdog's exclusion of the framework's own latency does not apply."""
    import asyncio
    from types import SimpleNamespace
    from typing import Any

    from awere.localrun import hosts as pool_module
    from awere.protocol.framework import CallResult
    from awere.schedule.model import CallRequest

    answer = wire.MessageAdvanced(
        id=1, instance="m", re=1, body=wire.AdvancedBody(t_end=None)
    )
    result = CallResult(
        kind="advance",
        request_id=1,
        answer=answer,
        dispatch_written_ns=1_000_000_000,
        result_received_ns=1_500_000_000,
        objects_complete_ns=1_500_000_000,
        excluded_ns=200_000_000,
    )

    async def advance(_body: object) -> CallResult:
        return result

    async def watched(_host: object, _kind: str, work: Any) -> CallResult:
        return await work

    pool: Any = object.__new__(pool_module.ProcessHosts)
    pool.lock = SimpleNamespace(timebase=1000)
    pool.on_measured_write = asyncio.Event().set
    pool._watched = watched
    host: Any = SimpleNamespace(
        hooks=SimpleNamespace(role=None),
        connection=SimpleNamespace(
            advance=advance,
            round_trip_ns=40_000,
            measuring_since_ns=lambda: result.dispatch_written_ns,
            measured_elapsed_ns=lambda: 500_000_000,
        ),
    )
    request = CallRequest(
        "m", "e", 0, None, (), (), Position(0, 0), None, measured=True
    )
    monkeypatch.setattr(pool_module, "advance_body", lambda _request: None)
    answered = asyncio.run(pool.call(host, request, tag=None))
    assert host.hooks.advance_written is pool.on_measured_write
    clock = pool.measuring(host)
    assert clock.ticks_at(result.result_received_ns) == pool.elapsed(host) == 500
    assert answered.duration == 500  # 0.5 s at 1000 ticks per second, not 0.3 s
    # The connection's round-trip estimate goes with it, as metadata (S7B 7B.3).
    assert answered.round_trip == 40_000
    # Catch-up on a fresh host must never publish elapsed time for a pending retry.
    asyncio.run(pool.call(host, request, tag="caught_up"))
    assert host.hooks.advance_written is None
    assert pool.measuring(host) is pool.elapsed(host) is None
