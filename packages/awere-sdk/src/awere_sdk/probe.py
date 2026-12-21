"""The SDK's conformance probe (`spec/conformance/probe.md`).

`awere protocol check` drives this component through the SDK's host. `awere-sdk probe
DIR` writes its code directory, whose `awere_probe.py` binds `Probe` (the default
entry `awere_probe:Probe`):

    awere-sdk probe build/probe
    awere protocol check --command build/probe/awere-host --bundle build/probe
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any

import awere_sdk as sdk
from awere_sdk._probe_schemas import (
    BINARY_SCHEMA,
    Answer,
    Ask,
    Command,
    Config,
    Document,
    Out,
)
from awere_sdk._schemas import model_of, root_of
from awere_sdk.canonical import JsonValue


@dataclass
class ProbeState:
    """The probe’s key-value store and command counter."""

    keys: dict[str, JsonValue] = field(default_factory=dict)
    count: int = 0


def _bytes(size: int) -> bytes:
    return bytes(number % 251 for number in range(size))


def _given(value: JsonValue | sdk.Absent) -> JsonValue:
    """A command's `any` member; one that the command leaves out is `null`."""
    return None if value is sdk.ABSENT else value


def _emit_raw(
    ctx: sdk.Context, value: JsonValue, after: str, to: str | None = None
) -> None:
    """Output `value` on `out` as it is. The suite's `emit` command sends values that
    are not `awere.probe.out` values (`{"x": 1}`, `"late"`); it plays the framework
    and does not check them, so the probe passes them through the SDK's engine
    without its schema check."""
    from awere_sdk._engine import EngineContext
    from awere_sdk._plan import PlannedOutput

    assert isinstance(ctx, EngineContext)
    ctx.queue_output(PlannedOutput("out", value, receiver=to), after)


def _config(value: JsonValue) -> Config:
    """The probe's configuration: `null` or a map (probe.md), as a `Config`."""
    handle = root_of(Config)
    assert handle is not None
    return model_of(handle).codec.from_value({} if value is None else value)


def _passed_through(cls: type) -> sdk.Schema[JsonValue]:
    """A handle of a built-in probe schema whose values the engine passes through as
    they are: the suite plays the framework and sends values that the built-in
    document does not accept (a `null` configuration, a reply `42`); the framework's
    built-in document stays the one that counts."""
    handle = root_of(cls)
    assert handle is not None
    return sdk.alias(
        handle.id, handle.version, JsonValue, source_digest=handle.source_digest
    )


__all__ = ["Probe", "ProbeState"]


class Probe(sdk.Component[JsonValue, ProbeState]):
    """The SDK component driven by the host protocol conformance suite."""

    lookahead = "1/10"
    deterministic = True
    config_schema = _passed_through(Config)
    """`null` or a map (probe.md), read with `_config`."""

    command = sdk.In(Command)
    binary_in = sdk.In(BINARY_SCHEMA)
    document_in = sdk.In(Document)
    out = sdk.Out(Out)
    binary = sdk.Out(BINARY_SCHEMA)
    document = sdk.Out(Document)
    ask = sdk.Request(Ask, _passed_through(Answer), reply_port="answer")
    named = sdk.Timer()
    token = sdk.Credential(use="insecure_plaintext", scope="external-resource")

    def initialize(self, ctx: sdk.Context, config: JsonValue) -> ProbeState:
        """Initialize the probe store and schedule configured timers.

        Args:
            ctx: Framework handles used to schedule timers.
            config: Probe settings as a JSON object, or null for defaults.

        Raises:
            RuntimeError: If requested by the conformance configuration.
        """
        settings = _config(config)
        if settings.fail_initialize:
            raise RuntimeError(settings.fail_initialize)
        for timer in settings.timers or ():
            ctx.set_timer(self.named, after=timer.after, key=timer.name)
        return ProbeState()

    def restore(
        self,
        ctx: sdk.Context,
        config: JsonValue,
        state: ProbeState,
        *,
        previous: JsonValue,
    ) -> ProbeState:
        """Resume with the probe state from the capture.

        Raises:
            Refuse: If requested by the conformance configuration.
        """
        if _config(config).refuse_restore:
            raise sdk.Refuse("the probe is configured to refuse a restore")
        return state

    def _need(self, name: str | None) -> sdk.BoundCredential:
        if name != self.token.name:
            raise RuntimeError(f"the probe has no credential need {name!r}")
        return self.token

    @command.handler
    def on_command(self, ctx: sdk.Context, input: sdk.Input[Command]) -> None:
        """Apply the conformance command and emit any requested results."""
        value = input.value
        after = value.after or "1/10"
        state = self.state
        if value.kind == "append":  # the one command that does not count
            listed = state.keys.setdefault(str(value.key), [])
            assert isinstance(listed, list)
            listed.append(_given(value.value))
            return
        state.count += 1
        match value.kind:
            case "emit":
                _emit_raw(ctx, _given(value.value), after, value.name)
            case "set":
                state.keys[str(value.key)] = _given(value.value)
            case "get":
                key = str(value.key)
                ctx.emit(self.out, Out(key=key, value=state.keys.get(key)), after=after)
            case "count":
                ctx.emit(self.out, Out(count=state.count), after=after)
            case "timer":
                ctx.set_timer(self.named, after=str(value.after), key=value.name)
            case "cancel":
                ctx.cancel_timer(self.named, key=value.name)
            case "evidence":
                for number in range(value.n or 0):
                    record: dict[str, Any] = {"i": number, "count": state.count}
                    if value.size is not None:
                        record["image"] = sdk.Object(_bytes(value.size), "image/png")
                    ctx.evidence(record)
            case "binary":
                data = sdk.Object(_bytes(value.size or 0), "application/octet-stream")
                ctx.emit(self.binary, data, after=after)
            case "document":
                image = sdk.Object(_bytes(value.size or 0), "image/png")
                ctx.emit(
                    self.document,
                    Document(caption=str(value.caption), image=image),
                    after=after,
                )
            case "ask":
                query = _given(value.query)
                pending = ctx.request(
                    self.ask, Ask(query=query), tag=query, after=after
                )
                ctx.wake_on_replies(pending)
            case "end":
                ctx.end("done", "probe", after=after)
            case "fail":
                raise RuntimeError(value.message)
            case "leak":
                secret = ctx.insecure_credential(self._need(value.need))
                raise RuntimeError("the credential is " + secret)
            case "credential_length":
                secret = ctx.insecure_credential(self._need(value.need))
                ctx.emit(self.out, Out(length=len(secret)), after=after)
            case other:
                raise RuntimeError(f"unknown probe command {other!r}")

    @ask.handler
    def on_answer(self, ctx: sdk.Context, reply: sdk.Reply[JsonValue]) -> None:
        """Emit the reply value together with the original query tag."""
        ctx.emit(
            self.out, Out(answer=reply.value, query=reply.request.tag), after="1/10"
        )

    @binary_in.handler
    def on_binary(self, ctx: sdk.Context, input: sdk.Input[sdk.Object]) -> None:
        """Emit the size and SHA-256 hex digest of the binary input."""
        data = input.value.data
        ctx.emit(
            self.out,
            Out(size=len(data), sha256=hashlib.sha256(data).hexdigest()),
            after="1/10",
        )

    @document_in.handler
    def on_document(self, ctx: sdk.Context, input: sdk.Input[Document]) -> None:
        """Emit the caption, size and SHA-256 hex digest of the image."""
        data = input.value.image.data
        ctx.emit(
            self.out,
            Out(
                caption=input.value.caption,
                size=len(data),
                sha256=hashlib.sha256(data).hexdigest(),
            ),
            after="1/10",
        )

    @named.handler
    def on_timer(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        """Emit the key of the fired timer at the current time."""
        ctx.emit(self.out, Out(fired=event.key), after=0)
