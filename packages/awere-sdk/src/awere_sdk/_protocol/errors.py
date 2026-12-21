"""Errors of the host protocol endpoints.

`ProtocolViolation` is a breach by the peer (5.14): the framework records it as a
`protocol_violation` failure and never commits the result. The `code` is a stable
word that the vectors compare. Refusals are the shared `awere_sdk._refusal.Refusal` (stopped/why/fix, code and class).
"""

from __future__ import annotations

from awere_sdk._refusal import Refusal
from awere_sdk._wire import host_protocol_1 as wire


class ProtocolError(Exception):
    """Base class of every error that this package raises on purpose."""


class ProtocolViolation(ProtocolError):
    """The peer broke a rule of S5; `code` names the rule."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


class FramingError(ProtocolViolation):
    """A frame breaks 5.3 (codes: frame_empty, frame_oversized, frame_kind_unknown,
    chunk_before_welcome, frame_truncated)."""


class MessageError(ProtocolViolation):
    """A message breaks 5.4, 5.5 or the `object_pointers` rule of 5.7.2 (codes:
    json_invalid, envelope_invalid, schema_invalid, object_pointers_invalid,
    message_kind_unknown, id_order_invalid, message_direction_invalid,
    message_scope_invalid, correlation_invalid, feature_unsupported)."""


class ProtocolRefused(ProtocolError):
    """The peer refused the connection with a `protocol_error` (5.12 item 5)."""

    def __init__(self, refusal: Refusal) -> None:
        super().__init__(f"{refusal.stopped}: {refusal.why} ({refusal.fix})")
        self.refusal = refusal


class ConnectionLost(ProtocolError):
    """The connection ended without a graceful close (`host_lost`, 5.12)."""


class ObjectUnavailable(ProtocolError):
    """The peer answered a `want` with `unavailable` (5.10.2 item 5)."""

    def __init__(self, digests: frozenset[str]) -> None:
        super().__init__(f"objects unavailable: {', '.join(sorted(digests))}")
        self.digests = digests


class TransferStalled(ProtocolError):
    """An object transfer made no progress within its limit (5.10.2 item 6)."""

    def __init__(self, digests: frozenset[str], seconds: float) -> None:
        super().__init__(
            f"no progress for {seconds:g} s on {', '.join(sorted(digests))}"
        )
        self.digests = digests
        self.seconds = seconds


class ComponentFailure(Exception):
    """A failure that a component reports with its own `code` and `diagnosis`
    (S2 2.12, S5 5.12); the host answers the call with a `component_error` carrying
    them. The Python SDK's `sdk.Fail` is one."""

    def __init__(
        self, message: str, code: str | None = None, diagnosis: object = None
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.diagnosis = diagnosis


class CallSequenceError(ProtocolError):
    """The local program misused the API: a call while another is in flight, or a
    call out of the order of S2 2.4. Not a peer fault."""


class FrameTooLarge(ProtocolError):
    """The local program tried to send a frame above the limit in force."""


class ConnectionFailed(ProtocolError):
    """The connection is over because of the recorded failure (5.12).

    `failure` is the record that the framework writes: `protocol_violation` for a
    breach by the host, `host_lost` for a lost connection or a spontaneous `bye`,
    `watchdog_timeout` for a stalled transfer, `component_error` for a failure that
    the host reported unsolicited.
    """

    def __init__(self, failure: wire.FailureBody) -> None:
        super().__init__(f"{failure.class_}: {failure.message}")
        self.failure = failure


class HandshakeRefused(ProtocolRefused):
    """The framework refused a hello. `failure` is the record that goes with it, for
    example the `launch_failure` of a declaration mismatch (5.6 item 3)."""

    def __init__(
        self, refusal: Refusal, failure: wire.FailureBody | None = None
    ) -> None:
        super().__init__(refusal)
        self.failure = failure


class HostSaid(ProtocolError):
    """The host ended the exchange itself: an unsolicited failure, a refusal, or a
    `bye` that follows no `closed`. `failure` is the record that the framework keeps."""

    def __init__(self, failure: wire.FailureBody) -> None:
        super().__init__(failure.message)
        self.failure = failure
