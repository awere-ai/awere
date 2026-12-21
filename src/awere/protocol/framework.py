"""The framework end of a host connection (spec S5; roles in 5.1).

`FrameworkConnection` serves one host over a connected socket. After `accept()` the
scheduler drives it: `send_credentials`, then `initialize` or `restore`, then
`advance` and `capture`, then `close`. Each call method returns a `CallResult` with
the answer and the timestamps that the watchdog needs (5.8 item 4), or raises
`ConnectionFailed` with the failure record when the connection fails meanwhile.

The caller supplies `FrameworkHooks` for result checks, evidence, views and
connection events.
"""

from __future__ import annotations

import asyncio
import time
import traceback
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import cast

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.codec import Message, MessageCodec
from awere.base.protocol.connection import Endpoint, message_class
from awere.base.protocol.constants import (
    CALL_KINDS,
    DEFAULT_TRANSFER_PROGRESS_SECONDS,
    FEATURE_REAL_COMPONENT,
    MAX_OBJECT_BYTES,
)
from awere.base.protocol.errors import (
    CallSequenceError,
    ConnectionFailed,
    ConnectionLost,
    HandshakeRefused,
    HostSaid,
    MessageError,
    ProtocolViolation,
    TransferStalled,
)
from awere.base.protocol.framing import (
    KIND_CHUNK,
    KIND_MESSAGE,
    encode_frame,
    read_frame,
)
from awere.base.protocol.handshake import Accepted, FrameworkProfile, negotiate
from awere.base.protocol.objects import (
    ObjectBackend,
    ObjectExchange,
    collect_references,
)
from awere.base.protocol.redaction import Redactor
from awere.base.protocol.snapshot import Baseline, Entries, check_snapshot, references
from awere.base.refusal import Refusal, RefusalClass
from awere.protocol.evidence import EvidenceLedger
from awere.protocol.failures import check_host_failure


@dataclass(frozen=True)
class Handshake:
    hello: wire.HelloBody
    welcome: wire.WelcomeBody


@dataclass(frozen=True)
class CallRecord:
    """A call as dispatched: what the S4 checks compare an answer with."""

    kind: str
    request_id: int
    body: object
    """The typed body that was sent (for `advance`, an `AdvanceBody`)."""
    dispatch_written_ns: int


@dataclass(frozen=True)
class EvidenceRecord:
    """An evidence message whose objects are complete (5.7.3)."""

    execution: str
    sequence: int
    record: object
    object_pointers: tuple[str, ...]
    """The pointers of the objects inside `record` (5.7.2)."""
    received_ns: int


@dataclass(frozen=True)
class ViewMessage:
    """A `view` message (5.7.3): one view of the execution in flight, credentials
    redacted, read in full."""

    execution: str
    sequence: int
    format: str
    sync: bool
    data: object
    size: int
    """The bytes of the message's frame."""


@dataclass(frozen=True)
class CallResult:
    """The answer to a call and its timing (5.8 item 4, S4 4.15)."""

    kind: str
    request_id: int
    answer: Message
    dispatch_written_ns: int
    """Monotonic time at which the last byte of the request was written."""
    result_received_ns: int
    """Monotonic time at which the last byte of the answer frame was read."""
    objects_complete_ns: int
    """When every object that the answer references was held (not before the above)."""
    excluded_ns: int
    """Framework-internal latency inside the call: from "evidence validated and
    objects complete" to "receipt written". Host transfer time is not here."""
    evidence_received: int = 0
    """Evidence messages received during the call, for marking a failed execution."""
    snapshot: Entries | None = None
    """For `captured`: the entries with `unchanged` resolved against the baseline."""

    @property
    def watchdog_ns(self) -> int:
        """The time the watchdog counts: dispatch to result, without `excluded_ns`."""
        return self.result_received_ns - self.dispatch_written_ns - self.excluded_ns

    @property
    def failed(self) -> bool:
        return isinstance(self.answer, wire.MessageFailure)

    @property
    def failure(self) -> wire.FailureBody | None:
        """The host's failure record (credentials redacted) when the call failed."""
        if isinstance(self.answer, wire.MessageFailure):
            return self.answer.body
        return None


class FrameworkHooks:
    """Callbacks for one framework-side host connection."""

    advance_written: Callable[[], None] | None = None
    """Notify the scheduler once elapsed time is observable for this advance."""

    def check_result(self, call: CallRecord, answer: Message) -> None:
        """S4 4.5.5 and the port checks that need schemas (5.14). Raise
        `ProtocolViolation` for a result that must not be committed."""

    async def evidence(self, evidence: EvidenceRecord) -> None:
        """Validate and store an evidence record whose objects are complete. The
        receipt is sent after this returns."""

    def transfer_stalled(self, digests: frozenset[str], seconds: float) -> None:
        """An object transfer made no progress within the lock's limit: the
        connection fails with a `watchdog_timeout` after this returns."""

    def view(self, view: ViewMessage) -> None:
        """A view of the execution in flight (S8). It has no answer and the reading
        never waits: keep it or drop it."""

    async def emit(self, outputs: tuple[wire.Output, ...], arrival_ns: int) -> None:
        """Outputs of a real component, stamped by the caller with the arrival time."""

    def heartbeat(self, sequence: int, arrival_ns: int) -> None:
        """A heartbeat of a real component."""


@dataclass
class _InFlight:
    kind: str
    body: object
    request_id: int = 0
    dispatch_written_ns: int = 0
    sent: asyncio.Event = field(default_factory=asyncio.Event)
    answered: bool = False
    received_ns: int | None = None
    future: asyncio.Future[CallResult] = field(
        default_factory=lambda: asyncio.get_running_loop().create_future()
    )
    evidence_received: int = 0

    @property
    def execution(self) -> str | None:
        return getattr(self.body, "execution", None)


class FrameworkConnection(Endpoint):
    """One host, one instance, one connection."""

    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        profile: FrameworkProfile,
        backend: ObjectBackend,
        *,
        hooks: FrameworkHooks | None = None,
        redactor: Redactor | None = None,
        progress_seconds: float | None = DEFAULT_TRANSFER_PROGRESS_SECONDS,
        max_object_size: int = MAX_OBJECT_BYTES,
        codec: MessageCodec | None = None,
    ) -> None:
        super().__init__(
            "framework", reader, writer, codec or MessageCodec("framework")
        )
        self.profile = profile
        self.backend = backend
        self.hooks = hooks or FrameworkHooks()
        self.redactor = redactor or Redactor()
        self.progress_seconds = progress_seconds
        self.max_object_size = max_object_size
        self.handshake: Handshake | None = None
        self.baseline = Baseline()
        self.last_heartbeat_ns: int | None = None
        """Arrival time of the newest heartbeat (for the liveness watchdog, 5.11)."""
        self._inflight: dict[str, _InFlight] = {}
        self._state = "new"  # new, welcomed, credentials, running, closing
        self._closed_seen = False
        self._ledger: EvidenceLedger | None = None
        self._evidence_pending = 0
        self._evidence_idle = asyncio.Event()
        self._evidence_idle.set()
        self._receipts: list[list[int | None]] = []
        self.round_trip_ns: int | None = None
        """The connection's round-trip estimate (S7B 7B.3, `round_trip`): the shortest time
        from a request fully written to its answer fully received, over every call
        of the connection so far. An upper bound on transport latency, recorded as
        metadata of measured calls; nothing is subtracted from d."""
        self._respond_lock = asyncio.Lock()
        self._ordered_lock = asyncio.Lock()
        self._heartbeat_seq = 0
        self._pending_capture: tuple[int, Entries] | None = None
        self._frame_size = 0

    # Handshake ---------------------------------------------------------------------

    async def accept(self) -> Handshake:
        """Read the hello, negotiate, and answer with `welcome`; start reading.

        Raises `HandshakeRefused` after sending `protocol_error` and closing.
        """
        try:
            frame = await read_frame(
                self.reader, limit=self.frame_limit, chunks_allowed=False
            )
            if frame is None:
                raise ConnectionLost("the host closed the connection before hello")
            if frame.kind != KIND_MESSAGE:
                raise MessageError(
                    "message_direction_invalid", "the first frame must be a message"
                )
            message = self.codec.decode(frame.payload)
            if not isinstance(message, wire.MessageHello):
                raise MessageError(
                    "message_direction_invalid", "the first message must be hello"
                )
        except ProtocolViolation as violation:
            raise await self._refuse(
                Refusal(
                    violation.code,
                    "the first message of the connection",
                    f"{violation.code}: {violation.message}",
                    "send hello as the first message, as S5 5.6 describes",
                    RefusalClass.VALIDITY,
                ),
                wire.FailureBody(
                    class_="protocol_violation",
                    finder="framework",
                    message=f"{violation.code}: {violation.message}",
                ),
                re=None,
            ) from None
        except (ConnectionLost, ConnectionError) as error:
            failure = wire.FailureBody(
                class_="host_lost", finder="framework", message=str(error)
            )
            self.failure = failure
            await self._release(error)
            raise ConnectionFailed(failure) from None
        hello = message.body
        outcome = negotiate(hello, self.profile)
        if not isinstance(outcome, Accepted):
            raise await self._refuse(outcome.refusal, outcome.failure, re=message.id)
        welcome = outcome.welcome
        self.instance = hello.instance
        await self.send_message("welcome", welcome, re=message.id, instance="")
        self.codec.negotiated(welcome.version.minor, welcome.features)
        self.frame_limit = welcome.limits.frame_limit
        self.welcomed = True
        self._state = "welcomed"
        self.exchange = ObjectExchange(
            backend=self.backend,
            link=self,
            chunk_size=welcome.limits.chunk_size,
            max_digests=welcome.limits.max_digests,
            max_object_size=self.max_object_size,
            progress_seconds=self.progress_seconds,
            want_outside_scope_is_violation=True,
            unavailable_is_violation=True,
            on_stalled=self._transfer_stalled,
            on_error=self._exchange_error,
        )
        self.handshake = Handshake(hello, welcome)
        self._ledger = EvidenceLedger(welcome.limits.evidence_window)
        self.reader_task = asyncio.get_running_loop().create_task(self._read_loop())
        return self.handshake

    async def _refuse(
        self, refusal: Refusal, failure: wire.FailureBody | None, *, re: int | None
    ) -> HandshakeRefused:
        body = wire.ProtocolErrorBody(
            fix=refusal.fix, stopped=refusal.stopped, why=refusal.why
        )
        self._write_nowait("protocol_error", self.redactor.refusal(body), re=re)
        self.failure = failure
        await self._release(None, graceful=False)
        return HandshakeRefused(refusal, failure)

    def _write_nowait(self, kind: str, body: object, *, re: int | None = None) -> None:
        """Best effort, for the last message before closing: it neither waits for
        the write lock nor for the peer to read (a stuck peer must not hold us)."""
        try:
            message = message_class(kind)(
                id=self.codec.next_id(), instance="", re=re, body=body
            )
            frame = encode_frame(
                KIND_MESSAGE, self.codec.encode(message), limit=self.frame_limit
            )
            self.writer.write(frame)
        except Exception:  # noqa: BLE001 - the connection is being abandoned
            pass

    # Reading -----------------------------------------------------------------------

    async def _read_loop(self) -> None:
        assert self.exchange is not None
        try:
            while True:
                frame = await read_frame(
                    self.reader, limit=self.frame_limit, chunks_allowed=True
                )
                if frame is None:
                    await self.on_connection_lost(None)
                    return
                if frame.kind == KIND_CHUNK:
                    self._guard_open()
                    self.exchange.on_chunk(frame.payload)
                else:
                    self._frame_size = len(frame.payload)
                    self._handle(self.codec.decode(frame.payload), frame.received_ns)
        except HostSaid as said:
            await self._fail(said.failure, tell=None)
        except ProtocolViolation as violation:
            await self.on_violation(violation)
        except (ConnectionError, OSError) as error:
            await self.on_connection_lost(error)
        except asyncio.CancelledError:
            raise
        except BaseException as error:  # noqa: BLE001
            await self.on_internal_error(error)

    def _guard_open(self) -> None:
        if self._closed_seen:
            raise ProtocolViolation("traffic_after_closed", "traffic after closed")

    def _handle(self, message: Message, received_ns: int) -> None:
        """Check one decoded message and start the work it needs. Never waits."""
        if self._closed_seen and not isinstance(message, wire.MessageBye):
            raise ProtocolViolation(
                "traffic_after_closed", f"{message.kind} after closed"
            )
        info = self.codec.info(message.kind)
        assert info is not None and self.exchange is not None
        if info.scope == "instance" or (
            info.scope == "either" and message.re is not None
        ):
            if message.instance != self.instance:
                raise ProtocolViolation(
                    "message_scope_invalid",
                    f"{message.kind} names instance {message.instance!r}, not {self.instance!r}",
                )
        exchange = self.exchange
        match message:
            case wire.MessageWant():
                self.spawn(
                    self._under(
                        self._respond_lock,
                        lambda: exchange.on_want(
                            message.id, message.re, message.body.digests
                        ),
                    )
                )
            case wire.MessageOffer():
                self.spawn(
                    self._under(
                        self._respond_lock,
                        lambda: exchange.on_offer(message.id, message.body.objects),
                    )
                )
            case wire.MessageUnavailable():
                assert message.re is not None
                exchange.on_unavailable(message.re, message.body.digests)
            case wire.MessageEvidence():
                self._on_evidence(message, received_ns)
            case wire.MessageHeartbeat():
                if message.body.sequence <= self._heartbeat_seq:
                    raise ProtocolViolation(
                        "heartbeat_sequence_invalid", "sequence does not increase"
                    )
                self._heartbeat_seq = message.body.sequence
                self.last_heartbeat_ns = received_ns
                self.hooks.heartbeat(message.body.sequence, received_ns)
            case wire.MessageEmit():
                self._on_emit(message, received_ns)
            case wire.MessageView():
                self._on_view(message)
            case wire.MessageBye():
                if not self._closed_seen:
                    raise HostSaid(
                        wire.FailureBody(
                            call=self._call_reference(),
                            class_="host_lost",
                            finder="framework",
                            message="the host said bye without closing",
                        )
                    )
            case wire.MessageProtocolError():
                body = message.body
                raise HostSaid(
                    wire.FailureBody(
                        class_="protocol_violation",
                        finder="host",
                        message=f"the host refused the connection: {body.stopped}: "
                        f"{body.why} ({body.fix})",
                    )
                )
            case wire.MessageFailure() if message.re is None:
                self._on_unsolicited_failure(message)
            case _:
                self._on_answer(message, received_ns)

    # Answers -----------------------------------------------------------------------

    def _on_answer(self, message: Message, received_ns: int) -> None:
        inflight = self._inflight.get(message.instance)
        info = self.codec.info(message.kind)
        assert info is not None
        if inflight is None or inflight.answered or message.re != inflight.request_id:
            raise ProtocolViolation(
                "correlation_invalid",
                f"{message.kind} answers {message.re}, which names no outstanding request",
            )
        if inflight.kind not in info.answers:
            raise ProtocolViolation(
                "answer_invalid", f"{message.kind} does not answer {inflight.kind}"
            )
        inflight.answered = True
        inflight.received_ns = received_ns
        if isinstance(message, wire.MessageClosed):
            self._closed_seen = True
        self.spawn(self._complete(inflight, message, received_ns))

    def _check_answer(self, inflight: _InFlight, message: Message) -> Entries | None:
        """Wire-level checks of an answer (5.14). Returns resolved snapshot entries."""
        assert self.handshake is not None
        limits = self.handshake.welcome.limits
        declarations = self.handshake.hello.declarations
        match message:
            case wire.MessageInitialized(body=body):
                _check_timers(body.timers, limits.max_timers)
                if declarations.driving == "real" and body.timers:
                    raise ProtocolViolation(
                        "timers_invalid", "a real component returns no timers (5.11)"
                    )
            case wire.MessageAdvanced(body=body):
                _check_advanced(body, declarations, limits)
            case wire.MessageCaptured(body=body):
                check_snapshot(body.snapshot, allow_unchanged=True)
                return self.baseline.resolve(body.snapshot)
            case wire.MessageFailure(body=body):
                check_host_failure(body)
        return None

    async def _complete(
        self, inflight: _InFlight, message: Message, received_ns: int
    ) -> None:
        assert self.exchange is not None
        await inflight.sent.wait()
        written = inflight.dispatch_written_ns
        record = CallRecord(inflight.kind, inflight.request_id, inflight.body, written)
        try:
            snapshot = self._check_answer(inflight, message)
            self.hooks.check_result(record, message)
            wanted = self.exchange.note_peer_references(
                collect_references(message.body)
            )
            excluded = self._excluded(written, received_ns)
            await self.exchange.ensure(wanted)
            complete_ns = max(time.monotonic_ns(), received_ns)
            await self._evidence_idle.wait()
        except ProtocolViolation as violation:
            await self.on_violation(violation)
            return
        except (ConnectionFailed, TransferStalled):
            return
        if isinstance(message, wire.MessageFailure):
            # Diagnostics are redacted again before the framework records them.
            message = replace(message, body=self.redactor.failure(message.body))
        if isinstance(message, wire.MessageCaptured):
            assert snapshot is not None
            self._pending_capture = (message.id, snapshot)
        if isinstance(message, wire.MessageRestored) and isinstance(
            inflight.body, wire.RestoreBody
        ):
            self.baseline.adopt(dict(inflight.body.snapshot.entries))
        self._inflight.pop(message.instance, None)
        elapsed = received_ns - written
        if self.round_trip_ns is None or elapsed < self.round_trip_ns:
            self.round_trip_ns = max(elapsed, 0)
        if not inflight.future.done():
            inflight.future.set_result(
                CallResult(
                    kind=inflight.kind,
                    request_id=inflight.request_id,
                    answer=message,
                    dispatch_written_ns=written,
                    result_received_ns=received_ns,
                    objects_complete_ns=complete_ns,
                    excluded_ns=excluded,
                    evidence_received=inflight.evidence_received,
                    snapshot=snapshot,
                )
            )

    def measuring_since_ns(self) -> int | None:
        """The write instant of an advance whose measured time is still growing."""
        flight = self._inflight.get(self.instance)
        if (
            flight is None
            or flight.kind != "advance"
            or not flight.sent.is_set()
            or flight.received_ns is not None
        ):
            return None
        return flight.dispatch_written_ns

    def measured_elapsed_ns(self, now_ns: int | None = None) -> int | None:
        """Raw advance time in flight for S4 4.6.2, stopped at answer arrival.

        Like measured duration, this includes receipt latency. No progress is
        published until the request has been fully written.
        """
        inflight = self._inflight.get(self.instance)
        if inflight is None or inflight.kind != "advance" or not inflight.sent.is_set():
            return None
        end = inflight.received_ns
        if end is None:
            end = time.monotonic_ns() if now_ns is None else now_ns
        return max(0, end - inflight.dispatch_written_ns)

    def call_elapsed_ns(self, now_ns: int | None = None) -> int | None:
        """The time the watchdog has counted for the call in flight (S4 4.15).

        From the moment the request was fully written to now, or to the moment
        its answer was fully read, without the framework's own receipt latency
        (5.8 item 4). None while no call has been written.
        """
        inflight = self._inflight.get(self.instance)
        if inflight is None or not inflight.sent.is_set():
            return None
        written = inflight.dispatch_written_ns
        end = inflight.received_ns
        if end is None:
            end = time.monotonic_ns() if now_ns is None else now_ns
        return max(0, end - written - self._excluded(written, end))

    def _excluded(self, written: int, received: int) -> int:
        total = 0
        for start, end in self._receipts:
            assert start is not None
            low, high = (
                max(start, written),
                min(end if end is not None else received, received),
            )
            total += max(0, high - low)
        return total

    def _on_unsolicited_failure(self, message: Message) -> None:
        assert isinstance(message, wire.MessageFailure)
        check_host_failure(message.body)
        raise HostSaid(message.body)

    # Evidence ----------------------------------------------------------------------

    def _on_evidence(self, message: Message, received_ns: int) -> None:
        assert (
            isinstance(message, wire.MessageEvidence)
            and self.handshake
            and self.exchange
        )
        body = message.body
        inflight = self._inflight.get(message.instance)
        if (
            inflight is None
            or inflight.kind != "advance"
            or inflight.answered
            or inflight.execution != body.execution
        ):
            raise ProtocolViolation(
                "evidence_context_invalid",
                "evidence is only valid while an advance of its execution is in flight",
            )
        assert self._ledger is not None
        self._ledger.receive(body.execution, body.sequence)
        wanted = self.exchange.note_peer_references(collect_references(body))
        self._evidence_pending += 1
        self._evidence_idle.clear()
        inflight.evidence_received += 1
        self.spawn(
            self._under(
                self._ordered_lock,
                lambda: self._evidence(message, wanted, received_ns),
            )
        )

    async def _evidence(
        self,
        message: wire.MessageEvidence,
        wanted: list[wire.ObjectReference],
        received_ns: int,
    ) -> None:
        assert self.exchange is not None
        body = message.body
        try:
            await self.exchange.ensure(wanted)
            # The framework-internal latency starts when the record is validated and
            # its objects are complete: persisting it (the hook) is part of it.
            started: list[int | None] = [time.monotonic_ns(), None]
            self._receipts.append(started)
            try:
                await self.hooks.evidence(
                    EvidenceRecord(
                        body.execution,
                        body.sequence,
                        body.record,
                        body.object_pointers,
                        received_ns,
                    )
                )
                # The window opens before the receipt is written: the host cannot
                # have read the receipt yet, so this count never runs ahead of its
                # view.
                assert self._ledger is not None
                self._ledger.acknowledge()
                await self.send_message(
                    "evidence_receipt",
                    wire.ReceiptBody(sequence=body.sequence),
                    re=message.id,
                )
            finally:
                started[1] = time.monotonic_ns()
        finally:
            self._evidence_pending -= 1
            if self._evidence_pending == 0:
                self._evidence_idle.set()

    # Views -------------------------------------------------------------------------

    def _on_view(self, message: Message) -> None:
        """Read one view (5.7.3), in every setting: redact credentials and hand it to
        the hook. Nothing here depends on the context: a view that belongs to no
        execution that commits is discarded by the store, so a host cannot make the
        framework wait, fail or hold more than the byte budget."""
        assert isinstance(message, wire.MessageView)
        body = message.body
        data = self.redactor.value(body.data) if self.redactor else body.data
        self.hooks.view(
            ViewMessage(
                body.execution,
                body.sequence,
                body.format,
                body.sync,
                data,
                self._frame_size,
            )
        )

    # Real components ---------------------------------------------------------------

    def _on_emit(self, message: Message, received_ns: int) -> None:
        assert (
            isinstance(message, wire.MessageEmit) and self.handshake and self.exchange
        )
        declarations = self.handshake.hello.declarations
        _check_outputs(
            message.body.outputs, declarations, self.handshake.welcome.limits
        )
        wanted = self.exchange.note_peer_references(
            collect_references(message.body.outputs)
        )
        outputs = message.body.outputs

        async def run() -> None:
            assert self.exchange is not None
            await self.exchange.ensure(wanted)
            await self.hooks.emit(outputs, received_ns)

        self.spawn(self._under(self._ordered_lock, run))

    async def deliver(self, inputs: Sequence[wire.Input]) -> None:
        """Deliver inputs to a real component at their arrival (5.11)."""
        self._require_feature(FEATURE_REAL_COMPONENT)
        assert self.exchange is not None
        self.exchange.reference(collect_references(inputs))
        await self.send_message("deliver", wire.DeliverBody(inputs=tuple(inputs)))

    # Calls -------------------------------------------------------------------------

    def _require_feature(self, feature: str) -> None:
        if feature not in self.codec.features:
            raise CallSequenceError(f"feature {feature!r} was not negotiated")

    def _require_usable(self) -> None:
        if self.failure is not None:
            raise ConnectionFailed(self.failure)
        if self._state == "new":
            raise CallSequenceError("accept() has not completed")

    async def send_credentials(self, needs: Mapping[str, str]) -> None:
        """Always sent after `welcome` and before the first call, possibly empty
        (5.9). The values join the redactor."""
        self._require_usable()
        if self._state != "welcomed":
            raise CallSequenceError("credentials are sent once, right after welcome")
        self.redactor.add(needs.values())
        await self.send_message("credentials", wire.CredentialsBody(needs=dict(needs)))
        self._state = "credentials"

    async def initialize(self, body: wire.InitializeBody) -> CallResult:
        self._require_start("initialize")
        return await self._call("initialize", body)

    async def restore(self, body: wire.RestoreBody) -> CallResult:
        self._require_start("restore")
        check_snapshot(body.snapshot, allow_unchanged=False)
        assert self.exchange is not None
        self.exchange.reference(references(body.snapshot))
        return await self._call("restore", body)

    async def advance(self, body: wire.AdvanceBody) -> CallResult:
        self._require_running("advance")
        assert self.exchange is not None
        self.exchange.reference(collect_references(body.inputs))
        return await self._call("advance", body)

    async def capture(self) -> CallResult:
        self._require_running("capture")
        return await self._call("capture", wire.Empty())

    async def close(self, reason: str) -> CallResult:
        """Ask the host to close; returns at `closed`. The host then exits, and
        `finished` is set when the socket ends (a stuck host is the launcher's)."""
        self._require_usable()
        if self._state in ("new", "closing"):
            raise CallSequenceError("close is only valid once, after welcome")
        self._state = "closing"
        return await self._call("close", wire.CloseBody(reason=reason))

    async def confirm_capture(self, result: CallResult) -> None:
        """Send `captured_ok`: the snapshot is validated and its objects are
        complete. It becomes the host's baseline (5.7.1, 5.7.4)."""
        self._require_usable()
        pending = self._pending_capture
        if pending is None or pending[0] != result.answer.id:
            raise CallSequenceError("not the newest captured result")
        self._pending_capture = None
        self.baseline.adopt(pending[1])
        await self.send_message("captured_ok", wire.Empty(), re=result.answer.id)

    def _require_start(self, kind: str) -> None:
        self._require_usable()
        if self._state != "credentials":
            raise CallSequenceError(
                f"{kind} follows credentials, once"
                if self._state != "welcomed"
                else "send credentials first"
            )

    def _require_running(self, kind: str) -> None:
        self._require_usable()
        if self._state != "running":
            raise CallSequenceError(f"{kind} needs a completed initialize or restore")

    async def _call(self, kind: str, body: object) -> CallResult:
        assert kind in CALL_KINDS
        self._require_usable()
        if self._inflight.get(self.instance) is not None:
            raise CallSequenceError(
                "at most one lifecycle call may be in flight per instance (5.8)"
            )
        inflight = _InFlight(kind, body)
        self._inflight[self.instance] = inflight
        # Receipts that ended before this call cannot overlap it (one call at a
        # time, 5.8 item 1): forget them, so the list does not grow with the run.
        self._receipts = [r for r in self._receipts if r[1] is None]
        if self._ledger is not None:
            self._ledger.forget()

        def assigned(identifier: int) -> None:
            inflight.request_id = identifier

        try:
            _, written = await self.send_message(kind, body, assigned=assigned)
        except BaseException:
            self._inflight.pop(self.instance, None)
            raise
        inflight.dispatch_written_ns = written
        inflight.sent.set()
        if kind == "advance" and self.hooks.advance_written is not None:
            self.hooks.advance_written()
        result = await inflight.future
        if kind in ("initialize", "restore") and not result.failed:
            if isinstance(
                result.answer, (wire.MessageInitialized, wire.MessageRestored)
            ):
                self._state = "running"
        return result

    # Failure and end ---------------------------------------------------------------

    def _call_reference(self) -> wire.CallReference | None:
        inflight = self._inflight.get(self.instance)
        if inflight is None:
            return None
        return wire.CallReference(
            execution=inflight.execution, kind=cast(wire.CallKind, inflight.kind)
        )

    async def on_violation(self, violation: ProtocolViolation) -> None:
        text = f"{violation.code}: {violation.message}"
        await self._fail(
            wire.FailureBody(
                call=self._call_reference(),
                class_="protocol_violation",
                finder="framework",
                message=text,
            ),
            tell=Refusal(
                violation.code,
                "the connection",
                text,
                "send only what S5 allows; this attempt is not retried",
                RefusalClass.VALIDITY,
            ),
        )

    async def on_connection_lost(self, error: BaseException | None) -> None:
        if self._closed_seen:
            await self._release(None)
            return
        await self._fail(
            wire.FailureBody(
                call=self._call_reference(),
                class_="host_lost",
                finder="framework",
                message="the connection ended without a close"
                + (f" ({error})" if error else ""),
            ),
            tell=None,
        )

    async def on_internal_error(self, error: BaseException) -> None:
        detail = "".join(traceback.format_exception(error))
        await self._fail(
            wire.FailureBody(
                class_="host_lost",
                finder="framework",
                message=f"internal error in the framework end: {error}",
                detail=detail,
            ),
            tell=None,
        )

    async def abort(self, failure: wire.FailureBody) -> None:
        """End the connection with a failure that the caller found, for example the
        watchdog's `watchdog_timeout`."""
        await self._fail(failure, tell=None)

    async def _handle_error(self, error: BaseException) -> None:
        if self.failure is not None and isinstance(
            error, (ConnectionFailed, TransferStalled)
        ):
            return
        await super()._handle_error(error)

    async def _transfer_stalled(self, digests: frozenset[str], seconds: float) -> None:
        self.hooks.transfer_stalled(digests, seconds)
        await self._fail(
            wire.FailureBody(
                call=self._call_reference(),
                class_="watchdog_timeout",
                finder="framework",
                message=f"an object transfer made no progress for {seconds:g} s "
                f"({len(digests)} object(s), first {sorted(digests)[0]})",
            ),
            tell=None,
        )

    def _exchange_error(self, error: BaseException) -> None:
        asyncio.get_running_loop().create_task(self._handle_error(error))

    async def _fail(self, failure: wire.FailureBody, *, tell: Refusal | None) -> None:
        if self._over or self.failure is not None:
            return
        failure = self.redactor.failure(failure)
        self.failure = failure
        if tell is not None:
            self._write_nowait(
                "protocol_error",
                self.redactor.refusal(
                    wire.ProtocolErrorBody(
                        fix=tell.fix, stopped=tell.stopped, why=tell.why
                    )
                ),
            )
        error = ConnectionFailed(failure)
        for inflight in self._inflight.values():
            if not inflight.future.done():
                inflight.future.set_exception(error)
        self._inflight.clear()
        await self._release(error, graceful=False)

    async def shutdown(self) -> None:
        """Close the socket (after `close()` returned, or to give up)."""
        await self._release()


def _check_timers(timers: Sequence[wire.Timer], limit: int) -> None:
    if len(timers) > limit:
        raise ProtocolViolation(
            "bounds_exceeded", f"{len(timers)} timers, above max_timers {limit}"
        )
    if len({timer.id for timer in timers}) != len(timers):
        raise ProtocolViolation("timers_invalid", "two timers share an id")


def _check_outputs(
    outputs: Sequence[wire.Output],
    declarations: wire.Declarations,
    limits: wire.FrameworkLimits,
) -> None:
    ports = {port.name: port for port in declarations.ports}
    request_ids: list[str] = []
    for output in outputs:
        port = ports.get(output.port)
        if port is None or port.direction != "out":
            raise ProtocolViolation(
                "output_port_invalid", f"{output.port!r} is not a declared output port"
            )
        if output.request_id is not None:
            if port.role != "request":
                raise ProtocolViolation(
                    "request_id_invalid",
                    f"request_id on {output.port!r}, which is no request port",
                )
            request_ids.append(output.request_id)
        if output.reply_to is not None and port.role != "reply":
            raise ProtocolViolation(
                "reply_to_invalid",
                f"reply_to on {output.port!r}, which is no reply port",
            )
        if output.receiver is not None and port.role not in ("data", "control"):
            raise ProtocolViolation(
                "output_receiver_not_allowed",
                f"receiver on {output.port!r}, a {port.role} port",
            )
    if len(set(request_ids)) != len(request_ids):
        raise ProtocolViolation("request_id_invalid", "two outputs share a request_id")
    if len(request_ids) > limits.max_requests:
        raise ProtocolViolation(
            "bounds_exceeded",
            f"{len(request_ids)} requests, above max_requests {limits.max_requests}",
        )


def _check_advanced(
    body: wire.AdvancedBody,
    declarations: wire.Declarations,
    limits: wire.FrameworkLimits,
) -> None:
    _check_outputs(body.outputs, declarations, limits)
    if body.timers is not None:
        _check_timers(body.timers.set, limits.max_timers)
        if len(body.timers.cancel) > limits.max_timers:
            raise ProtocolViolation("bounds_exceeded", "too many timers to cancel")
    if (
        isinstance(body.wake_on, wire.WakeOnReplies)
        and len(body.wake_on.ids) > limits.max_requests
    ):
        raise ProtocolViolation(
            "bounds_exceeded", "wake_on names more request ids than max_requests"
        )
    if declarations.duration_source == "model" and body.t_end is None:
        raise ProtocolViolation(
            "end_time_invalid", "a component with a declared duration returns t_end"
        )
    if declarations.duration_source == "measured" and body.t_end is not None:
        raise ProtocolViolation(
            "end_time_invalid", "a measured component returns no t_end"
        )
