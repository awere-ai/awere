"""The host end of a connection: what an SDK builds on (spec S5; roles in 5.1).

`HostConnection` speaks for one component instance. `handshake()` sends `hello` and
checks the `welcome`; `serve(handler)` then reads until the instance is closed. The
reader runs apart from the component: a lifecycle call runs as a task, so while the
component's code runs the host still serves `want`, accepts receipts and reads the
next frames (5.8 item 2). Handler methods are coroutines; an SDK that runs ordinary
blocking component code puts it in a worker thread behind them.

Evidence goes through `CallContext.evidence`, which waits when the negotiated window
of unacknowledged messages is full and wakes when receipts arrive. Objects that an
answer references are offered first (`auto_offer`) and are served until the next
lifecycle call.
"""

from __future__ import annotations

import asyncio
import traceback
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import cast

from awere_sdk._protocol.codec import Message, MessageCodec
from awere_sdk._protocol.connection import Endpoint, message_class
from awere_sdk._protocol.constants import CALL_KINDS, PRE_WELCOME_FRAME_LIMIT
from awere_sdk._protocol.errors import (
    CallSequenceError,
    ComponentFailure,
    ConnectionLost,
    FrameTooLarge,
    ProtocolRefused,
    ProtocolViolation,
)
from awere_sdk._protocol.framing import (
    KIND_CHUNK,
    KIND_MESSAGE,
    encode_frame,
    read_frame,
)
from awere_sdk._protocol.handshake import HostProfile, check_welcome
from awere_sdk._protocol.objects import (
    ObjectBackend,
    ObjectExchange,
    collect_references,
    listed_objects,
)
from awere_sdk._protocol.redaction import Redactor
from awere_sdk._protocol.snapshot import Baseline, Entries, check_snapshot, entry_id
from awere_sdk._refusal import Refusal, RefusalClass
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import JsonValue, canonical_bytes, parse_json_bytes


class HostHandler:
    """The component side of a host. Override what the component supports."""

    async def credentials(self, needs: Mapping[str, str]) -> None:
        """The credential needs (5.9); may be empty. Keep them for the instance's life."""

    async def initialize(
        self, context: CallContext, body: wire.InitializeBody
    ) -> Sequence[wire.Timer]:
        raise NotImplementedError

    async def restore(self, context: CallContext, body: wire.RestoreBody) -> str | None:
        """None accepts the snapshot; a text refuses it (a normal answer)."""
        raise NotImplementedError

    async def advance(
        self, context: CallContext, body: wire.AdvanceBody
    ) -> wire.AdvancedBody:
        raise NotImplementedError

    async def capture(self, context: CallContext) -> Entries:
        """The complete entries. The host sends `unchanged` for those equal to its
        baseline."""
        raise NotImplementedError

    def open_tasks(self) -> tuple[str, ...]:
        """After a capture: the ids of the component's open tasks, in start order
        (`captured.open_tasks`). None by default."""
        return ()

    async def close(self, context: CallContext, reason: str) -> None:
        """Release what the component holds; the host answers `closed` after this."""

    async def deliver(self, inputs: Sequence[wire.Input]) -> None:
        """Inputs of a real component (5.11)."""


@dataclass
class CallContext:
    """What a handler may do during one call."""

    connection: HostConnection
    kind: str
    message_id: int
    execution: str | None = None
    _seq: int = 0
    _view_seq: int = 0

    async def view(self, format: str, sync: bool, data: object) -> None:
        """Send one view (5.7.3). It has no answer and no window."""
        if self.kind != "advance" or self.execution is None:
            raise CallSequenceError("a view belongs to an advance")
        self._view_seq += 1
        try:
            await self.connection.send_message(
                "view",
                wire.ViewBody(
                    execution=self.execution,
                    sequence=self._view_seq,
                    format=format,
                    sync=sync,
                    data=cast(JsonValue, data),
                ),
            )
        except FrameTooLarge:
            # Nothing was written: the next view takes the number.
            self._view_seq -= 1
            raise

    async def evidence(self, record: object, objects: Sequence[str] = ()) -> None:
        """Send one evidence record and the objects inside it; waits while the
        window is full (5.7.3)."""
        if self.kind != "advance" or self.execution is None:
            raise CallSequenceError("evidence belongs to an advance")
        self._seq += 1
        sequence = self._seq
        try:
            await self.connection._send_evidence(
                self.execution, sequence, record, tuple(objects)
            )
        except FrameTooLarge:
            # Nothing was written: the next record takes the number (5.7.3).
            if self._seq == sequence:
                self._seq -= 1
            raise

    async def fetch(self, *references: wire.ObjectReference) -> None:
        """Hold the objects locally, asking the framework for those that are missing."""
        assert self.connection.exchange is not None
        await self.connection.exchange.ensure(references)


class HostConnection(Endpoint):
    def __init__(
        self,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
        profile: HostProfile,
        backend: ObjectBackend,
        *,
        redactor: Redactor | None = None,
        auto_offer: bool = True,
        send_bye: bool = True,
        codec: MessageCodec | None = None,
    ) -> None:
        super().__init__("host", reader, writer, codec or MessageCodec("host"))
        self.profile = profile
        self.instance = profile.instance
        self.backend = backend
        self.redactor = redactor or Redactor()
        self.auto_offer = auto_offer
        self.send_bye = send_bye
        self.welcome: wire.WelcomeBody | None = None
        self.baseline = Baseline()
        self._handler: HostHandler | None = None
        self.refused: Refusal | None = None
        self._state = "new"  # new, welcomed, credentials, running, closed
        self._current: CallContext | None = None
        self._window: asyncio.Semaphore | None = None
        self._receipts: dict[int, int] = {}
        self._pending_capture: tuple[int, Entries] | None = None
        self._respond_lock = asyncio.Lock()
        self._ordered_lock = asyncio.Lock()

    # Handshake ---------------------------------------------------------------------

    async def handshake(self) -> wire.WelcomeBody:
        """Send hello; return the welcome. Raises `ProtocolRefused` when the
        framework answers with `protocol_error`. A framework that breaks the protocol
        before `welcome` is answered with a `protocol_error` (5.12 item 6): nothing is
        negotiated yet, so there is no instance to fail."""
        hello_id, _ = await self.send_message("hello", self.profile.hello_body())
        try:
            return await self._receive_welcome(hello_id)
        except ProtocolViolation as violation:
            try:
                await self.send_message(
                    "protocol_error",
                    wire.ProtocolErrorBody(
                        stopped="the connection before welcome",
                        why=f"{violation.code}: {violation.message}",
                        fix="report the defect of the framework",
                    ),
                )
            except (ConnectionError, OSError):
                pass
            await self._release(None, graceful=False)
            raise

    async def _receive_welcome(self, hello_id: int) -> wire.WelcomeBody:
        frame = await read_frame(
            self.reader, limit=PRE_WELCOME_FRAME_LIMIT, chunks_allowed=False
        )
        if frame is None:
            raise ConnectionLost("the framework closed the connection before welcome")
        if frame.kind != KIND_MESSAGE:
            raise ProtocolViolation(
                "message_direction_invalid", "the first frame must be a message"
            )
        message = self.codec.decode(frame.payload)
        if isinstance(message, wire.MessageProtocolError):
            await self._release(None, graceful=False)
            body = message.body
            raise ProtocolRefused(_peer_refusal(body))
        if not isinstance(message, wire.MessageWelcome) or message.re != hello_id:
            raise ProtocolViolation(
                "welcome_invalid", "expected welcome answering hello"
            )
        welcome = message.body
        check_welcome(welcome, self.profile)
        self.codec.negotiated(welcome.version.minor, welcome.features)
        self.frame_limit = welcome.limits.frame_limit
        self.welcomed = True
        self._state = "welcomed"
        self.welcome = welcome
        self._window = asyncio.Semaphore(welcome.limits.evidence_window)
        self.exchange = ObjectExchange(
            backend=self.backend,
            link=self,
            chunk_size=welcome.limits.chunk_size,
            max_digests=welcome.limits.max_digests,
            max_object_size=self.profile.max_object_size,
            want_outside_scope_is_violation=False,
            unavailable_is_violation=False,
            on_error=self._exchange_error,
        )
        return welcome

    # Serving -----------------------------------------------------------------------

    async def serve(self, handler: HostHandler) -> None:
        """Read and answer until the instance is closed or the connection ends."""
        assert self.exchange is not None, "handshake() first"
        self._handler = handler
        try:
            while True:
                frame = await read_frame(
                    self.reader, limit=self.frame_limit, chunks_allowed=True
                )
                if frame is None:
                    await self.on_connection_lost(None)
                    return
                if frame.kind == KIND_CHUNK:
                    self.exchange.on_chunk(frame.payload)
                else:
                    message = self.codec.decode(frame.payload)
                    try:
                        self._handle(message)
                    except ProtocolViolation as violation:
                        if (
                            message.kind not in CALL_KINDS
                            or message.instance != self.instance
                        ):
                            raise
                        await self.on_violation(violation, call=message)
                        return
        except ProtocolRefused:
            await self._release(None, graceful=False)
            raise
        except ProtocolViolation as violation:
            await self.on_violation(violation)
        except (ConnectionError, OSError) as error:
            await self.on_connection_lost(error)
        except asyncio.CancelledError:
            if not self._over:
                raise
        except BaseException as error:  # noqa: BLE001
            await self.on_internal_error(error)

    def _handle(self, message: Message) -> None:
        assert self.exchange is not None
        if self._over:
            return
        info = self.codec.info(message.kind)
        assert info is not None
        if info.scope == "instance" and message.instance != self.instance:
            raise ProtocolViolation(
                "message_scope_invalid",
                f"{message.kind} names instance {message.instance!r}",
            )
        exchange = self.exchange
        handler = self._handler
        assert handler is not None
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
            case wire.MessageEvidenceReceipt():
                sequence = self._receipts.pop(message.re or 0, None)
                if sequence is None or sequence != message.body.sequence:
                    raise ProtocolViolation(
                        "correlation_invalid", "receipt names no outstanding evidence"
                    )
                assert self._window is not None
                self._window.release()
            case wire.MessageCapturedOk():
                pending = self._pending_capture
                if pending is None or pending[0] != message.re:
                    raise ProtocolViolation(
                        "correlation_invalid",
                        "captured_ok names no outstanding captured",
                    )
                self._pending_capture = None
                self.baseline.adopt(pending[1])
            case wire.MessageCredentials():
                if self._state != "welcomed":
                    raise ProtocolViolation(
                        "message_order_invalid", "credentials once, right after welcome"
                    )
                self._state = "credentials"
                self.redactor.add(message.body.needs.values())
                self.spawn(
                    self._under(
                        self._ordered_lock,
                        lambda: handler.credentials(dict(message.body.needs)),
                    )
                )
            case wire.MessageProtocolError():
                body = message.body
                self.refused = _peer_refusal(body)
                raise ProtocolRefused(self.refused)
            case wire.MessageDeliver():
                self.exchange.note_peer_references(
                    collect_references(message.body.inputs)
                )
                self.spawn(
                    self._under(
                        self._ordered_lock, lambda: handler.deliver(message.body.inputs)
                    )
                )
            case _ if message.kind in CALL_KINDS:
                self._start_call(message)
            case _:
                raise ProtocolViolation(
                    "message_direction_invalid", f"unexpected {message.kind}"
                )

    def _start_call(self, message: Message) -> None:
        assert self.exchange is not None
        if self._current is not None:
            raise ProtocolViolation(
                "call_in_flight", "a lifecycle call arrived while another is in flight"
            )
        kind = message.kind
        order = {
            "initialize": ("credentials",),
            "restore": ("credentials",),
            "advance": ("running",),
            "capture": ("running",),
            "close": ("welcomed", "credentials", "running"),
        }[kind]
        if self._state not in order:
            raise ProtocolViolation(
                "message_order_invalid",
                f"{kind} is not valid now (state {self._state})",
            )
        self.exchange.forget_references()
        execution = (
            message.body.execution if isinstance(message, wire.MessageAdvance) else None
        )
        self._current = CallContext(self, kind, message.id, execution)
        self.spawn(self._run_call(self._current, message))

    async def _run_call(self, context: CallContext, message: Message) -> None:
        handler = self._handler
        assert handler is not None and self.exchange is not None
        answer_kind: str
        answer: object
        pending_entries: Entries = {}
        violated = False
        try:
            wanted = collect_references(message.body)
            self.exchange.note_peer_references(wanted)
            match message:
                case wire.MessageInitialize(body=body):
                    timers = await handler.initialize(context, body)
                    answer_kind, answer = (
                        "initialized",
                        wire.InitializedBody(timers=tuple(timers)),
                    )
                    self._state = "running"
                case wire.MessageRestore(body=body):
                    check_snapshot(body.snapshot, allow_unchanged=False)
                    reason = await handler.restore(context, body)
                    if reason is None:
                        answer_kind, answer = "restored", wire.Empty()
                        self.baseline.adopt(dict(body.snapshot.entries))
                        self._state = "running"
                    else:
                        answer_kind, answer = (
                            "refused",
                            wire.RefusedBody(reason=self.redactor.text(reason)),
                        )
                case wire.MessageAdvance(body=body):
                    advanced = await handler.advance(context, body)
                    answer_kind, answer = "advanced", advanced
                case wire.MessageCapture():
                    entries = _detached(await handler.capture(context))
                    snapshot = self._snapshot_for_wire(entries)
                    open_tasks = handler.open_tasks()
                    answer_kind, answer = (
                        "captured",
                        wire.CapturedBody(
                            snapshot=snapshot, open_tasks=tuple(open_tasks) or None
                        ),
                    )
                    pending_entries = entries
                case wire.MessageClose(body=body):
                    await handler.close(context, body.reason)
                    answer_kind, answer = "closed", wire.Empty()
                case _:
                    raise AssertionError(message.kind)
        except ProtocolViolation as violation:
            answer_kind = "failure"
            violated = True
            answer = self._failure(
                context,
                "protocol_violation",
                f"{violation.code}: {violation.message}",
                None,
            )
        except asyncio.CancelledError:
            raise
        except ComponentFailure as error:
            answer_kind = "failure"
            answer = self._failure(
                context,
                "component_error",
                error.message,
                "".join(traceback.format_exception(error)),
                code=error.code,
                diagnosis=error.diagnosis,
            )
        except Exception as error:  # noqa: BLE001 - the component's failure
            answer_kind = "failure"
            answer = self._failure(
                context,
                "component_error",
                f"{type(error).__name__}: {error}",
                "".join(traceback.format_exception(error)),
            )
        try:
            references = collect_references(answer)
            if answer_kind != "failure":
                self.exchange.reference(references)
                if self.auto_offer and references:
                    await self.exchange.offer(references)
            assigned = None
            if answer_kind == "captured":

                def assigned(identifier: int) -> None:
                    self._pending_capture = (identifier, pending_entries)

            try:
                await self.send_message(
                    answer_kind, answer, re=context.message_id, assigned=assigned
                )
            except FrameTooLarge as error:
                # The answer cannot cross the connection in one frame. This is the
                # component's failure, not a lost host: say what to do.
                self._pending_capture = None
                too_large, answer_kind = answer_kind, "failure"
                answer = self._failure(
                    context,
                    "component_error",
                    f"the {too_large} answer does not fit one frame ({error}); "
                    "a message is at most the connection's "
                    "frame limit (16 MiB locally): send large values as sdk.Object (an "
                    "object crosses in chunks); the Python SDK stores a large state "
                    "as binary entries itself, and a host of another SDK returns it as "
                    "binary entries",
                    None,
                )
                await self.send_message(
                    answer_kind, answer, re=context.message_id, assigned=None
                )
            self._current = None
            if violated:
                # S5 5.12 rule 6: one failure, then nothing more, and the end of the
                # connection (the host program exits with a nonzero status).
                self.failure = cast(wire.FailureBody, answer)
                await self._release(None, graceful=False)
                return
            if answer_kind == "closed":
                self._state = "closed"
                if self.send_bye:
                    try:
                        await self.send_message("bye", wire.Empty())
                    except (ConnectionError, OSError):
                        pass
                await self._release()
        except (ConnectionError, OSError) as error:
            await self.on_connection_lost(error)

    def _failure(
        self,
        context: CallContext,
        klass: str,
        message: str,
        detail: str | None,
        *,
        code: str | None = None,
        diagnosis: object = None,
    ) -> wire.FailureBody:
        return self.redactor.failure(
            wire.FailureBody(
                call=wire.CallReference(
                    execution=context.execution, kind=cast(wire.CallKind, context.kind)
                ),
                class_=cast(wire.FailureClass, klass),
                code=code,
                component_diagnosis=cast(JsonValue, diagnosis),
                detail=detail,
                finder="host",
                message=message,
            )
        )

    def _snapshot_for_wire(self, entries: Entries) -> wire.Snapshot:
        """Send `unchanged` for each entry that equals the baseline's (5.7.4)."""
        wire_entries: dict[str, wire.SnapshotEntry] = {}
        for key, entry in entries.items():
            if key in self.baseline.entries:
                found = entry_id(entry)
                if self.baseline.entry_id(key) == found:
                    wire_entries[key] = wire.SnapshotEntryUnchanged(entry_id=found)
                    continue
            wire_entries[key] = entry
        return wire.Snapshot(entries=wire_entries)

    async def _send_evidence(
        self,
        execution: str,
        sequence: int,
        record: object,
        objects: tuple[str, ...],
    ) -> None:
        assert self._window is not None and self.exchange is not None
        await self._window.acquire()
        try:
            if objects:
                references = [ref for _, ref in listed_objects(record, objects)]
                self.exchange.reference(references)
                if self.auto_offer:
                    await self.exchange.offer(references)

            def assigned(identifier: int) -> None:
                self._receipts[identifier] = sequence

            await self.send_message(
                "evidence",
                wire.EvidenceBody(
                    execution=execution,
                    object_pointers=objects,
                    record=cast(JsonValue, record),
                    sequence=sequence,
                ),
                assigned=assigned,
            )
        except FrameTooLarge as error:
            self._window.release()
            raise FrameTooLarge(
                f"the evidence record does not fit one frame ({error}); a message is "
                "at most the connection's frame limit (16 MiB locally): evidence is "
                "small structured data, so put less in one record or split it into "
                "several; large data belongs in an output as sdk.Object"
            ) from None
        except BaseException:
            self._window.release()
            raise

    # Failure and end ---------------------------------------------------------------

    async def on_violation(
        self, violation: ProtocolViolation, *, call: Message | None = None
    ) -> None:
        """A breach by the framework: report it (5.12 item 1) and stop."""
        if self._over:
            return
        reference = None
        if call is not None:
            reference = wire.CallReference(
                kind=cast(wire.CallKind, call.kind),
                execution=call.body.execution
                if isinstance(call, wire.MessageAdvance)
                else None,
            )
        failure = self.redactor.failure(
            wire.FailureBody(
                call=reference,
                class_="protocol_violation",
                finder="host",
                message=f"{violation.code}: {violation.message}",
            )
        )
        self.failure = failure
        try:
            self.writer.write(
                self._frame_for(
                    "failure", failure, re=None if call is None else call.id
                )
            )
        except Exception:  # noqa: BLE001
            pass
        await self._release(None, graceful=False)

    def _frame_for(self, kind: str, body: object, *, re: int | None = None) -> bytes:
        message = message_class(kind)(
            id=self.codec.next_id(),
            instance=self.instance if re is not None else "",
            re=re,
            body=body,
        )
        return encode_frame(
            KIND_MESSAGE, self.codec.encode(message), limit=self.frame_limit
        )

    async def on_connection_lost(self, error: BaseException | None) -> None:
        if not self._over and self._state != "closed" and self.failure is None:
            self.failure = wire.FailureBody(
                class_="host_lost",
                finder="host",
                message="the framework closed the connection"
                + (f" ({error})" if error else ""),
            )
        await self._release(None, graceful=False)

    async def on_internal_error(self, error: BaseException) -> None:
        self.failure = wire.FailureBody(
            class_="component_error",
            finder="host",
            message=f"internal error in the host end: {error}",
            detail="".join(traceback.format_exception(error)),
        )
        await self._release(error, graceful=False)

    def _exchange_error(self, error: BaseException) -> None:
        asyncio.get_running_loop().create_task(self._handle_error(error))


def _detached(entries: Entries) -> Entries:
    """The capture, copied: it becomes the baseline once confirmed, and a baseline
    must not change when the component's own data does (S5 5.7.4). A JSON value
    that shares lists or maps with live state would turn a changed entry into an
    `unchanged` one."""
    return {
        key: wire.SnapshotEntryJson(
            value=cast(JsonValue, parse_json_bytes(canonical_bytes(entry.value)))
        )
        if isinstance(entry, wire.SnapshotEntryJson)
        else entry
        for key, entry in entries.items()
    }


def _peer_refusal(body: wire.ProtocolErrorBody) -> Refusal:
    """The framework's `protocol_error` as a refusal. The wire form carries no class
    or code, so the refusal is `peer_refused`, engineering; the host cannot judge validity."""
    return Refusal(
        "peer_refused",
        body.stopped or "(not stated)",
        body.why or "(not stated)",
        body.fix or "(not stated)",
        RefusalClass.ENGINEERING,
    )
