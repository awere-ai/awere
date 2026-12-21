"""Nonconforming host transcripts that must fail even without a live socket."""

import asyncio
import runpy
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from awere.component_conformance.signature import (
    changed_upstream,
    empty_signature,
    first_difference,
)
from awere.protocol_conformance.cases import require_equal
from awere.protocol_conformance.peer import EOF, Fail, Peer, Received
from awere.protocol_conformance.violations import initialize_twice, repeated_message_id


@pytest.mark.parametrize("value", [True, 1.0])
def test_probe_cannot_change_json_types(value: object) -> None:
    with pytest.raises(Fail, match="outputs"):
        require_equal([{"x": value}], [{"x": 1}], "outputs")


def test_component_changing_json_types_is_the_source_of_divergence() -> None:
    def trajectory(value: object) -> dict:
        return {**empty_signature(), "outputs": [{"sender": "bad", "value": [value]}]}

    left, right = trajectory(1), trajectory(True)
    difference = first_difference(left, right)
    assert difference and difference[:2] == ("outputs", "bad")
    assert changed_upstream(
        ("drops", "sink", {"id": "delivery"}, None),
        {"delivery": left["outputs"][0]},
        {"delivery": right["outputs"][0]},
    )


@pytest.mark.parametrize(
    "fault",
    [
        "exit_zero",
        "hang",
        "twice",
        "class",
        "finder",
        "wrong_call",
        "unsolicited",
        "extra",
    ],
)
def test_host_violation_transcript_is_refused(fault: str) -> None:
    peer = Mock(spec=Peer)
    peer.instance = "probe"
    peer.timebase = 1
    peer.sent_ids = 3
    peer.send = AsyncMock(return_value=4)
    peer.sent_kinds = {4: "initialize"}
    peer.exit_status = AsyncMock(
        return_value={"exit_zero": 0, "hang": None}.get(fault, 1)
    )
    message: dict[str, Any] = {
        "instance": "",
        "body": {"class": "protocol_violation", "finder": "host", "message": "invalid"},
    }
    if fault == "class":
        message["body"]["class"] = "component_error"
    if fault == "finder":
        message["body"]["finder"] = "framework"
    if fault == "wrong_call":
        message.update(instance="probe", re=2)
        message["body"] = {**message["body"], "call": {"kind": "initialize"}}
    failure = Received("failure", message)
    frames = [failure, EOF]
    if fault == "twice":
        frames.insert(0, failure)
    elif fault == "extra":
        frames.insert(0, Received("offer", {}))
    elif fault in ("hang", "exit_zero"):
        frames = [EOF]
    peer.receive = AsyncMock(side_effect=frames)
    peer.expect_ended = Peer.expect_ended.__get__(peer)
    peer._next_or_fail = Peer._next_or_fail.__get__(peer)
    trial = Mock(running=AsyncMock(return_value=Mock(peer=peer)))
    case = (
        initialize_twice
        if fault in ("wrong_call", "unsolicited")
        else repeated_message_id
    )

    async def run() -> None:
        await case(trial)

    with pytest.raises(Fail):
        asyncio.run(run())


def test_bound_invariance_rejects_a_component_returning_a_boolean() -> None:
    from awere.component_conformance.checks import _Suite
    from awere.component_conformance.report import FAIL, ComponentReport

    def trajectory(value: object) -> dict:
        return {
            **empty_signature(),
            "outputs": [{"sender": "bad", "value": {"x": value}, "deliveries": []}],
        }

    suite = Mock(spec=_Suite)
    suite.report = ComponentReport(("bad",))
    suite.settings = Mock(subjects=("bad",))
    suite.policy = Mock(instances={"bad": Mock(deterministic=True)})
    other = Mock()
    other.trajectory.to_json.return_value = trajectory(True)
    suite.report_variant.return_value = other
    _Suite.invariance(
        suite, "bound_invariance", "smallest-bounds", trajectory(1), other
    )
    assert suite.report.status("bound_invariance", "bad") == FAIL


@pytest.mark.parametrize("fault", ["silent", "exit_zero", "hang", "empty_fix", "twice"])
def test_invalid_welcome_requires_one_protocol_error(
    monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    from awere.protocol_conformance.cases import (
        host_refuses_a_version_it_does_not_speak,
    )

    peer = Mock(spec=Peer)
    peer.expect = AsyncMock(return_value={"id": 1})
    peer.exit_status = AsyncMock(
        return_value={"exit_zero": 0, "hang": None}.get(fault, 1)
    )
    body = {
        "stopped": "welcome",
        "why": "version",
        "fix": "" if fault == "empty_fix" else "use 1",
    }
    report = Received("protocol_error", {"body": body})
    count = {"silent": 0, "twice": 2}.get(fault, 1)
    peer.receive = AsyncMock(side_effect=[report] * count + [EOF])
    peer.expect_ended = Peer.expect_ended.__get__(peer)
    peer._next_or_fail = Peer._next_or_fail.__get__(peer)
    monkeypatch.setattr(Peer, "start", AsyncMock(return_value=peer))

    async def run() -> None:
        await host_refuses_a_version_it_does_not_speak(Mock())

    with pytest.raises(Fail):
        asyncio.run(run())


EXAMPLE_HOST = (
    Path(__file__).resolve().parents[2] / "examples/own_host/probe/bundle/bin/host"
)


@pytest.mark.parametrize("kind", ["advance", "capture", "receipt", "chunk", "restore"])
def test_example_host_failure_names_only_the_offending_call(kind: str) -> None:
    import json

    own = runpy.run_path(str(EXAMPLE_HOST))

    async def transcript() -> dict:
        writer = Mock(drain=AsyncMock())
        host = own["Host"](
            None, writer, {"instance": "probe", "timebase": 1, "frame_limit": 65536}
        )
        host.state = "credentials"
        if kind in ("receipt", "chunk", "capture"):
            host.state = "running"
            host.call = ("advance", 7, "pending")
        with pytest.raises(own["Violation"]) as violation:
            if kind == "chunk":
                host.on_chunk(bytes(40) + b"x")
            elif kind == "receipt":
                host.handle(
                    {
                        "id": 8,
                        "kind": "evidence_receipt",
                        "re": 5,
                        "body": {"sequence": 1},
                    },
                    b"",
                )
            elif kind == "restore":
                host.call = ("restore", 8, None)
                host.component.call = AsyncMock(
                    side_effect=own["Violation"]("snapshot_invalid", "bad restore")
                )
                await host.run_call("restore", 8, {}, None)
            else:
                host.handle(
                    {
                        "id": 8,
                        "kind": kind,
                        "body": {"execution": "e8"} if kind == "advance" else {},
                    },
                    b"",
                )
        await own["report"](host, violation.value)
        writer.write.assert_called_once()
        data = writer.write.call_args.args[0]
        assert int.from_bytes(data[:4], "big") == len(data) - 4 and data[4] == 0
        return json.loads(data[5:])

    answer = asyncio.run(transcript())
    assert answer["kind"] == "failure"
    assert answer["body"]["class"] == "protocol_violation"
    if kind in ("receipt", "chunk"):
        assert (
            answer["instance"] == ""
            and "re" not in answer
            and "call" not in answer["body"]
        )
    else:
        assert answer["instance"] == "probe" and answer["re"] == 8
        assert answer["body"]["call"] == (
            {"kind": "advance", "execution": "e8"}
            if kind == "advance"
            else {"kind": kind}
        )


def test_example_host_stops_the_reader_before_reporting_a_fatal_violation() -> None:
    own = runpy.run_path(str(EXAMPLE_HOST))
    run = own["run"]
    writer = Mock(drain=AsyncMock())
    reader_stopped = []

    async def handshake(host):
        host.state = "running"

    async def serve(host):
        host.fatal.set_exception(own["Violation"]("bad_offer", "unexpected offer"))
        try:
            await asyncio.Future()
        finally:
            reader_stopped.append(True)

    own["Host"].handshake = handshake
    own["Host"].serve = serve
    run.__globals__["connect"] = Mock()
    streams = SimpleNamespace(**vars(asyncio))
    streams.open_connection = AsyncMock(return_value=(None, writer))
    run.__globals__["asyncio"] = streams

    async def check() -> None:
        status = await run(
            {"instance": "probe", "timebase": 1, "frame_limit": 65536, "connection": {}}
        )
        assert status == 1
        assert reader_stopped
        writer.write.assert_called_once()

    asyncio.run(check())
