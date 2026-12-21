"""End-to-end exchanges over a socket pair with a scripted component (S5)."""

from __future__ import annotations

import asyncio
import dataclasses
from collections.abc import Awaitable, Callable

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import FrameTooLarge
from tests.support.protocol import (
    INSTANCE,
    TEST_TIMEOUT,
    Scripted,
    advance_body,
    advanced_body,
    connect,
    host_profile,
    start,
)


def run(test: Callable[[], Awaitable[None]]) -> None:
    asyncio.run(asyncio.wait_for(test(), TEST_TIMEOUT))


def test_full_lifecycle_with_evidence_objects_and_snapshots() -> None:
    async def scenario() -> None:
        handler = Scripted()
        page = handler.backend.add(b"p" * 200_000, "application/octet-stream")

        async def advance(context, body):  # type: ignore[no-untyped-def]
            await context.evidence(
                {"step": 1, "page": dataclasses.asdict(page)},
                ["/page"],
            )
            await context.evidence({"step": 2})
            return advanced_body(
                outputs=(wire.Output(port="act", value={"move": "e4"}),),
                timers=wire.TimerChanges(set=(wire.Timer(at=9, id="t1"),)),
            )

        handler.on_advance = advance
        pair = await connect(handler)
        seen: list[tuple[int, bytes]] = []

        from awere.protocol.framework import EvidenceRecord, FrameworkHooks

        class Hooks(FrameworkHooks):
            async def evidence(self, evidence: EvidenceRecord) -> None:
                item = evidence
                backend = pair.framework_backend
                held = b""
                if item.object_pointers:
                    (pointer,) = item.object_pointers
                    assert pointer == "/page"
                    record = item.record
                    assert isinstance(record, dict)
                    held = backend.objects.get(record["page"]["digest"], b"")
                seen.append((item.sequence, held))

        pair.framework.hooks = Hooks()
        try:
            assert pair.handshake.welcome.version == wire.VersionChoice(
                major=1, minor=0
            )
            await start(pair, {"api": "sk-credential"})
            assert handler.credentials_seen == {"api": "sk-credential"}
            result = await pair.framework.advance(advance_body())
            assert isinstance(result.answer, wire.MessageAdvanced)
            assert isinstance(result.answer, wire.MessageAdvanced)
            assert result.answer.body.t_end == 5
            assert result.evidence_received == 2
            assert seen == [(1, b"p" * 200_000), (2, b"")]
            assert result.dispatch_written_ns <= result.result_received_ns
            capture = await pair.framework.capture()
            assert capture.snapshot is not None and "state" in capture.snapshot
            await pair.framework.confirm_capture(capture)
            second = await pair.framework.capture()
            assert isinstance(second.answer, wire.MessageCaptured)
            assert isinstance(
                second.answer.body.snapshot.entries["state"],
                wire.SnapshotEntryUnchanged,
            )
            assert second.snapshot == capture.snapshot
            closed = await pair.framework.close("done")
            assert isinstance(closed.answer, wire.MessageClosed)
            await pair.framework.shutdown()
            await asyncio.wait_for(pair.serving, 5)
            assert handler.calls == [
                "credentials",
                "initialize",
                "advance",
                "capture",
                "capture",
                "close:done",
            ]
            assert pair.framework.failure is None
        finally:
            await pair.stop()

    run(scenario)


def test_host_failure_is_an_answer_not_an_exception() -> None:
    async def scenario() -> None:
        handler = Scripted()

        async def advance(context, body):  # type: ignore[no-untyped-def]
            raise RuntimeError("boom sk-credential")

        handler.on_advance = advance
        pair = await connect(handler)
        try:
            await start(pair, {"api": "sk-credential"})
            result = await pair.framework.advance(advance_body())
            assert result.failed
            failure = result.failure
            assert failure is not None
            assert failure.class_ == "component_error" and failure.finder == "host"
            assert (
                "sk-credential" not in failure.message
                and "<redacted>" in failure.message
            )
            assert failure.call is not None and failure.call.execution == "e1"
            assert failure.detail is not None and "sk-credential" not in failure.detail
            again = await pair.framework.advance(
                advance_body("e2")
            )  # the host lives on
            assert again.failed
        finally:
            await pair.stop()

    run(scenario)


def test_restore_refusal_is_a_normal_answer() -> None:
    async def scenario() -> None:
        handler = Scripted()

        async def refuse(context, body):  # type: ignore[no-untyped-def]
            return "state too old"

        handler.on_restore = refuse
        pair = await connect(handler)
        try:
            await pair.framework.send_credentials({})
            body = wire.RestoreBody(
                config={},
                environment=wire.Environment(),
                snapshot=wire.Snapshot(entries={}),
                t=3,
                timebase=10**9,
            )
            result = await pair.framework.restore(body)
            assert isinstance(result.answer, wire.MessageRefused)
            assert result.answer.body.reason == "state too old"
            assert pair.framework.failure is None
        finally:
            await pair.stop()

    run(scenario)


def test_instance_is_the_one_of_the_connection() -> None:
    async def scenario() -> None:
        pair = await connect()
        try:
            assert pair.framework.instance == INSTANCE
        finally:
            await pair.stop()

    run(scenario)


def test_restore_does_not_hydrate_binary_entries_and_sets_the_baseline() -> None:
    async def scenario() -> None:
        from awere.base.protocol.objects import MemoryObjectBackend
        from awere.base.protocol.snapshot import binary_entry_id, json_entry_id

        framework_backend = MemoryObjectBackend()
        blobs = tuple(framework_backend.add(bytes([n]) * 70_000) for n in range(3))
        handler = Scripted()
        entries: dict[str, wire.SnapshotEntry] = {
            "weights": wire.SnapshotEntryBinary(object=blobs[0]),
            "extra": wire.SnapshotEntryBinary(object=blobs[1]),
            "other": wire.SnapshotEntryBinary(object=blobs[2]),
            "meta": wire.SnapshotEntryJson(value={"epoch": 4}),
        }

        async def restore(context, body):  # type: ignore[no-untyped-def]
            await context.fetch(blobs[1])  # the component asks for the object it needs
            return None

        async def capture(context):  # type: ignore[no-untyped-def]
            return dict(entries)

        handler.on_restore = restore
        handler.on_capture = capture
        pair = await connect(handler, framework_backend=framework_backend)
        try:
            await pair.framework.send_credentials({})
            result = await pair.framework.restore(
                wire.RestoreBody(
                    config={},
                    environment=wire.Environment(),
                    snapshot=wire.Snapshot(entries=entries),
                    t=7,
                    timebase=10**9,
                )
            )
            assert isinstance(result.answer, wire.MessageRestored)
            assert set(handler.backend.objects) == {blobs[1].digest}
            # The restored snapshot is the baseline: an identical capture is all `unchanged`.
            captured = await pair.framework.capture()
            assert isinstance(captured.answer, wire.MessageCaptured)
            assert all(
                isinstance(e, wire.SnapshotEntryUnchanged)
                for e in captured.answer.body.snapshot.entries.values()
            )
            unchanged = captured.answer.body.snapshot.entries["weights"]
            assert isinstance(unchanged, wire.SnapshotEntryUnchanged)
            assert unchanged.entry_id == binary_entry_id(blobs[0])
            assert captured.answer.body.snapshot.entries[
                "meta"
            ] == wire.SnapshotEntryUnchanged(entry_id=json_entry_id({"epoch": 4}))
            assert (
                captured.snapshot is not None
                and captured.snapshot["weights"] == entries["weights"]
            )
        finally:
            await pair.stop()

    run(scenario)


def test_a_baseline_does_not_change_when_the_components_data_does() -> None:
    """The capture that `captured_ok` confirms is a copy: a component that mutates a
    list it captured earlier must not see its next capture sent as `unchanged`."""
    moves = ["e2e4"]

    async def capture(context):  # type: ignore[no-untyped-def]
        return {"state": wire.SnapshotEntryJson(value={"moves": moves})}

    def entry_of(result):  # type: ignore[no-untyped-def]
        assert isinstance(result.answer, wire.MessageCaptured)
        return result.answer.body.snapshot.entries["state"]

    async def scenario() -> None:
        handler = Scripted()
        handler.on_capture = capture
        pair = await connect(handler)
        try:
            await start(pair)
            first = await pair.framework.capture()
            assert isinstance(entry_of(first), wire.SnapshotEntryJson)
            await pair.framework.confirm_capture(first)
            moves.append("e7e5")  # the component goes on, in place
            second = await pair.framework.capture()
            changed = entry_of(second)
            assert isinstance(changed, wire.SnapshotEntryJson)
            assert changed.value == {"moves": ["e2e4", "e7e5"]}
            await pair.framework.confirm_capture(second)
            third = await pair.framework.capture()
            assert isinstance(entry_of(third), wire.SnapshotEntryUnchanged)
        finally:
            await pair.stop()

    run(scenario)


def test_an_answer_too_large_for_one_frame_is_a_component_error_not_a_lost_host() -> (
    None
):
    """The host says what to do and stays usable."""

    async def scenario() -> None:
        handler = Scripted()
        calls = {"n": 0}

        async def advance(context, body):  # type: ignore[no-untyped-def]
            calls["n"] += 1
            if calls["n"] == 1:
                return advanced_body(
                    outputs=(wire.Output(port="act", value="x" * (2 << 20)),)
                )
            return advanced_body()

        handler.on_advance = advance
        pair = await connect(handler, host=host_profile(frame_limit=1 << 20))
        try:
            await start(pair)
            result = await pair.framework.advance(advance_body())
            assert result.failed and result.failure is not None
            failure = result.failure
            assert (failure.class_, failure.finder) == ("component_error", "host")
            assert "frame" in failure.message and "as objects" in failure.message
            again = await pair.framework.advance(advance_body("e2"))
            assert not again.failed
        finally:
            await pair.stop()

    run(scenario)


def test_an_evidence_record_too_large_for_one_frame_says_what_to_do() -> None:
    """The evidence error gets guidance like an output does; the
    record is not sent, the window is released and the host stays usable."""

    async def scenario() -> None:
        handler = Scripted()
        seen: list[str] = []

        async def advance(context, body):  # type: ignore[no-untyped-def]
            try:
                await context.evidence({"blob": "x" * (2 << 20)})
            except FrameTooLarge as error:
                seen.append(str(error))
            await context.evidence({"step": 1})
            return advanced_body()

        handler.on_advance = advance
        pair = await connect(handler, host=host_profile(frame_limit=1 << 20))
        try:
            await start(pair)
            result = await pair.framework.advance(advance_body())
            assert not result.failed
            assert result.evidence_received == 1
            (message,) = seen
            assert "evidence record does not fit one frame" in message
            assert "split it" in message and "as an object" in message
        finally:
            await pair.stop()

    run(scenario)


def test_a_violation_found_inside_a_call_is_one_failure_and_the_end_of_the_connection() -> (
    None
):
    """S5 5.12 rule 6: a restore that carries `unchanged` entries is a
    violation by the framework; the host reports it once and ends the connection."""

    async def scenario() -> None:
        pair = await connect()
        try:
            await pair.framework.send_credentials({})
            body = wire.RestoreBody(
                config={},
                environment=wire.Environment(),
                snapshot=wire.Snapshot(
                    entries={
                        "state": wire.SnapshotEntryUnchanged(
                            entry_id="sha256:" + "0" * 64
                        )
                    }
                ),
                t=0,
                timebase=1000,
            )
            result = await pair.framework._call("restore", body)
            assert result.failed and result.failure is not None
            assert result.failure.class_ == "protocol_violation"
            await asyncio.wait_for(pair.serving, 5)  # the host stopped serving
            assert pair.host.failure is not None
            assert pair.host.failure.class_ == "protocol_violation"
        finally:
            await pair.stop()

    run(scenario)


def test_a_refusal_reason_is_redacted() -> None:
    """A credential in `sdk.Refuse(...)` must not reach the hold record."""

    async def scenario() -> None:
        handler = Scripted()

        async def restore(context, body):  # type: ignore[no-untyped-def]
            return "cannot log in with sk-credential"

        handler.on_restore = restore
        pair = await connect(handler)
        try:
            await pair.framework.send_credentials({"api": "sk-credential"})
            result = await pair.framework.restore(
                wire.RestoreBody(
                    config={},
                    environment=wire.Environment(),
                    snapshot=wire.Snapshot(entries={}),
                    t=0,
                    timebase=1000,
                )
            )
            assert isinstance(result.answer, wire.MessageRefused)
            reason = result.answer.body.reason
            assert "sk-credential" not in reason and "<redacted>" in reason
        finally:
            await pair.stop()

    run(scenario)
