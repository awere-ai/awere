"""The SDK's copy of the protocol code holds the negotiated minor version on both sides:
an outgoing message is validated against it, and a welcome cannot select a feature of a
later minor version (spec S5 5.5.2 and 5.6.1)."""

from __future__ import annotations

import pytest

from awere_sdk._protocol.codec import MessageCodec
from awere_sdk._protocol.errors import MessageError, ProtocolViolation
from awere_sdk._protocol.handshake import (
    Accepted,
    FrameworkProfile,
    HostProfile,
    check_welcome,
    negotiate,
)
from awere_sdk._wire import host_protocol_1 as wire

INSTANCE = "pilot"
OFFER = frozenset({"wake_on", "directed_delivery"})


def _advanced() -> wire.MessageAdvanced:
    return wire.MessageAdvanced(
        id=1,
        instance=INSTANCE,
        re=1,
        body=wire.AdvancedBody(
            t_end=1, outputs=(wire.Output(port="out", value=1, receiver="alice"),)
        ),
    )


def test_only_the_baseline_has_a_wire_schema() -> None:
    codec = MessageCodec("host")
    with pytest.raises(ValueError, match="no schema for minor version"):
        codec.negotiated(1, frozenset())


def test_a_sender_needs_the_feature_for_a_field_of_the_negotiated_minor() -> None:
    codec = MessageCodec("host")
    codec.negotiated(0, frozenset())
    with pytest.raises(MessageError) as refused:
        codec.encode(_advanced())
    assert refused.value.code == "feature_unsupported"
    codec.negotiated(0, frozenset({"directed_delivery"}))
    data = codec.encode(_advanced())
    assert b'"receiver":"alice"' in data
    receiver = MessageCodec("framework")
    receiver.negotiated(0, frozenset({"directed_delivery"}))
    assert receiver.decode(data) == _advanced()


def _profile() -> HostProfile:
    return HostProfile(
        instance=INSTANCE,
        implementation=wire.Implementation(name="test-sdk", version="0"),
        declarations=wire.Declarations(
            ports=(), deterministic=True, retry="single_step", snapshot=True
        ),
        features=OFFER,
        versions={1: (0, 1)},
    )


def test_check_welcome_refuses_a_feature_of_a_later_minor_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from awere_sdk._protocol.constants import FEATURE_MINOR

    future = "future_feature"
    monkeypatch.setitem(FEATURE_MINOR, future, 1)
    from dataclasses import replace

    profile = replace(_profile(), features=OFFER | {future})
    good = negotiate(
        profile.hello_body(),
        FrameworkProfile(expected_instance=INSTANCE, features=OFFER | {future}),
    )
    assert isinstance(good, Accepted)
    assert good.welcome.version.minor == 0
    assert good.welcome.features == OFFER
    check_welcome(good.welcome, profile)
    malformed = wire.WelcomeBody(
        features=good.welcome.features | {future},
        limits=good.welcome.limits,
        version=good.welcome.version,
    )
    with pytest.raises(ProtocolViolation, match=future) as refused:
        check_welcome(malformed, profile)
    assert refused.value.code == "welcome_invalid"


def test_sdk_answers_a_decoded_out_of_order_call_on_its_instance() -> None:
    import asyncio
    from unittest.mock import Mock

    from awere_sdk._protocol.framing import KIND_MESSAGE, encode_frame, read_frame
    from awere_sdk._protocol.host import HostConnection, HostHandler
    from awere_sdk._protocol.objects import MemoryObjectBackend

    async def run() -> None:
        incoming = asyncio.StreamReader()
        outgoing = asyncio.StreamReader()
        writer = Mock()
        writer.write.side_effect = outgoing.feed_data
        writer.transport.abort.side_effect = outgoing.feed_eof
        host = HostConnection(incoming, writer, _profile(), MemoryObjectBackend())
        host.exchange = Mock()
        call = wire.MessageAdvance(
            id=5,
            instance=INSTANCE,
            body=wire.AdvanceBody(
                execution="first", t=0, bound=wire.BoundNone(), inputs=(), timers_due=()
            ),
        )
        incoming.feed_data(encode_frame(KIND_MESSAGE, call.encode()))
        incoming.feed_eof()
        await host.serve(HostHandler())
        frame = await read_frame(outgoing, limit=1 << 20, chunks_allowed=False)
        assert frame is not None
        answer = MessageCodec("framework").decode(frame.payload)
        assert isinstance(answer, wire.MessageFailure)
        assert answer.re == 5 and answer.instance == INSTANCE
        assert answer.body.call == wire.CallReference(kind="advance", execution="first")
        assert (
            answer.body.class_ == "protocol_violation" and host.failure == answer.body
        )
        assert outgoing.at_eof()

    asyncio.run(run())
