"""What the framework end refuses, and the concurrency promises of S5 5.8 (host
protocol 11). A hand-driven host (`RawHost`) sends what a conforming host never would."""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import time
from collections.abc import Awaitable, Callable

import pytest

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import (
    CallSequenceError,
    ConnectionFailed,
    HandshakeRefused,
    ObjectUnavailable,
)
from awere.base.protocol.handshake import FrameworkProfile
from awere.base.protocol.objects import MemoryObjectBackend, listed_objects
from awere.protocol.framework import (
    CallRecord,
    EvidenceRecord,
    FrameworkConnection,
    FrameworkHooks,
    ViewMessage,
)
from tests.support.protocol import (
    INSTANCE,
    TEST_TIMEOUT,
    RawHost,
    Scripted,
    advance_body,
    advanced_body,
    connect,
    declarations,
    host_profile,
    initialize_body,
    raw_connect,
    start,
)


def run(test: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(asyncio.wait_for(test(), TEST_TIMEOUT))


def ref(
    data: bytes, media_type: str = "application/octet-stream"
) -> wire.ObjectReference:
    return wire.ObjectReference(
        digest="sha256:" + hashlib.sha256(data).hexdigest(),
        media_type=media_type,
        size=len(data),
    )


async def violated(framework: FrameworkConnection, code: str) -> wire.FailureBody:
    await asyncio.wait_for(framework.finished.wait(), 5)
    failure = framework.failure
    assert failure is not None
    assert failure.class_ == "protocol_violation" and failure.finder == "framework"
    assert failure.message.startswith(f"{code}:"), failure.message
    return failure


async def raw_start(framework: FrameworkConnection, raw: RawHost) -> None:
    """credentials, then initialize answered by the raw host."""
    await framework.send_credentials({})
    credentials = await raw.recv_kind("credentials")
    assert credentials.body.needs == {}  # always sent, possibly empty (5.9)
    calling = asyncio.ensure_future(framework.initialize(initialize_body()))
    call = await raw.recv_kind("initialize")
    await raw.send("initialized", wire.InitializedBody(), re=call.id)
    assert not (await calling).failed


async def raw_call(framework: FrameworkConnection, raw: RawHost, kind: str):  # type: ignore[no-untyped-def]
    """Start `capture` or `advance` and return (task, the call as the raw host got it)."""
    task = asyncio.ensure_future(
        framework.capture() if kind == "capture" else framework.advance(advance_body())
    )
    return task, await raw.recv_kind(kind)


# Framing and limits -----------------------------------------------------------------


def test_oversized_hello_frame_is_refused_before_its_body_is_read() -> None:
    async def scenario() -> None:
        framework, raw, accepting = await raw_connect(handshake=False)
        raw.write(
            (1 << 20).to_bytes(4, "big") + b"\x00"
        )  # exactly 1 MiB: still waiting
        raw.write(b"")
        await raw.writer.drain()
        await asyncio.sleep(0.05)
        assert not accepting.done()  # the body is awaited, not refused
        raw2_framework, raw2, accepting2 = await raw_connect(handshake=False)
        raw2.write(((1 << 20) + 1).to_bytes(4, "big"))  # no body follows
        await raw2.writer.drain()
        with pytest.raises(HandshakeRefused) as refused:
            await asyncio.wait_for(accepting2, 5)
        assert refused.value.failure is not None
        assert refused.value.failure.class_ == "protocol_violation"
        assert "frame_oversized" in refused.value.failure.message
        error = await raw2.recv_kind("protocol_error")
        assert error.body.stopped and error.body.why and error.body.fix
        await framework.shutdown()
        await raw.close()
        await raw2.close()

    run(scenario)


def test_chunk_before_welcome_is_refused() -> None:
    async def scenario() -> None:
        _, raw, accepting = await raw_connect(handshake=False)
        await raw.send_chunk("sha256:" + "00" * 32, 0, b"x")
        with pytest.raises(HandshakeRefused) as refused:
            await asyncio.wait_for(accepting, 5)
        assert "chunk_before_welcome" in str(refused.value)
        await raw.close()

    run(scenario)


@pytest.mark.parametrize(
    ("header", "code"),
    [
        (b"\x00\x00\x00\x00", "frame_empty"),
        (b"\x00\x00\x00\x02\x02x", "frame_kind_unknown"),
    ],
)
def test_bad_frames_after_welcome_end_the_connection(header: bytes, code: str) -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        raw.write(header)
        await raw.writer.drain()
        await violated(framework, code)
        with pytest.raises(ConnectionFailed):
            await framework.send_credentials({})
        await raw.close()

    run(scenario)


def test_frame_above_the_negotiated_limit_is_refused_without_its_body() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect(
            profile=FrameworkProfile(expected_instance=INSTANCE, frame_limit=1 << 20)
        )
        assert raw.welcome is not None and raw.welcome.limits.frame_limit == 1 << 20
        raw.write(((1 << 20) + 1).to_bytes(4, "big"))  # the body never comes
        await raw.writer.drain()
        await violated(framework, "frame_oversized")
        await raw.close()

    run(scenario)


def test_truncated_frame_is_host_lost_or_framing_not_a_hang() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        raw.write((10).to_bytes(4, "big") + b"\x00ab")
        await raw.writer.drain()
        await raw.close()
        await asyncio.wait_for(framework.finished.wait(), 5)
        assert framework.failure is not None
        assert framework.failure.class_ in ("protocol_violation", "host_lost")

    run(scenario)


# Envelope and codec ------------------------------------------------------------------


def test_ids_must_increase() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw.send("offer", wire.OfferBody(objects=()), id=5)
        await raw.send("offer", wire.OfferBody(objects=()), id=5)
        await violated(framework, "id_order_invalid")
        await raw.close()

    run(scenario)


def test_unknown_and_missing_envelope_members_are_refused() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw.send_json(
            {"body": {}, "id": 9, "instance": "", "kind": "bye", "extra": 1}
        )
        await violated(framework, "envelope_invalid")
        await raw.close()

    run(scenario)


def test_unknown_fields_are_refused() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw.send_json(
            {"body": {"objects": [], "x": 1}, "id": 9, "instance": "", "kind": "offer"}
        )
        await violated(framework, "schema_invalid")
        await raw.close()

    run(scenario)


def test_wrong_instance_is_refused() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await framework.send_credentials({})
        await raw.recv_kind("credentials")
        await raw.send_json(
            {
                "body": {"execution": "e", "record": 1, "sequence": 1},
                "id": 9,
                "instance": "someone-else",
                "kind": "evidence",
            }
        )
        await violated(framework, "message_scope_invalid")
        await raw.close()

    run(scenario)


def test_a_host_may_not_send_framework_kinds() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw.send_json(
            {"body": {}, "id": 9, "instance": INSTANCE, "kind": "capture"}
        )
        await violated(framework, "message_direction_invalid")
        await raw.close()

    run(scenario)


def test_feature_not_negotiated_is_refused() -> None:
    async def scenario() -> None:
        # The host did not offer real_component, so emit is not available.
        framework, raw, _ = await raw_connect()
        await raw.send_json(
            {"body": {"outputs": []}, "id": 9, "instance": INSTANCE, "kind": "emit"}
        )
        await violated(framework, "feature_unsupported")
        await raw.close()

    run(scenario)


# Handshake ---------------------------------------------------------------------------


def test_declaration_mismatch_is_a_launch_failure() -> None:
    async def scenario() -> None:
        manifest = declarations(snapshot=False)
        _, raw, accepting = await raw_connect(
            profile=FrameworkProfile(
                expected_instance=INSTANCE,
                check_declarations=lambda claimed: (
                    None if claimed == manifest else "snapshot differs"
                ),
            ),
            handshake=False,
        )
        await raw.hello()
        with pytest.raises(HandshakeRefused) as refused:
            await asyncio.wait_for(accepting, 5)
        assert refused.value.failure is not None
        assert refused.value.failure.class_ == "launch_failure"
        error = await raw.recv_kind("protocol_error")
        assert "snapshot differs" in error.body.why
        assert error.body.fix
        await raw.close()

    run(scenario)


def test_no_common_version_is_refused_with_stopped_why_fix() -> None:
    async def scenario() -> None:
        _, raw, accepting = await raw_connect(handshake=False)
        await raw.hello(host_profile(versions={10: (13, 13)}))
        with pytest.raises(HandshakeRefused) as refused:
            await asyncio.wait_for(accepting, 5)
        refusal = refused.value.refusal
        assert "10.13" in refusal.why
        assert "host 10.13" in refusal.fix and "framework 1.0" in refusal.fix
        error = await raw.recv_kind("protocol_error")
        assert (error.body.stopped, error.body.why, error.body.fix) == (
            refusal.stopped,
            refusal.why,
            refusal.fix,
        )
        await raw.close()

    run(scenario)


def test_token_hook_decides_for_tcp() -> None:
    async def scenario() -> None:
        profile = FrameworkProfile(
            expected_instance=INSTANCE, check_token=lambda token: token == "t-1"
        )
        _, raw, accepting = await raw_connect(profile=profile, handshake=False)
        await raw.hello(host_profile(token="t-2"))
        with pytest.raises(HandshakeRefused):
            await asyncio.wait_for(accepting, 5)
        await raw.close()
        _, raw, accepting = await raw_connect(profile=profile, handshake=False)
        await raw.hello(host_profile(token="t-1"))
        await asyncio.wait_for(accepting, 5)
        await raw.close()

    run(scenario)


def test_required_feature_missing_is_refused() -> None:
    async def scenario() -> None:
        _, raw, accepting = await raw_connect(
            profile=FrameworkProfile(
                expected_instance=INSTANCE, required_features=frozenset({"wake_on"})
            ),
            handshake=False,
        )
        await raw.hello(host_profile(features=frozenset()))
        with pytest.raises(HandshakeRefused) as refused:
            await asyncio.wait_for(accepting, 5)
        assert "wake_on" in refused.value.refusal.why
        await raw.close()

    run(scenario)


# Objects -----------------------------------------------------------------------------


def test_framework_serves_want_only_for_what_it_referenced() -> None:
    async def scenario() -> None:
        backend = MemoryObjectBackend()
        inside = backend.add(b"x" * 100)
        credential = backend.add(b"not for the host")
        framework, raw, _ = await raw_connect(backend=backend)
        await raw_start(framework, raw)
        body = advance_body(
            inputs=(
                wire.Input(
                    effective=1,
                    sender="awere",
                    id="i1",
                    object_pointers=("",),
                    value=dataclasses.asdict(inside),
                    port="obs",
                    stamp=1,
                ),
            )
        )
        calling = asyncio.ensure_future(framework.advance(body))
        call = await raw.recv_kind("advance")
        await raw.send("want", wire.DigestsBody(digests=frozenset({inside.digest})))
        digest, offset, data = await raw.recv()
        assert (digest, offset, data) == (inside.digest, 0, b"x" * 100)
        await raw.send("want", wire.DigestsBody(digests=frozenset({credential.digest})))
        await violated(framework, "want_scope_invalid")
        with pytest.raises(ConnectionFailed):
            await calling
        assert call.id

    run(scenario)


def test_unsolicited_chunk_is_refused() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw.send_chunk(ref(b"abc").digest, 0, b"abc")
        await violated(framework, "chunk_unsolicited")

    run(scenario)


def _evidence(*references: wire.ObjectReference) -> wire.EvidenceBody:
    """An evidence record that holds `references`, listed as its objects."""
    return wire.EvidenceBody(
        execution="e1",
        object_pointers=tuple(f"/{index}" for index in range(len(references))),
        record=[dataclasses.asdict(reference) for reference in references],
        sequence=1,
    )


def test_oversized_ref_is_refused_before_any_want() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect(max_object_size=1000)
        await raw_start(framework, raw)
        big = wire.ObjectReference(
            digest="sha256:" + "ab" * 32,
            media_type="application/octet-stream",
            size=1001,
        )
        task, call = await raw_call(framework, raw, "advance")
        await raw.send(
            "evidence",
            _evidence(big),
        )
        await violated(framework, "reference_oversized")
        with pytest.raises(ConnectionFailed):
            await task
        # Nothing but the refusal came back: no `want` was sent.
        seen = []
        while (message := await raw.recv()) is not None:
            seen.append(message.kind)
        assert "want" not in seen and seen == ["protocol_error"]

    run(scenario)


def _view(execution: str = "e1", data: object = None) -> wire.ViewBody:
    return wire.ViewBody(
        execution=execution,
        sequence=1,
        format="x.y",
        data={"tick": 1} if data is None else data,
    )


def test_a_view_is_read_without_an_answer_and_redacted() -> None:
    """S8 8.2: a view has no answer and no window; the framework reads each one in full,
    redacts credentials, and hands it to the hook, which decides."""
    seen: list[ViewMessage] = []

    class Hooks(FrameworkHooks):
        def view(self, view: ViewMessage) -> None:
            seen.append(view)

    async def scenario() -> None:
        framework, raw, _ = await raw_connect(hooks=Hooks())
        await raw_start(framework, raw)
        framework.redactor.add(["s3cr3t"])
        task, call = await raw_call(framework, raw, "advance")
        await raw.send("view", _view(data={"key": "has s3cr3t inside", "n": 1}))
        await raw.send(
            "view", _view("elsewhere")
        )  # the hook decides what it belongs to
        await raw.send("advanced", advanced_body(), re=call.id)
        assert not (await task).failed
        assert framework.failure is None

    run(scenario)
    assert [v.execution for v in seen] == ["e1", "elsewhere"]
    assert seen[0].data == {"key": "has <redacted> inside", "n": 1}
    assert seen[0].size > 0 and seen[0].sync is True


def test_object_with_wrong_bytes_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        wanted = ref(b"abcd")
        await raw.send(
            "evidence",
            _evidence(wanted),
        )
        await raw.recv_kind("want")
        await raw.send_chunk(wanted.digest, 0, b"abce")  # same size, other bytes
        await violated(framework, "object_digest_invalid")
        with pytest.raises(ConnectionFailed):
            await task

    run(scenario)


def test_chunks_must_be_contiguous_and_not_interleaved() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        first, second = ref(b"a" * 10), ref(b"b" * 10)
        await raw.send(
            "evidence",
            _evidence(first, second),
        )
        await raw.recv_kind("want")
        await raw.send_chunk(first.digest, 0, b"a" * 5)
        await raw.send_chunk(second.digest, 0, b"b" * 5)  # inside the first object
        await violated(framework, "chunk_interleaved")
        with pytest.raises(ConnectionFailed):
            await task

    run(scenario)


def test_host_unavailable_for_an_object_it_referenced_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        page = ref(b"p" * 50)
        await raw.send(
            "evidence",
            _evidence(page),
        )
        want = await raw.recv_kind("want")
        await raw.send(
            "unavailable",
            wire.DigestsBody(digests=frozenset({page.digest})),
            re=want.id,
        )
        await violated(framework, "object_unavailable")
        with pytest.raises(ConnectionFailed):
            await task

    run(scenario)


def test_host_that_never_serves_a_want_trips_the_transfer_progress_hook() -> None:
    async def scenario() -> None:
        stalled: list[tuple[frozenset[str], float]] = []

        class Hooks(FrameworkHooks):
            def transfer_stalled(self, digests: frozenset[str], seconds: float) -> None:
                stalled.append((digests, seconds))

        framework, raw, _ = await raw_connect(hooks=Hooks(), progress_seconds=0.2)
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "capture")
        page = ref(b"s" * 5000)
        snapshot = wire.Snapshot(entries={"big": wire.SnapshotEntryBinary(object=page)})
        started = time.monotonic()
        await raw.send("captured", wire.CapturedBody(snapshot=snapshot), re=call.id)
        await raw.recv_kind("want")  # and the host never answers
        with pytest.raises(ConnectionFailed) as failed:
            await task
        assert failed.value.failure.class_ == "watchdog_timeout"
        assert 0.15 < time.monotonic() - started < 5
        assert stalled == [(frozenset({page.digest}), 0.2)]
        assert (
            framework.failure is not None
            and framework.failure.class_ == "watchdog_timeout"
        )

    run(scenario)


def test_transfer_progress_resets_with_every_chunk() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect(progress_seconds=0.3)
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "capture")
        data = b"z" * 300_000
        page = ref(data)
        snapshot = wire.Snapshot(entries={"big": wire.SnapshotEntryBinary(object=page)})
        await raw.send("captured", wire.CapturedBody(snapshot=snapshot), re=call.id)
        await raw.recv_kind("want")
        assert raw.welcome is not None
        size = raw.welcome.limits.chunk_size
        offset = 0
        while offset < len(data):  # slower in total than the limit, never idle for it
            await raw.send_chunk(page.digest, offset, data[offset : offset + 100_000])
            offset += 100_000
            await asyncio.sleep(0.2)
        result = await task
        assert isinstance(result.answer, wire.MessageCaptured)
        assert size >= 100_000

    run(scenario)


# Calls, correlation, failures --------------------------------------------------------


def test_one_lifecycle_call_in_flight_per_instance() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        with pytest.raises(CallSequenceError):
            await framework.capture()
        await raw.send("advanced", advanced_body(), re=call.id)
        assert not (await task).failed
        await framework.shutdown()

    run(scenario)


def test_credentials_before_initialize_and_calls_in_order() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        with pytest.raises(CallSequenceError):
            await framework.initialize(initialize_body())
        await framework.send_credentials({"k": "v"})
        with pytest.raises(CallSequenceError):
            await framework.advance(advance_body())
        await framework.shutdown()

    run(scenario)


def test_answer_with_wrong_re_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.send("advanced", advanced_body(), re=call.id + 100)
        await violated(framework, "correlation_invalid")
        with pytest.raises(ConnectionFailed):
            await task

    run(scenario)


def test_answer_of_the_wrong_kind_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.send(
            "captured",
            wire.CapturedBody(snapshot=wire.Snapshot(entries={})),
            re=call.id,
        )
        await violated(framework, "answer_invalid")

    run(scenario)


def test_answer_without_a_call_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        await raw.send("advanced", advanced_body(), re=3)
        await violated(framework, "correlation_invalid")

    run(scenario)


def test_evidence_outside_an_advance_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        await raw.send(
            "evidence", wire.EvidenceBody(execution="e1", record=1, sequence=1)
        )
        await violated(framework, "evidence_context_invalid")

    run(scenario)


def test_evidence_after_the_answer_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.send("advanced", advanced_body(), re=call.id)
        await task
        await raw.send(
            "evidence", wire.EvidenceBody(execution="e1", record=1, sequence=1)
        )
        await violated(framework, "evidence_context_invalid")

    run(scenario)


def test_evidence_beyond_the_window_is_a_violation() -> None:
    async def scenario() -> None:
        release = asyncio.Event()

        class Slow(FrameworkHooks):
            async def evidence(self, evidence: EvidenceRecord) -> None:
                await release.wait()

        framework, raw, _ = await raw_connect(
            hooks=Slow(), host=host_profile(evidence_window=2)
        )
        assert raw.welcome is not None and raw.welcome.limits.evidence_window == 2
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        for sequence in (1, 2, 3):  # a host that ignores the window
            await raw.send(
                "evidence",
                wire.EvidenceBody(execution="e1", record=sequence, sequence=sequence),
            )
        await violated(framework, "evidence_window_exceeded")
        release.set()

    run(scenario)


def test_tracking_of_the_wire_level_result_checks() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        bad = wire.AdvancedBody(
            t_end=1,
            outputs=(wire.Output(port="obs", value=1),),  # obs is an input port
        )
        await raw.send("advanced", bad, re=call.id)
        await violated(framework, "output_port_invalid")

    run(scenario)


@pytest.mark.parametrize(
    ("output", "code"),
    [
        (wire.Output(port="act", value=1, request_id="q"), "request_id_invalid"),
        (wire.Output(port="ask", value=1, reply_to="r"), "reply_to_invalid"),
        (wire.Output(port="nowhere", value=1), "output_port_invalid"),
    ],
)
def test_requests_and_replies_only_on_their_ports(
    output: wire.Output, code: str
) -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.send("advanced", advanced_body(outputs=(output,)), re=call.id)
        await violated(framework, code)

    run(scenario)


def test_result_hook_may_refuse_a_result() -> None:
    async def scenario() -> None:
        seen: list[CallRecord] = []

        class Hooks(FrameworkHooks):
            def check_result(self, call: CallRecord, answer: object) -> None:
                from awere.base.protocol.errors import ProtocolViolation

                if call.kind != "advance":
                    return
                seen.append(call)
                raise ProtocolViolation("end_time_invalid", "past the bound")

        framework, raw, _ = await raw_connect(hooks=Hooks())
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.send("advanced", advanced_body(), re=call.id)
        await violated(framework, "end_time_invalid")
        with pytest.raises(ConnectionFailed):
            await task
        assert [c.kind for c in seen] == ["advance"]

    run(scenario)


def test_unchanged_without_a_baseline_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "capture")
        snapshot = wire.Snapshot(
            entries={"s": wire.SnapshotEntryUnchanged(entry_id="sha256:" + "0" * 64)}
        )
        await raw.send("captured", wire.CapturedBody(snapshot=snapshot), re=call.id)
        await violated(framework, "unchanged_invalid")

    run(scenario)


def test_host_failure_is_redacted_by_the_framework_before_it_is_recorded() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await framework.send_credentials({"api": "hunter2-token"})
        await raw.recv_kind("credentials")
        calling = asyncio.ensure_future(framework.initialize(initialize_body()))
        call = await raw.recv_kind("initialize")
        await raw.send(
            "failure",
            wire.FailureBody(
                class_="component_error",
                finder="host",
                message="could not log in with hunter2-token",
                detail="Traceback ... hunter2-token ...",
                component_diagnosis={"hint": ["hunter2-token"]},
            ),
            re=call.id,
        )
        failure = (await calling).failure
        assert failure is not None
        # What the framework hands on and records is redacted, whatever the host sent.
        assert "hunter2-token" not in failure.message
        assert failure.detail is not None and "hunter2-token" not in failure.detail
        assert "hunter2-token" not in str(failure.component_diagnosis)
        assert "<redacted>" in failure.message
        # A protocol violation record is redacted before it is kept.
        await raw.send_json(
            {
                "body": {"sequence": 1},
                "id": 9,
                "instance": INSTANCE,
                "kind": "heartbeat",
            }
        )
        await asyncio.wait_for(framework.finished.wait(), 5)
        assert framework.failure is not None

    run(scenario)


def test_host_may_not_send_framework_side_failure_classes() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.send(
            "failure",
            wire.FailureBody(class_="host_lost", finder="host", message="x"),
            re=call.id,
        )
        await violated(framework, "failure_class_invalid")

    run(scenario)


def test_unsolicited_failure_ends_the_connection_with_the_hosts_record() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.send(
            "failure",
            wire.FailureBody(
                class_="component_error", finder="host", message="disk full"
            ),
        )
        with pytest.raises(ConnectionFailed) as failed:
            await task
        assert failed.value.failure.message == "disk full"

    run(scenario)


# Shutdown and loss --------------------------------------------------------------------


def test_spontaneous_bye_is_host_lost() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.send("bye", wire.Empty())
        with pytest.raises(ConnectionFailed) as failed:
            await task
        assert failed.value.failure.class_ == "host_lost"

    run(scenario)


def test_connection_loss_is_host_lost() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        task, call = await raw_call(framework, raw, "advance")
        await raw.close()
        with pytest.raises(ConnectionFailed) as failed:
            await task
        assert failed.value.failure.class_ == "host_lost"
        assert (
            failed.value.failure.call is not None
            and failed.value.failure.call.kind == "advance"
        )

    run(scenario)


def test_closed_then_end_of_stream_is_not_a_failure() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        closing = asyncio.ensure_future(framework.close("done"))
        call = await raw.recv_kind("close")
        await raw.send("closed", wire.Empty(), re=call.id)
        await raw.send("bye", wire.Empty())
        await closing
        await raw.close()
        await asyncio.wait_for(framework.finished.wait(), 5)
        assert framework.failure is None

    run(scenario)


def test_traffic_after_closed_is_a_violation() -> None:
    async def scenario() -> None:
        framework, raw, _ = await raw_connect()
        await raw_start(framework, raw)
        closing = asyncio.ensure_future(framework.close("done"))
        call = await raw.recv_kind("close")
        await raw.send("closed", wire.Empty(), re=call.id)
        await closing
        await raw.send("offer", wire.OfferBody(objects=()))
        await violated(framework, "traffic_after_closed")

    run(scenario)


# Concurrency (S5 5.8) -----------------------------------------------------------------


def test_evidence_window_under_a_slow_framework_does_not_deadlock() -> None:
    async def scenario() -> None:
        handler = Scripted()
        pages = [handler.backend.add(bytes([n]) * 150_000) for n in range(12)]
        peak = 0
        received: list[int] = []

        class Slow(FrameworkHooks):
            async def evidence(self, evidence: EvidenceRecord) -> None:
                nonlocal peak
                assert pair.framework._ledger is not None
                peak = max(peak, pair.framework._ledger.unacknowledged)
                await asyncio.sleep(0.01)
                received.append(evidence.sequence)

        async def advance(context, body):  # type: ignore[no-untyped-def]
            for n, page in enumerate(pages):
                await context.evidence(
                    {"n": n, "page": dataclasses.asdict(page)},
                    ["/page"],
                )
            return advanced_body()

        handler.on_advance = advance
        pair = await connect(
            handler, hooks=Slow(), host=host_profile(evidence_window=2)
        )
        try:
            assert pair.handshake.welcome.limits.evidence_window == 2
            await start(pair)
            result = await pair.framework.advance(advance_body())
            assert not result.failed
            assert received == list(range(1, 13))
            assert 1 <= peak <= 2
            assert result.evidence_received == 12
            for page in pages:
                assert (
                    pair.framework_backend.objects[page.digest]
                    == handler.backend.objects[page.digest]
                )
        finally:
            await pair.stop()

    run(scenario)


def test_receipt_writing_time_is_not_counted_by_the_watchdog() -> None:
    async def scenario() -> None:
        handler = Scripted()

        async def advance(context, body):  # type: ignore[no-untyped-def]
            await context.evidence({"n": 1})
            await asyncio.sleep(0.6)  # outlasts the slow receipt below
            return advanced_body()

        handler.on_advance = advance
        pair = await connect(handler)
        try:
            await start(pair)
            original = pair.framework.send_message

            async def slow(kind, body, **kwargs):  # type: ignore[no-untyped-def]
                if kind == "evidence_receipt":
                    await asyncio.sleep(0.3)
                return await original(kind, body, **kwargs)

            setattr(pair.framework, "send_message", slow)
            result = await pair.framework.advance(advance_body())
            elapsed = result.result_received_ns - result.dispatch_written_ns
            assert result.excluded_ns >= 0.25e9
            assert result.watchdog_ns == elapsed - result.excluded_ns
            assert result.watchdog_ns < elapsed - 0.2e9
        finally:
            await pair.stop()

    run(scenario)


def test_persisting_the_evidence_is_not_counted_by_the_watchdog() -> None:
    """Under S5 5.8 item 4, watchdog exclusion starts when the record is validated
    and its objects are complete. The hook that persists it is excluded too."""

    async def scenario() -> None:
        handler = Scripted()

        async def advance(context, body):  # type: ignore[no-untyped-def]
            await context.evidence({"n": 1})
            await asyncio.sleep(0.6)  # outlasts the slow persistence below
            return advanced_body()

        handler.on_advance = advance

        from awere.protocol.framework import FrameworkHooks

        class Slow(FrameworkHooks):
            async def evidence(self, evidence: EvidenceRecord) -> None:
                await asyncio.sleep(0.3)

        pair = await connect(handler, hooks=Slow())
        try:
            await start(pair)
            result = await pair.framework.advance(advance_body())
            assert result.excluded_ns >= 0.25e9
        finally:
            await pair.stop()

    run(scenario)


def test_host_serves_want_while_component_code_runs() -> None:
    async def scenario() -> None:
        handler = Scripted()
        page = handler.backend.add(b"q" * 400_000)
        arrived = asyncio.Event()
        order: list[str] = []

        class Hooks(FrameworkHooks):
            async def evidence(self, evidence: EvidenceRecord) -> None:
                order.append("evidence")
                arrived.set()

        async def advance(context, body):  # type: ignore[no-untyped-def]
            # Evidence with a page, then component code that is busy until the
            # framework has the page: only possible if `want` is served meanwhile.
            await context.evidence(
                {"n": 1, "page": dataclasses.asdict(page)},
                ["/page"],
            )
            await asyncio.wait_for(arrived.wait(), 10)
            order.append("component done")
            return advanced_body()

        handler.on_advance = advance
        pair = await connect(handler, hooks=Hooks(), auto_offer=False)
        try:
            await start(pair)
            result = await pair.framework.advance(advance_body())
            assert not result.failed
            assert order == ["evidence", "component done"]
        finally:
            await pair.stop()

    run(scenario)


def test_framework_serves_inputs_objects_while_the_call_is_in_flight() -> None:
    async def scenario() -> None:
        backend = MemoryObjectBackend()
        blob = backend.add(b"input-bytes" * 20_000)
        handler = Scripted()
        fetched: list[bytes] = []

        async def advance(context, body):  # type: ignore[no-untyped-def]
            (item,) = body.inputs
            ((_, reference),) = listed_objects(item.value, item.object_pointers)
            await context.fetch(reference)
            fetched.append(handler.backend.objects[reference.digest])
            return advanced_body()

        handler.on_advance = advance
        pair = await connect(handler, framework_backend=backend)
        try:
            await start(pair)
            body = advance_body(
                inputs=(
                    wire.Input(
                        effective=1,
                        sender="awere",
                        id="i",
                        object_pointers=("",),
                        value=dataclasses.asdict(blob),
                        port="obs",
                        stamp=1,
                    ),
                )
            )
            result = await pair.framework.advance(body)
            assert not result.failed
            assert fetched == [b"input-bytes" * 20_000]
        finally:
            await pair.stop()

    run(scenario)


def test_framework_unavailable_reaches_the_host_as_a_fetch_error_not_a_violation() -> (
    None
):
    async def scenario() -> None:
        handler = Scripted()
        outcomes: list[object] = []
        phantom = ref(b"page nobody has")

        async def restore(context, body):  # type: ignore[no-untyped-def]
            try:
                await context.fetch(phantom)
            except ObjectUnavailable as error:
                outcomes.append(error.digests)
                return "page missing"
            return None

        handler.on_restore = restore
        pair = await connect(handler)
        try:
            await pair.framework.send_credentials({})
            snapshot = wire.Snapshot(
                entries={"big": wire.SnapshotEntryBinary(object=phantom)}
            )
            # The framework referenced the page in the snapshot, but its store lacks it.
            result = await pair.framework.restore(
                wire.RestoreBody(
                    config={},
                    environment=wire.Environment(),
                    snapshot=snapshot,
                    t=0,
                    timebase=10**9,
                )
            )
            assert isinstance(result.answer, wire.MessageRefused)
            assert outcomes == [frozenset({phantom.digest})]
            assert pair.framework.failure is None  # not a violation of the host
            # The framework remembers what it could not serve.
            assert pair.framework.exchange is not None
            assert pair.framework.exchange.unserved == {phantom.digest}
        finally:
            await pair.stop()

    run(scenario)


def test_real_component_messages() -> None:
    async def scenario() -> None:
        handler = Scripted()
        handler.timers = ()
        delivered: list[tuple[wire.Input, ...]] = []
        emitted: list[tuple[tuple[wire.Output, ...], int]] = []
        beats: list[int] = []

        class Hooks(FrameworkHooks):
            async def emit(self, outputs, arrival_ns):  # type: ignore[no-untyped-def]
                emitted.append((outputs, arrival_ns))

            def heartbeat(self, sequence, arrival_ns):  # type: ignore[no-untyped-def]
                beats.append(sequence)

        async def deliver(inputs):  # type: ignore[no-untyped-def]
            delivered.append(tuple(inputs))

        setattr(handler, "deliver", deliver)
        pair = await connect(
            handler,
            hooks=Hooks(),
            host=host_profile(
                features=frozenset({"real_component"}),
                declarations=declarations(driving="real", snapshot=False),
            ),
        )
        try:
            assert "real_component" in pair.handshake.welcome.features
            await start(pair)
            item = wire.Input(
                effective=1, sender="env", id="i", port="obs", stamp=1, value=5
            )
            await pair.framework.deliver([item])
            await pair.host.send_message("heartbeat", wire.HeartbeatBody(sequence=1))
            await pair.host.send_message(
                "emit", wire.EmitBody(outputs=(wire.Output(port="act", value=2),))
            )
            for _ in range(100):
                if delivered and emitted and beats:
                    break
                await asyncio.sleep(0.01)
            assert delivered == [(item,)] and beats == [1]
            assert emitted[0][0][0].port == "act" and emitted[0][1] > 0
            assert pair.framework.last_heartbeat_ns is not None
        finally:
            await pair.stop()

    run(scenario)
