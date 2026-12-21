"""Cases in which the scripted framework breaks a rule on purpose, and the vector cases.

A host that is sent something the standard forbids must not act on it. Section 5.12
rule 6 has a host report a violation it finds with one `failure` (class
`protocol_violation`, finder `host`), then send nothing further and end the
connection and exit nonzero. The host passes with at most a valid
`failure` before, and fails when it answers as if nothing were wrong. The cases are
`must`, including the call-order cases (S5 5.16).

The vector cases take the files `spec/vectors/host-protocol-1-*.json` and send the
payloads that a host must refuse (receiver `host`, an expected `error`) to the host,
in the state in which the vector applies: before `welcome` for the pre-welcome frame
limit, after `initialize` otherwise. Before `welcome` the host must send `protocol_error`
and end the connection (nothing is negotiated, S5 5.12 item 6); after it, a `failure` may
come first.
"""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

from awere.base.canonical import canonical_bytes, parse_json_bytes
from awere.base.digest import sha256_text
from awere.base.protocol.framing import KIND_MESSAGE, encode_frame
from awere.protocol.failures import check_host_failure
from awere.protocol_conformance.cases import (
    command,
    expect_exit,
    expect_protocol_error,
    require_equal,
    whole_object_input,
)
from awere.protocol_conformance.peer import TIMING, Fail, Peer, Skip, build
from awere.protocol_conformance.runner import (
    MUST,
    Case,
    Trial,
    case,
)
from awere.protocol_conformance.session import Session

PILOT = "pilot"
"""The instance id of the vectors."""


def _frame(payload: bytes, kind: int = KIND_MESSAGE) -> bytes:
    return encode_frame(kind, payload)


async def refused(
    session: Session,
    what: str,
    *,
    call: int | None = None,
    execution: str | None = None,
) -> None:
    """One optional failure, scoped to the offending call if decoded, then EOF and exit."""
    peer = session.peer
    sent = await peer.expect_ended(what)
    for message in sent:
        body = message["body"]
        try:
            check_host_failure(build("FailureBody", body))
        except Exception as error:  # noqa: BLE001
            raise Fail(f"{what}: a failure that a host may not send: {error}") from None
        require_equal(body["class"], "protocol_violation", f"{what}: failure class")
        require_equal(message.get("re"), call, f"{what}: failure correlation")
        require_equal(
            message["instance"],
            peer.instance if call is not None else "",
            f"{what}: failure instance",
        )
        expected = None
        if call is not None:
            expected = {"kind": peer.sent_kinds[call]}
            if execution is not None:
                expected["execution"] = execution
        require_equal(body.get("call"), expected, f"{what}: failed call")
    await expect_exit(peer, what, violation=True)


# Rules broken by a framework ---------------------------------------------------------


@case("violations/id-not-increasing", "5.4")
async def repeated_message_id(trial: Trial) -> None:
    """A message whose id does not exceed the previous one is refused."""
    session = await trial.running()
    await session.peer.send("capture", identifier=session.peer.sent_ids)
    await refused(session, "a repeated message id")


@case("violations/non-canonical-bytes", "5.5.1")
async def non_canonical_bytes_are_accepted(trial: Trial) -> None:
    """Receivers do not refuse valid JSON for being non-canonical: spaces and key
    order are free."""
    session = await trial.open()
    peer = session.peer
    credentials = {
        "kind": "credentials",
        "instance": peer.instance,
        "id": peer.sent_ids + 1,
        "body": {"needs": {}},
    }
    await peer.send_raw(_frame(json.dumps(credentials, indent=2).encode()))
    peer.sent_ids += 1
    initialize = {
        "kind": "initialize",
        "instance": peer.instance,
        "id": peer.sent_ids + 1,
        "body": {
            "timebase": peer.timebase,
            "t0": 0,
            "environment": {},
            "config": None,
        },
    }
    await peer.send_raw(
        _frame(json.dumps(initialize, separators=(", ", ": ")).encode())
    )
    peer.sent_ids += 1
    peer.sent_kinds[peer.sent_ids] = "initialize"
    answer = await session.converse(peer.sent_ids)
    require_equal(answer.kind, "initialized", "answer to a non-canonical initialize")


@case("violations/receipt-for-nothing", "5.8")
async def receipt_that_names_no_evidence(trial: Trial) -> None:
    """An answer whose `re` names no outstanding request is a protocol violation."""
    session = await trial.running()
    await session.peer.send(
        "evidence_receipt", {"sequence": 1}, re=session.peer.sent_ids
    )
    await refused(session, "a receipt for no evidence")


@case("violations/captured-ok-for-nothing", "5.7.1")
async def confirmation_of_no_capture(trial: Trial) -> None:
    """`captured_ok` that names no `captured` is a protocol violation."""
    session = await trial.running()
    await session.peer.send("captured_ok", re=session.peer.sent_ids)
    await refused(session, "captured_ok for no capture")


@case("violations/unsolicited-chunk", "5.10.3")
async def chunk_that_answers_no_want(trial: Trial) -> None:
    """A chunk of an object that the host did not want is refused."""
    session = await trial.running()
    data = b"nobody asked for this"
    await session.peer.send_chunk(data, 0, sha256_text(data))
    await refused(session, "an unsolicited chunk")


@case("violations/object-with-another-digest", "5.10.1")
async def object_bytes_must_match_the_digest(trial: Trial) -> None:
    """A receiver verifies the digest of every object: bytes that do not hash to the
    digest fail the call (or end the connection); they are never used."""
    session = await trial.running()
    good = b"A" * 70_000
    reference = session.hold(good)
    peer = session.peer
    item = whole_object_input(reference)
    await session.send_advance(t=0, inputs=[item])
    want = await peer.expect("want")
    require_equal(want["body"]["digests"], [reference["digest"]], "wanted digests")
    await peer.serve_object(b"B" * 70_000, reference["digest"])
    await refused(session, "bytes with another digest")


@case("violations/objects-not-in-value", "5.7.2")
async def listed_objects_must_be_in_the_value(trial: Trial) -> None:
    """An input whose `objects` names a position that does not hold an object
    reference is refused (or fails the call); the component never sees it."""
    session = await trial.running()
    session.hold(b"listed but not placed")
    item = {
        "effective": 0,
        "sender": "other",
        "id": "i-document",
        "object_pointers": ["/image"],
        "port": "document_in",
        "stamp": 0,
        "value": {"caption": "no image here", "image": None},
    }
    await session.send_advance(t=0, inputs=[item])
    await refused(session, "objects that the value does not hold")


@case("violations/advance-before-initialize", "5.7.1")
async def advance_before_initialize(trial: Trial) -> None:
    """A call that is out of order in the lifecycle is refused."""
    session = await trial.open()
    await session.credentials()
    call = await session.send_advance(t=0, inputs=[command("emit", value=1)])
    await refused(session, "advance before initialize", call=call, execution="e1")


@case("violations/second-initialize", "5.7.1")
async def initialize_twice(trial: Trial) -> None:
    """A second `initialize` on a running instance is refused."""
    session = await trial.running()
    call = await session.peer.send(
        "initialize",
        {"config": None, "environment": {}, "t0": 0, "timebase": session.peer.timebase},
    )
    await refused(session, "a second initialize", call=call)


@case("violations/call-in-flight", "5.8")
async def two_calls_at_once(trial: Trial) -> None:
    """At most one lifecycle call per instance is in flight: a second one, sent while an
    advance waits for an evidence receipt, is refused."""
    session = await trial.running(limits={"evidence_window": 1})

    async def hold(received) -> None:  # type: ignore[no-untyped-def]
        return None

    session.on_evidence = hold
    await session.send_advance(t=0, inputs=[command("evidence", n=3)])
    first = await session.peer.receive()
    require_equal(first.kind, "evidence", "first message of the call")
    call = await session.peer.send("capture")
    await refused(session, "a second call while one is in flight", call=call)


# The vectors -------------------------------------------------------------------------


def _load(directory: Path, name: str) -> list[dict[str, Any]]:
    document = parse_json_bytes(
        (directory / f"host-protocol-1-{name}.json").read_bytes()
    )
    assert isinstance(document, dict)
    return document["cases"]  # type: ignore[return-value]


def vector_cases(directory: Path) -> list[Case]:
    """The cases that the vector files in `directory` give, for a host."""
    cases: list[Case] = []
    cases.extend(_message_cases(directory))
    cases.extend(_frame_cases(directory))
    cases.extend(_snapshot_cases(directory))
    return cases


def _make(
    name: str, spec: str, run: Callable[[Trial], Awaitable[None]], text: str
) -> Case:
    return Case(name, spec, MUST, run, text)


# Messages ----------------------------------------------------------------------------

GENERIC_CODES = {"json_invalid", "envelope_invalid", "message_kind_unknown"}
"""Errors that depend on nothing but the bytes: refused whoever receives them."""


def _message_cases(directory: Path) -> list[Case]:
    cases = []
    for item in _load(directory, "messages"):
        expected = item["expected"]
        spec = item["input"]
        if "error" not in expected:
            continue
        host_bound = spec["receiver"] == "host"
        generic = spec["receiver"] == "framework" and expected["error"] in GENERIC_CODES
        if not (host_bound or generic):
            continue
        name = f"vector/messages/{item['name']}"
        cases.append(_make(name, "5.4", _message_runner(spec), item["name"]))
    return cases


def _message_runner(spec: dict[str, Any]) -> Callable[[Trial], Awaitable[None]]:
    async def run(trial: Trial) -> None:
        session = await trial.running(instance=PILOT)
        features = set(spec.get("features", []))
        if not features <= session.features:
            raise Skip(f"the vector needs the features {sorted(features)}")
        payload = _payload(spec, session.peer.sent_ids + 1)
        await session.peer.send_raw(_frame(payload))
        await refused(session, "a message the standard forbids")

    return run


def _payload(spec: dict[str, Any], next_id: int) -> bytes:
    """The vector's bytes; a message that parses gets the next message id so that it
    fails for the reason the vector states and not for its id."""
    if "hex" in spec:
        return bytes.fromhex(spec["hex"])
    text = spec["json"]
    if spec.get("after_id"):
        return text.encode()
    try:
        value = parse_json_bytes(text.encode())
        if (
            isinstance(value, dict)
            and type(value.get("id")) is int
            and value["id"] >= 1
        ):
            value["id"] = next_id
            return canonical_bytes(value)
    except ValueError:
        pass
    return text.encode()


# Frames ------------------------------------------------------------------------------

WELCOME_FLOOR = 1 << 20


def _frame_cases(directory: Path) -> list[Case]:
    cases = []
    for item in _load(directory, "frames"):
        spec = item["input"]
        expected = item["expected"]
        if "bytes_hex" not in spec or spec["limit"] < WELCOME_FLOOR:
            continue
        waits = (
            "frames" in expected
            and not expected["frames"]
            and expected.get("buffered", 0) > 0
            and not spec.get("end_of_stream")
        )
        if "error" not in expected and not waits:
            continue
        name = f"vector/frames/{item['name']}"
        cases.append(_make(name, "5.3", _frame_runner(spec, waits), item["name"]))
    return cases


def _frame_runner(
    spec: dict[str, Any], waits: bool
) -> Callable[[Trial], Awaitable[None]]:
    async def run(trial: Trial) -> None:
        data = bytes.fromhex(spec["bytes_hex"])
        if not spec["chunks_allowed"]:
            peer = trial.adopt_peer(await Peer.start(trial.setup))
            await peer.expect("hello")
            await peer.send_raw(data)
            if spec.get("end_of_stream"):
                peer.writer.write_eof()
            if waits:
                await peer.expect_silence(TIMING.quiet + 0.4)
                if peer.process.returncode is not None:
                    raise Fail("the host exited while a frame was incomplete")
                return
            await expect_protocol_error(
                peer, "a frame the standard forbids before welcome"
            )
            return
        session = await trial.open(
            limits={"frame_limit": spec["limit"], "chunk_size": 65536}
        )
        await session.peer.send_raw(data)
        if spec.get("end_of_stream"):
            session.peer.writer.write_eof()
        if waits:
            await session.peer.expect_silence(TIMING.quiet + 0.4)
            if session.peer.process.returncode is not None:
                raise Fail("the host exited while a frame was incomplete")
            return
        await refused(session, "a frame the standard forbids")

    return run


# Snapshots ---------------------------------------------------------------------------


def _snapshot_cases(directory: Path) -> list[Case]:
    cases = []
    for item in _load(directory, "snapshots"):
        spec = item["input"]
        if (
            canonical_bytes(item["expected"]) != canonical_bytes({"error": "snapshot"})
            or "snapshot" not in spec
        ):
            continue
        name = f"vector/snapshots/{item['name']}"
        cases.append(_make(name, "5.7.4", _snapshot_runner(spec), item["name"]))
    return cases


def _snapshot_runner(spec: dict[str, Any]) -> Callable[[Trial], Awaitable[None]]:
    async def run(trial: Trial) -> None:
        session = await trial.open()
        await session.credentials()
        call = await session.peer.send(
            "restore",
            {
                "config": None,
                "environment": {},
                "snapshot": spec["snapshot"],
                "t": 0,
                "timebase": session.peer.timebase,
            },
        )
        await refused(session, "a snapshot the standard forbids", call=call)

    return run


def register_vectors(directory: Path) -> list[Case]:
    """The vector cases, or none when the directory has no vector files."""
    if not (directory / "host-protocol-1-messages.json").is_file():
        return []
    return vector_cases(directory)
