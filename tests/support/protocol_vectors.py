"""Reference runners for ``spec/vectors/host-protocol-1*.json``.

Each ``run_*`` function takes the ``input`` of a case and returns the value that the
case's ``expected`` states, so a vector file is reproduced by comparing the two. The
runners drive the production modules directly (no sockets).
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, cast

from awere.base.canonical import JsonValue
from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.codec import MessageCodec
from awere.base.protocol.errors import ProtocolViolation
from awere.base.protocol.framing import FrameParser, encode_frame
from awere.base.protocol.handshake import Accepted, FrameworkProfile, negotiate
from awere.base.protocol.objects import (
    MemoryObjectBackend,
    ObjectExchange,
    check_port_value,
)
from awere.base.protocol.snapshot import Baseline, check_snapshot, entry_id
from awere.base.schema import Generated, schema_from_value, validate
from awere.protocol.evidence import EvidenceLedger
from awere.protocol.failures import check_host_failure

Value = dict[str, Any]


def _json_value(binding_type: str, instance: Generated) -> Value:
    """The wire value of a generated instance, defaults applied."""
    value = wire.BINDING.to_value(instance)
    result = validate(wire.BINDING.schema, value, binding_type)
    assert isinstance(result, dict)
    return result


# Frames ---------------------------------------------------------------------------


def run_frames(spec: Value) -> Value:
    """Parse a byte stream (``bytes_hex``) or encode a frame (``encode``)."""
    if "encode" in spec:
        encoded = spec["encode"]
        assert isinstance(encoded, dict)
        frame = encode_frame(
            int(encoded["kind"]), bytes.fromhex(str(encoded["payload_hex"]))
        )
        return {"bytes_hex": frame.hex()}
    parser = FrameParser(
        limit=int(spec["limit"]),
        chunks_allowed=bool(spec["chunks_allowed"]),
    )
    try:
        frames = parser.feed(bytes.fromhex(str(spec["bytes_hex"])))
        if spec.get("end_of_stream"):
            parser.finish()
    except ProtocolViolation as violation:
        return {"error": violation.code}
    return {
        "frames": [
            {"kind": frame.kind, "payload_hex": frame.payload.hex()} for frame in frames
        ],
        "buffered": parser.buffered,
    }


# Messages -------------------------------------------------------------------------


def run_message(spec: Value) -> Value:
    """Decode and check one message frame payload as a receiver."""
    codec = MessageCodec(str(spec["receiver"]))
    if spec.get("minor") is not None or spec.get("features"):
        codec.negotiated(
            int(spec.get("minor") or 0),
            frozenset(spec.get("features", [])),
        )
    codec.seen(int(spec.get("after_id", 0)))
    payload = (
        bytes.fromhex(str(spec["hex"])) if "hex" in spec else str(spec["json"]).encode()
    )
    try:
        return {"ok": codec.decode_value(payload)}
    except ProtocolViolation as violation:
        return {"error": violation.code}


# Port values ----------------------------------------------------------------------


def run_value(spec: Value) -> Value:
    """Check an output against its port's schema, as the framework does (5.14)."""
    schema = schema_from_value(spec["schema"])
    output = wire.BINDING.from_value("Output", spec["output"])
    assert isinstance(output, wire.Output)
    try:
        root = spec.get("root")
        check_port_value(schema, str(root) if root else None, output)
    except ProtocolViolation as violation:
        return {"error": violation.code}
    return {"ok": True}


# Handshake ------------------------------------------------------------------------


def run_handshake(spec: Value) -> Value:
    profile_spec = spec["profile"]
    assert isinstance(profile_spec, dict)
    manifest = profile_spec.get("manifest_declarations")
    expected_token = profile_spec.get("token")
    profile = FrameworkProfile(
        expected_instance=str(profile_spec["instance"]),
        versions={
            int(major): (int(span[0]), int(span[1]))
            for major, span in profile_spec["versions"].items()
        },
        features=frozenset(profile_spec["features"]),
        required_features=frozenset(profile_spec.get("required_features", [])),
        frame_limit=int(profile_spec["frame_limit"]),
        chunk_size=int(profile_spec["chunk_size"]),
        evidence_window=int(profile_spec["evidence_window"]),
        max_digests=int(profile_spec["max_digests"]),
        max_requests=int(profile_spec["max_requests"]),
        max_timers=int(profile_spec["max_timers"]),
        heartbeat=(
            wire.Heartbeat(**profile_spec["heartbeat"])
            if "heartbeat" in profile_spec
            else None
        ),
        staging=profile_spec.get("staging"),
        check_token=(lambda token: token == expected_token) if expected_token else None,
        check_declarations=(
            (
                lambda hello: (
                    None if _declarations_value(hello) == manifest else "differs"
                )
            )
            if manifest is not None
            else None
        ),
    )
    hello = wire.BINDING.from_value("HelloBody", spec["hello"])
    assert isinstance(hello, wire.HelloBody)
    outcome = negotiate(hello, profile)
    if isinstance(outcome, Accepted):
        return {"welcome": _json_value("WelcomeBody", outcome.welcome)}
    result: Value = {"refused": outcome.code}
    failure = outcome.failure
    if failure is not None:
        result["failure_class"] = failure.class_
    return result


def _declarations_value(declarations: wire.Declarations) -> Value:
    return _json_value("Declarations", declarations)


# Objects --------------------------------------------------------------------------


@dataclass
class _RecordingLink:
    sent: list[str] = field(default_factory=list)
    next_id: int = 100

    async def send_body(
        self,
        kind: str,
        body: object,
        *,
        re: int | None = None,
        assigned: Callable[[int], None] | None = None,
    ) -> int:
        self.next_id += 1
        if assigned is not None:
            assigned(self.next_id)
        if isinstance(body, wire.DigestsBody):
            text = f"{kind}[{','.join(sorted(d[7:15] for d in body.digests))}]"
        elif isinstance(body, wire.OfferBody):
            text = f"{kind}[{','.join(d.digest[7:15] for d in body.objects)}]"
        else:
            text = kind
        self.sent.append(text + (f" re={re}" if re is not None else ""))
        return self.next_id

    async def send_chunk(self, digest: str, offset: int, data: bytes) -> None:
        self.sent.append(f"chunk[{digest[7:15]}@{offset}+{len(data)}]")


def run_objects(spec: Value) -> Value:
    """Drive one `ObjectExchange` through events; report what it sent, held, refused."""
    return asyncio.run(_run_objects(spec))


async def _run_objects(spec: Value) -> Value:
    link = _RecordingLink()
    backend = MemoryObjectBackend()
    for item in spec.get("holds", []):
        backend.add(bytes.fromhex(item["data_hex"]))
    errors: list[BaseException] = []
    exchange = ObjectExchange(
        backend=backend,
        link=link,
        chunk_size=int(spec["chunk_size"]),
        max_digests=int(spec["max_digests"]),
        max_object_size=int(spec["max_object_size"]),
        progress_seconds=3600.0,
        want_outside_scope_is_violation=spec["role"] == "framework",
        unavailable_is_violation=spec["role"] == "framework",
        on_stalled=lambda digests, seconds: None,
        on_error=errors.append,
    )
    for item in spec.get("referenced", []):
        exchange.reference([_reference(item)])
    results: list[Value] = []
    futures: dict[str, asyncio.Future[None]] = {}
    for event in spec["events"]:
        before = len(link.sent)
        outcome: Value = {}
        try:
            match event["kind"]:
                case "need":
                    refs = [_reference(r) for r in event["refs"]]
                    exchange.note_peer_references(refs)
                    await exchange._plan(refs, answering=None)
                    futures.update({d: i.future for d, i in exchange._incoming.items()})
                case "offer":
                    await exchange.on_offer(
                        event["id"], tuple(_reference(r) for r in event["objects"])
                    )
                case "want":
                    await exchange.on_want(
                        event["id"], event.get("re"), frozenset(event["digests"])
                    )
                case "chunk":
                    exchange.on_chunk(
                        bytes.fromhex(event["digest"][7:])
                        + int(event["offset"]).to_bytes(8, "big")
                        + bytes.fromhex(event["data_hex"])
                    )
                case "chunk_raw":
                    exchange.on_chunk(bytes.fromhex(event["payload_hex"]))
                case "unavailable":
                    exchange.on_unavailable(event["re"], frozenset(event["digests"]))
                case "offer_out":
                    await exchange.offer([_reference(r) for r in event["objects"]])
                case _:
                    raise AssertionError(event)
        except ProtocolViolation as violation:
            outcome["error"] = violation.code
        await _settle(exchange)
        for error in errors:
            if isinstance(error, ProtocolViolation):
                outcome.setdefault("error", error.code)
        outcome["sent"] = link.sent[before:]
        outcome["held"] = sorted(d[7:15] for d in exchange.local)
        failed = sorted(
            d[7:15]
            for d, future in futures.items()
            if future.done() and future.exception() is not None
        )
        if failed:
            outcome["failed"] = failed
        results.append(outcome)
        if "error" in outcome:
            break
    return {"events": results}


async def _settle(exchange: ObjectExchange) -> None:
    """Let the exchange's background work (serving, commits) finish."""
    for _ in range(200):
        await asyncio.sleep(0.002)
        busy = exchange._server is not None or any(
            i.done for i in exchange._incoming.values()
        )
        if not busy:
            break


def _reference(item: object) -> wire.ObjectReference:
    assert isinstance(item, dict)
    return wire.ObjectReference(
        digest=item["digest"],
        media_type=item.get("media_type", "application/octet-stream"),
        size=item["size"],
    )


# Evidence -------------------------------------------------------------------------


def run_evidence(spec: Value) -> Value:
    ledger = EvidenceLedger(int(spec["window"]))
    results: list[Value] = []
    for event in spec["events"]:
        try:
            if event[0] == "evidence":
                ledger.receive(event[1], event[2])
            else:
                ledger.acknowledge()
            results.append({"unacknowledged": ledger.unacknowledged})
        except ProtocolViolation as violation:
            results.append({"error": violation.code})
    return {"events": results}


# Snapshots ------------------------------------------------------------------------


def _entry(value: object) -> wire.SnapshotEntry:
    return cast(
        wire.SnapshotEntry,
        wire.BINDING.from_value("SnapshotEntry", cast(JsonValue, value)),
    )


def run_snapshot(spec: Value) -> Value:
    """Entry ids, bounds and `unchanged` resolution against a baseline."""
    if "entry" in spec:
        return {"entry_id": entry_id(_entry(spec["entry"]))}
    baseline = Baseline()
    held = spec.get("baseline", {})
    baseline.adopt({k: _entry(v) for k, v in held.items()})
    snapshot = wire.BINDING.from_value("Snapshot", spec["snapshot"])
    assert isinstance(snapshot, wire.Snapshot)
    try:
        check_snapshot(
            snapshot, allow_unchanged=bool(spec.get("allow_unchanged", True))
        )
        resolved = baseline.resolve(snapshot)
    except ProtocolViolation as violation:
        return {"error": violation.code}
    return {"entry_ids": {k: entry_id(v) for k, v in resolved.items()}}


# Failures -------------------------------------------------------------------------


def run_failure(spec: Value) -> Value:
    """Decode a `failure` from a host and check that a host may send it."""
    receiver = MessageCodec("framework")
    receiver.negotiated(0, frozenset())
    payload = json.dumps(spec["message"]).encode()
    try:
        value = receiver.decode_value(payload)
        body = wire.BINDING.build("FailureBody", value["body"])
        assert isinstance(body, wire.FailureBody)
        check_host_failure(body)
    except ProtocolViolation as violation:
        return {"error": violation.code}
    return {"ok": value}
