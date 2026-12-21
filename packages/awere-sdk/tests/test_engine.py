"""Python handlers (docs/reference/api/components.md) implement S2 2.5 and S4 4.5.3: a sloppy author is corrected, every boundary is
capturable, and the wire form is what the framework checks (S4 4.5.1 and 4.5.2)."""

from __future__ import annotations

import dataclasses
import hashlib
import zlib
from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest
from engine_support import (
    AnyValue,
    Base,
    Blob,
    Config,
    Gallery,
    Holds,
    Part,
    R,
    call,
    item,
    make,
    new_engine,
    outs,
    part,
    records,
    restore,
    sdk_bootstrap,
    timers_of,
)

import awere_sdk as sdk
from awere_sdk import _capture
from awere_sdk._capture import INLINE_PART_BYTES, INLINE_PARTS_BYTES
from awere_sdk._engine import (
    STEP_PREFIX,
    Engine,
    EngineContext,
    seconds,
)
from awere_sdk._protocol.objects import MemoryObjectBackend, listed_objects
from awere_sdk._protocol.snapshot import entry_id
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import canonical_bytes


def _part_key(name: str) -> str:
    """The entry key of a large field of the author state."""
    return "author/" + hashlib.sha256(name.encode()).hexdigest()[:16]


# Durations ------------------------------------------------------------------------------


def test_author_durations_are_exact_and_round_up_to_ticks() -> None:
    assert seconds(1) == 1 and seconds("1/3") == Fraction(1, 3)
    assert seconds(Fraction(1, 4)) == Fraction(1, 4)
    assert seconds(0.3) == Fraction(3, 10)  # a float is its decimal text, not its bits
    for bad in (-1, "-1", "x", True, "0.5", None):
        with pytest.raises(sdk.AuthorError):
            seconds(cast(Any, bad))

    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, "late", after="1/4")  # 2.5 ticks at R = 10: three

    body = call(make(C()), inputs=(item(at=2),))
    assert body.t_end == 5 and outs(body) == [("out", "late")]


# Return on the first output ------------------------------------------------------------


def test_an_output_ends_the_call_at_the_batch_time_and_later_activity_becomes_timers() -> (
    None
):
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, "now")
            ctx.emit(self.out, "later", after=1)
            ctx.emit(self.out, "much later", after=2)

    engine = make(C())
    body = call(engine, inputs=(item(at=3),))
    assert body.t_end == 3 and outs(body) == [("out", "now")]
    steps = timers_of(body)
    assert sorted(steps.values()) == [13, 23] and all(
        k.startswith(STEP_PREFIX) for k in steps
    )
    # When the completion timer fires the SDK emits the stored output itself.
    first = min(steps, key=lambda k: steps[k])
    second = call(engine, t=3, timers=((first, 13),), bound=100)
    assert second.t_end == 13 and outs(second) == [("out", "later")]


def test_without_an_immediate_output_the_earliest_step_happens_inside_the_call() -> (
    None
):
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, "second", after=2)
            ctx.emit(self.out, "first", after="1/2")

    body = call(make(C()), inputs=(item(at=0),), bound=100)
    assert body.t_end == 5 and outs(body) == [("out", "first")]
    assert sorted(timers_of(body).values()) == [20]  # "second" waits as a timer


def test_steps_at_the_same_time_leave_together() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, "a", after=1)
            ctx.emit(self.out, "b", after=1)

    body = call(make(C()), inputs=(item(at=0),))
    assert body.t_end == 10 and outs(body) == [("out", "a"), ("out", "b")]


def test_an_end_ends_the_call_and_drops_the_rest() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.end("done", "because", after=0)
            ctx.emit(self.out, "never", after=3)

    engine = make(C())
    body = call(engine, inputs=(item(at=4),))
    assert body.t_end == 4 and body.end == wire.End(outcome="done", reason="because")
    assert body.wake_on is None and timers_of(body) == {}
    assert engine.state.steps == {}


def test_a_delayed_end_is_a_step_too() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.end("done", after=1)

    engine = make(C())
    inside = call(engine, inputs=(item(at=0),), bound=100)
    assert inside.t_end == 10 and inside.end is not None
    deferred = call(make(C()), inputs=(item(at=0),), bound=10)
    assert deferred.end is None and len(timers_of(deferred)) == 1


# The bound ---------------------------------------------------------------------------------


@pytest.mark.parametrize("bound", [5, 10])
def test_activity_at_or_beyond_the_bound_time_becomes_a_completion_timer(
    bound: int,
) -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, "x", after=1)  # time 10: not before the bound

    body = call(make(C()), inputs=(item(at=0),), bound=bound)
    assert outs(body) == [] and body.t_end == bound
    assert list(timers_of(body).values()) == [10]


def test_a_step_just_before_the_bound_stays_inside() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, "x", after=1)

    body = call(make(C()), inputs=(item(at=0),), bound=11)
    assert body.t_end == 10 and outs(body) == [("out", "x")]


def test_a_call_with_nothing_to_do_returns_at_the_bound_or_the_batch_time() -> None:
    assert call(make(Base()), inputs=(item(at=2),), bound=50).t_end == 50
    assert call(make(Base()), inputs=(item(at=2),), bound=None).t_end == 2


def test_a_timer_inside_the_call_ends_it_early() -> None:
    class C(Base):
        soon = sdk.Timer()

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.set_timer(self.soon, after="1/2")
            ctx.emit(self.out, "x", after=2)

        @soon.handler
        def on_soon(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            pass

    body = call(make(C()), inputs=(item(at=0),), bound=100)
    assert body.t_end == 5 and outs(body) == []
    assert timers_of(body)["soon"] == 5
    assert sorted(v for k, v in timers_of(body).items() if k != "soon") == [20]


def test_a_timer_in_the_past_is_moved_to_the_batch_time() -> None:
    class C(Base):
        old = sdk.Timer()

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.set_timer(self.old, at=0)
            ctx.emit(self.out, "x")

        @old.handler
        def on_old(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            pass

    body = call(make(C()), inputs=(item(at=7),))
    assert timers_of(body)["old"] == 7 and body.t_end == 7


# Keyed timers ------------------------------------------------------------------------------


class Keyed(Base):
    """`t`, set, set two seconds out or cancelled by the input's commands
    (`verb:key`), and `later` (attribute `other`), unkeyed."""

    t = sdk.Timer()
    other = sdk.Timer(name="later")

    def __init__(self) -> None:
        self.fired: list[tuple[str, str | None, Fraction]] = []

    def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        for command in input.value:
            verb, _, key = command.partition(":")
            if verb == "set":
                ctx.set_timer(self.t, key=key or None, after=1)
            elif verb == "set2":
                ctx.set_timer(self.t, key=key or None, after=2)
            elif verb == "cancel":
                ctx.cancel_timer(self.t, key=key or None)
            elif verb == "later":
                ctx.set_timer(self.other, after=3)

    @t.handler
    def on_t(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.fired.append((event.timer, event.key, event.time))

    @other.handler
    def on_other(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.fired.append((event.timer, event.key, event.time))


def test_keyed_timers_are_set_by_name_and_key_and_never_before_t_end() -> None:
    body = call(
        make(Keyed()),
        inputs=(item(value=["set:a", "set:b", "set", "later"]),),
        bound=100,
    )
    assert body.t_end == 10
    assert timers_of(body) == {"t/a": 10, "t/b": 10, "t": 10, "later": 30}
    assert body.timers is not None and body.timers.cancel == ()


def test_setting_a_keyed_timer_again_replaces_it() -> None:
    body = call(make(Keyed()), inputs=(item(value=["set:a", "set2:a", "set:b"]),))
    assert timers_of(body) == {"t/a": 20, "t/b": 10}


def test_cancelling_a_keyed_timer_names_only_that_key() -> None:
    engine = make(Keyed())
    body = call(engine, inputs=(item(value=["set:a", "set:b", "cancel:a"]),))
    assert timers_of(body) == {"t/b": 10}
    assert body.timers is not None and body.timers.cancel == ("t/a",)
    later = call(
        engine, t=1, inputs=(item(id="i2", at=1, value=["cancel", "cancel:b"]),)
    )
    assert later.timers is not None and later.timers.cancel == ("t", "t/b")
    # Cancelled, then set again in the same call: set, not cancelled.
    again = call(
        engine, t=2, inputs=(item(id="i3", at=2, value=["cancel:c", "set:c"]),)
    )
    assert again.timers is not None
    assert timers_of(again) == {"t/c": 12} and again.timers.cancel == ()


def test_a_timer_event_names_the_timer_and_its_key() -> None:
    engine = make(Keyed())
    call(engine, t=10, timers=(("t/a", 10), ("t", 10), ("later", 10), ("t/x/y", 10)))
    assert cast(Keyed, engine.component).fired == [
        ("t", "a", 1),
        ("t", None, 1),
        ("later", None, 1),
        ("t", "x/y", 1),
    ]


def test_a_timer_key_is_text() -> None:
    class C(Keyed):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.set_timer(self.t, key=cast(Any, 3), after=1)

    with pytest.raises(sdk.AuthorError, match="key is text"):
        call(make(C()), inputs=(item(),))


# Timers and handlers ---------------------------------------------------------------------


def test_timer_handlers_run_before_input_handlers_and_unknown_timers_are_author_errors() -> (
    None
):
    log: list[str] = []

    class C(Base):
        tick = sdk.Timer()

        @tick.handler
        def on_tick(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
            log.append(f"tick@{fired.time}")

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            log.append(f"in@{input.effective}")

    engine = make(C())
    call(engine, t=10, timers=(("tick", 10),), inputs=(item(at=10),))
    assert log == ["tick@1", "in@1"]
    with pytest.raises(sdk.AuthorError, match="no handler for timer 'nobody'"):
        call(engine, t=10, timers=(("nobody", 10),))
    with pytest.raises(sdk.AuthorError, match="not an input port"):
        call(engine, inputs=(item(port="reply_in", at=1),))


def test_set_up_misuse_is_an_author_error() -> None:
    class Initial(Base):
        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            ctx.emit(self.out, 1)

    with pytest.raises(sdk.AuthorError, match="initialize produces no outputs"):
        make(Initial())

    class Bad(Base):
        ask = sdk.Request(AnyValue, AnyValue, reply_port="reply_in")
        serve = sdk.Serve(AnyValue, AnyValue, name="question", reply_port="answer")
        t = sdk.Timer()

        def __init__(self, mode: str) -> None:
            self.mode = mode

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            port: Any = None
            if self.mode == "port":
                port = self.inp
            elif self.mode == "request":
                port = self.ask
            elif self.mode == "reply":
                port = self.serve
            elif self.mode == "string":
                port = "out"
            elif self.mode == "both":
                ctx.set_timer(self.t)
            elif self.mode == "reply_to_input":
                ctx.reply(cast(Any, input), 1)
            ctx.emit(port, 1)

        @ask.handler
        def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
            pass

        @serve.handler
        def on_question(
            self, ctx: sdk.Context, request: sdk.Requested[Any, Any]
        ) -> None:
            pass

        @t.handler
        def on_t(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            pass

    for mode, message in (
        ("port", "expected a BoundOut"),
        ("request", "expected a BoundOut"),
        ("reply", "expected a BoundOut"),
        ("string", "expected a BoundOut"),
        ("both", "exactly one of after and at"),
        ("reply_to_input", "answers a Requested"),
    ):
        with pytest.raises(sdk.AuthorError, match=message):
            call(make(Bad(mode)), inputs=(item(at=0),))


class _Keeps(Base):
    """Keeps the ctx of initialize, restore or an input "keep"; any other input acts
    on the kept ctx with `act`."""

    ask = sdk.Request(AnyValue, AnyValue)
    t = sdk.Timer()
    views = (sdk.View("t.board", version=1),)

    def __init__(self, act: Callable[[_Keeps, sdk.Context], object]) -> None:
        self.act = act
        self.kept: sdk.Context | None = None

    def initialize(self, ctx: sdk.Context, config: Config) -> Any:
        self.kept = ctx

    def restore(
        self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config | None
    ) -> Any:
        self.kept = ctx

    def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        if input.value == "keep":
            self.kept = ctx
            return
        assert self.kept is not None and self.kept.now == 0  # reading stays allowed
        self.act(self, self.kept)

    @ask.handler
    def on_ask(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
        pass

    @t.handler
    def on_t(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        pass


_ACTS: dict[str, Callable[[_Keeps, sdk.Context], object]] = {
    "emit": lambda c, ctx: ctx.emit(c.out, 1),
    "request": lambda c, ctx: ctx.request(c.ask, 1),
    "end": lambda c, ctx: ctx.end("done"),
    "set_timer": lambda c, ctx: ctx.set_timer(c.t, after=1),
    "cancel_timer": lambda c, ctx: ctx.cancel_timer(c.t),
    "wake_on_timers": lambda c, ctx: ctx.wake_on_timers(),
    "wake_on_any": lambda c, ctx: ctx.wake_on_any(),
    "evidence": lambda c, ctx: ctx.evidence({"x": 1}),
    "view": lambda c, ctx: ctx.view({}, format="t.board"),
    "fetch": lambda c, ctx: ctx.fetch("GET", "http://example.invalid/"),
}


@pytest.mark.parametrize("act", sorted(_ACTS))
@pytest.mark.parametrize("kept", ["initialize", "restore", "advance"])
def test_a_ctx_kept_after_its_call_refuses_to_act(kept: str, act: str) -> None:
    engine = make(_Keeps(_ACTS[act]))
    if kept == "restore":
        entries = engine.capture()
        engine = new_engine(_Keeps(_ACTS[act]))
        assert restore(engine, entries) is None
    elif kept == "advance":
        call(engine, inputs=(item(value="keep"),))
    with pytest.raises(sdk.AuthorError, match="belongs to a call that has ended"):
        call(engine, inputs=(item(id="i2", value="act"),))


def test_ctx_takes_only_the_bound_declarations_of_the_component_called() -> None:
    other: list[Any] = []

    class C(Base):
        t = sdk.Timer()
        token = sdk.Credential(use="insecure_plaintext", scope="api.example.org")

        def __init__(self, mode: str = "") -> None:
            self.mode = mode

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            if self.mode == "class":
                ctx.emit(cast(Any, C.out), 1)
            elif self.mode == "class-timer":
                ctx.set_timer(cast(Any, C.t), after=1)
            elif self.mode == "other":
                ctx.emit(other[0].out, 1)
            elif self.mode == "other-timer":
                ctx.set_timer(other[0].t, after=1)
            elif self.mode == "other-credential":
                ctx.insecure_credential(other[0].token)

        @t.handler
        def on_t(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            pass

    other.append(C())
    for mode in ("class", "class-timer"):
        with pytest.raises(sdk.AuthorError, match="read through the class; pass self"):
            call(make(C(mode)), inputs=(item(),))
    for mode in ("other", "other-timer", "other-credential"):
        engine = make(C(mode), credentials={"token": "value"})
        with pytest.raises(sdk.AuthorError, match="of another component instance"):
            call(engine, inputs=(item(),))


def test_declarations_that_break_the_contract_are_refused_when_the_class_is_made() -> (
    None
):
    """Refuse invalid timer names, missing handlers and duplicate ports."""
    with pytest.raises(sdk.AuthorError, match="does not start with '~'"):
        type("N", (Base,), {"mine": sdk.Timer(name="~mine")})
    with pytest.raises(sdk.AuthorError, match="has no '/'"):
        type("N", (Base,), {"mine": sdk.Timer(name="a/b")})
    with pytest.raises(sdk.AuthorError, match="no handler for timer 'lonely'"):
        type("H", (Base,), {"lonely": sdk.Timer()})
    with pytest.raises(sdk.AuthorError, match="no handler for port 'answer'"):
        type(
            "Q", (Base,), {"ask": sdk.Request(AnyValue, AnyValue, reply_port="answer")}
        )
    with pytest.raises(sdk.AuthorError, match="two ports are named 'in'"):
        type("D", (Base,), {"again": sdk.Out(AnyValue, name="in")})


# Requests and waiting ------------------------------------------------------------------------


@dataclass
class AskerState:
    log: list[object] = field(default_factory=list)
    pending: list[sdk.Pending[Any]] = field(default_factory=list)
    """The requests that wait for their replies, kept in the state."""


class Asker(Base):
    ask = sdk.Request(AnyValue, AnyValue, reply_port="reply_in")
    go = sdk.Timer()
    nag = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> AskerState:
        return AskerState()

    @go.handler
    def on_go(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
        first = ctx.request(self.ask, {"n": 1}, tag="one")
        second = ctx.request(self.ask, {"n": 2}, tag="two")
        self.state.pending = [first, second]
        ctx.wake_on_replies(first, second)

    @ask.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
        self.state.pending.remove(reply.request)  # the same Pending, tag included
        self.state.log.append((reply.request.tag, reply.value))

    def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        self.state.log.append(("other", input.value))

    @nag.handler
    def on_nag(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
        self.state.log.append("nag")


def test_requests_get_deterministic_ids_and_wake_on_is_reasserted_while_waiting() -> (
    None
):
    engine = make(Asker())
    first = call(engine, t=0, timers=(("go", 0),))
    requests = [o for o in first.outputs if isinstance(o, wire.Output)]
    assert [o.request_id for o in requests] == ["inst-rq1", "inst-rq2"]
    assert [o.port for o in requests] == ["ask", "ask"]
    assert first.t_end == 0
    assert first.wake_on == wire.WakeOnReplies(ids=frozenset({"inst-rq1", "inst-rq2"}))
    state = cast(Asker, engine.component).state
    assert state.pending == [
        sdk.Pending("inst-rq1", "ask", "one"),
        sdk.Pending("inst-rq2", "ask", "two"),
    ]
    # A timer fires while waiting: the author did nothing about wake_on, the SDK asserts it.
    nag = call(engine, t=5, timers=(("nag", 5),), bound=20)
    assert nag.wake_on == wire.WakeOnReplies(ids=frozenset({"inst-rq1", "inst-rq2"}))
    # A reply to either request ends the wait and arrives with its request.
    answered = call(
        engine,
        t=6,
        inputs=(item(port="reply_in", at=6, value="r2", reply_to="inst-rq2"),),
    )
    assert answered.wake_on is None
    assert state.log == ["nag", ("two", "r2")]
    assert state.pending == [sdk.Pending("inst-rq1", "ask", "one")]
    assert set(engine.state.requests) == {"inst-rq1"}  # the other is still open


def test_waiting_for_timers_ends_at_the_next_own_timer() -> None:
    class C(Base):
        t = sdk.Timer()

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.wake_on_timers()

        @t.handler
        def on_t(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
            pass

    engine = make(C())
    waiting = call(engine, inputs=(item(at=1),))
    assert waiting.wake_on == wire.WakeOnTimers()
    assert call(engine, t=2, timers=(("t", 2),)).wake_on is None


def test_stop_waiting_and_waiting_without_the_feature() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            if input.value == "wait":
                ctx.wake_on_timers()
            else:
                ctx.wake_on_any()

    engine = make(C())
    assert call(engine, inputs=(item(at=0, value="wait"),)).wake_on is not None
    assert call(engine, inputs=(item(id="i2", at=1, value="go"),)).wake_on is None
    with pytest.raises(sdk.AuthorError, match="wake_on"):
        call(make(C(), wake_on=False), inputs=(item(at=0, value="wait"),))


def test_waiting_for_replies_takes_what_ctx_request_returned() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.wake_on_replies(*input.value)

    with pytest.raises(sdk.AuthorError, match="at least one"):
        call(make(C()), inputs=(item(value=[]),))
    with pytest.raises(sdk.AuthorError, match="what ctx.request returned"):
        call(make(C()), inputs=(item(value=["inst-rq1"]),))


class Server(Base):
    serve = sdk.Serve(AnyValue, AnyValue, name="question", reply_port="answer")

    @serve.handler
    def on_question(self, ctx: sdk.Context, request: sdk.Requested[Any, Any]) -> None:
        ctx.reply(request, {"ok": True, "to": request.value})


def test_replies_are_made_to_the_delivered_request() -> None:
    body = call(make(Server()), inputs=(item(id="in:7", port="question", value=1),))
    (output,) = body.outputs
    assert isinstance(output, wire.Output)
    assert output.port == "answer" and output.value == {"ok": True, "to": 1}
    assert output.reply_to == "in:7" and output.request_id is None


def test_a_delayed_request_registers_at_once_and_is_sent_later() -> None:
    class C(Base):
        ask = sdk.Request(AnyValue, AnyValue, reply_port="reply_in")

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            request = ctx.request(self.ask, "q", after=1)
            ctx.wake_on_replies(request)

        @ask.handler
        def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
            pass

    engine = make(C())
    body = call(engine, inputs=(item(at=0),), bound=100)
    (output,) = body.outputs
    assert isinstance(output, wire.Output) and output.request_id == "inst-rq1"
    assert body.wake_on == wire.WakeOnReplies(ids=frozenset({"inst-rq1"}))


def test_a_request_tag_is_plain_data() -> None:
    class C(Base):
        ask = sdk.Request(AnyValue, AnyValue, reply_port="reply_in")

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.request(self.ask, "q", tag=cast(Any, {1, 2}))

        @ask.handler
        def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
            pass

    with pytest.raises(sdk.AuthorError, match="tag is plain data"):
        call(make(C()), inputs=(item(),))


# Capture and restore -----------------------------------------------------------------------


def test_every_boundary_is_capturable_and_restores_the_continuation() -> None:
    def script() -> list[Any]:
        return [
            dict(t=0, timers=(("go", 0),)),
            dict(t=5, timers=(("nag", 5),), bound=20),
            dict(
                t=6,
                inputs=(
                    item(id="x", port="reply_in", at=6, value="a", reply_to="inst-rq1"),
                ),
            ),
            dict(t=9, inputs=(item(id="y", at=9, value="late"),), bound=40),
            dict(
                t=12,
                inputs=(
                    item(
                        id="z", port="reply_in", at=12, value="b", reply_to="inst-rq2"
                    ),
                ),
            ),
        ]

    reference = make(Asker())
    full = [call(reference, **step) for step in script()]
    for cut in range(len(script()) + 1):
        engine = make(Asker())
        done = [call(engine, **step) for step in script()[:cut]]
        entries = engine.capture()  # between any two calls
        assert set(entries) == {"author", "sdk"}
        fresh = new_engine(Asker())
        assert restore(fresh, entries) is None
        rest = [call(fresh, **step) for step in script()[cut:]]
        assert done + rest == full, cut
        assert cast(Asker, fresh.component).state == (
            cast(Asker, reference.component).state
        )
    assert cast(Asker, reference.component).state.log == [
        "nag",
        ("one", "a"),
        ("other", "late"),
        ("two", "b"),
    ]


def test_a_pending_request_in_the_state_survives_a_snapshot() -> None:
    engine = make(Asker())
    call(engine, t=0, timers=(("go", 0),))
    entries = engine.capture()
    assert records(entries)["/pending/0"] == {
        "pointer": "/pending/0",
        "kind": "dataclass",
        "class": "awere_sdk._component:Pending",
    }
    assert part(entries)["value"]["pending"][1] == {
        "id": "inst-rq2",
        "port": "ask",
        "tag": "two",
    }
    fresh = new_engine(Asker())
    assert restore(fresh, entries) is None
    state = cast(Asker, fresh.component).state
    assert state.pending == [
        sdk.Pending("inst-rq1", "ask", "one"),
        sdk.Pending("inst-rq2", "ask", "two"),
    ]
    assert all(type(p) is sdk.Pending for p in state.pending)
    # The reply after the restore names the restored Pending.
    call(
        fresh,
        t=1,
        inputs=(item(port="reply_in", at=1, value="r1", reply_to="inst-rq1"),),
    )
    assert state.log == [("one", "r1")] and len(state.pending) == 1


def test_a_pending_completion_timer_survives_a_snapshot() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, "kept", after=3)

    engine = make(C())
    deferred = call(engine, inputs=(item(at=0),), bound=5)
    (step_id,) = timers_of(deferred)
    fresh = new_engine(C(), wake_on=False)
    assert restore(fresh, engine.capture(), t=5) is None
    fired = call(fresh, t=5, timers=((step_id, 30),), bound=None)
    assert outs(fired) == [("out", "kept")] and fired.t_end == 30


def test_restore_refusals_are_normal_answers() -> None:
    class C(Base):
        def restore(
            self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
        ) -> Any:
            raise sdk.Refuse("too old")

    entries = make(C()).capture()
    fresh = new_engine(C())
    assert restore(fresh, entries) == "too old"
    reason = restore(fresh, {"x": wire.SnapshotEntryJson(value=1)})
    assert reason is not None and "not made by this SDK" in reason


def test_a_state_must_be_of_the_state_format() -> None:
    with pytest.raises(sdk.AuthorError, match="the state at /x is a object"):
        make(Holds({"x": object()})).capture()


@dataclass
class Counter:
    seen: int
    names: list[str]


def test_the_state_is_captured_and_other_attributes_are_transient() -> None:
    """The SDK captures its own state and `self.state`; other attributes are rebuilt by
    initialize or restore."""

    class Cache:
        pass

    class C(Base):
        def initialize(self, ctx: sdk.Context, config: Config) -> Any:
            self.client = object()  # transient: never captured
            self.cache = Cache()
            return Counter(seen=0, names=["a"])

        def restore(
            self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
        ) -> Any:
            self.client = "rebuilt"
            return state

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            self.state.seen += 1

    first = make(C())
    call(first, inputs=(item(),))
    cast(Any, first.component).state.seen = 3
    entries = first.capture()
    assert set(entries) == {"author", "sdk"}
    assert part(entries) == {"records": [], "value": {"names": ["a"], "seen": 3}}
    assert part(entries, "sdk")["author"] == {
        "layout": "fields",
        "parts": {},
        "class": "test_engine:Counter",  # the class gives the fields' order
    }
    second = new_engine(C())
    assert restore(second, entries) is None
    restored: Any = second.component
    assert restored.state == Counter(seen=3, names=["a"])
    assert type(restored.state) is Counter
    assert restored.client == "rebuilt" and not hasattr(restored, "cache")


# Handles and inputs ---------------------------------------------------------------------------


def test_the_only_handles_are_the_sdk_ones() -> None:
    seen: dict[str, Any] = {}

    class C(Base):
        token = sdk.Credential(use="insecure_plaintext", scope="api.example.org")
        header = sdk.Credential(use="http_header", scope="api.example.org")
        files = sdk.Data(mount="data/files")
        fixed = sdk.Data(mount="/opt/fixed")

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            seen["scratch"] = ctx.scratch
            seen["workspace"] = dict(ctx.workspace)
            seen["mediator"] = hasattr(ctx, "mediator")
            seen["now"] = ctx.now
            seen["files"] = self.files.path
            seen["fixed"] = self.fixed.path

    engine = make(C(), scratch="/s", workspace={"data": "/w"}, t0=5)
    assert str(seen["scratch"]) == "/s" and str(seen["workspace"]["data"]) == "/w"
    assert seen["mediator"] is False and seen["now"] == Fraction(1, 2)
    assert seen["files"] == Path("/s/data/files")
    assert seen["fixed"] == Path("/opt/fixed")
    ctx = EngineContext(engine, now=0, handles=engine.handles, evidence=None)
    component = cast(C, engine.component)
    with pytest.raises(sdk.AuthorError, match="no credential need 'token' was granted"):
        ctx.insecure_credential(component.token)
    engine.credentials = {"token": "t", "header": "h"}
    assert ctx.insecure_credential(component.token) == "t"
    with pytest.raises(sdk.AuthorError, match="'header' is http_header"):
        ctx.insecure_credential(component.header)
    with pytest.raises(sdk.AuthorError, match="expected a BoundCredential"):
        ctx.insecure_credential(cast(Any, "token"))


def test_an_input_object_needs_a_host_that_holds_it() -> None:
    class C(Base):
        pic = sdk.In(Blob)

        @pic.handler
        def on_pic(self, ctx: sdk.Context, input: sdk.Input[sdk.Object]) -> None:
            pass

    reference = wire.ObjectReference(
        digest="sha256:" + "0" * 64, media_type="image/png", size=1
    )
    obj = wire.Input(
        effective=0,
        sender="p",
        id="i",
        object_pointers=("",),
        port="pic",
        stamp=0,
        value=dataclasses.asdict(reference),
    )
    with pytest.raises(sdk.AuthorError, match="not held by the host"):
        call(make(C()), inputs=(obj,))


class Pictures(Holds):
    """Object ports: one object (`pic`), objects at several depths (`gallery`, and
    `seen` in)."""

    pic = sdk.Out(Blob)
    gallery = sdk.Out(Gallery)
    seen = sdk.In(Gallery)

    def __init__(self, emit: Any = None, state: object = None) -> None:
        super().__init__(state)
        self.emit = emit
        self.received: list[Gallery] = []

    def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        self.emit(self, ctx, input)

    @seen.handler
    def on_seen(self, ctx: sdk.Context, input: sdk.Input[Gallery]) -> None:
        self.received.append(input.value)


def test_objects_anywhere_in_an_emitted_value_are_listed_by_pointer() -> None:
    """`sdk.Object`s at any depth become their references in the value, listed in
    `objects` with their JSON pointers in pointer order (S5 5.7.2)."""
    png, gif = sdk.Object(b"png-bytes", "image/png"), sdk.Object(b"gif", "image/gif")

    def emit(self: Pictures, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        ctx.emit(
            self.gallery,
            Gallery(
                parts=[Part(text="hi"), Part(image=png)], named={"a/b": {"~": gif}}
            ),
        )
        ctx.emit(self.pic, png)

    backend = MemoryObjectBackend()
    engine = make(Pictures(emit), objects=backend)
    nested, whole = call(engine, inputs=(item(),)).outputs
    png_ref = {"digest": png.digest, "media_type": "image/png", "size": 9}
    gif_ref = {"digest": gif.digest, "media_type": "image/gif", "size": 3}
    assert nested.port == "gallery" and nested.value == {
        "parts": [{"text": "hi"}, {"image": png_ref}],
        "named": {"a/b": {"~": gif_ref}},
    }
    assert list(nested.object_pointers) == ["/named/a~1b/~0", "/parts/1/image"]
    assert [
        (at, ref.digest)
        for at, ref in listed_objects(nested.value, nested.object_pointers)
    ] == [("/named/a~1b/~0", gif.digest), ("/parts/1/image", png.digest)]
    assert whole.port == "pic"
    assert whole.value == png_ref and list(whole.object_pointers) == [""]
    assert all(
        backend.has(ref)
        for _, ref in listed_objects(nested.value, nested.object_pointers)
    )


def test_an_object_of_another_media_type_than_the_schemas_is_refused() -> None:
    def emit(self: Pictures, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        ctx.emit(self.pic, sdk.Object(b"x", "text/html"))

    engine = make(Pictures(emit), objects=MemoryObjectBackend())
    with pytest.raises(sdk.SchemaError, match="port 'pic'"):
        call(engine, inputs=(item(),))


@dataclass
class Big:
    blob: str
    n: int = 0


def test_the_objects_of_earlier_calls_are_released_but_the_last_snapshots_stay() -> (
    None
):
    """A host serves what it referenced until its next lifecycle call (S5 5.10.2):
    release then frees the output and input objects, so that memory does not grow
    with the bytes a stream carried; the binary entries of captures stay."""

    def emit(self: Pictures, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        ctx.emit(self.pic, sdk.Object(b"frame-" + input.id.encode(), "image/png"))

    backend = MemoryObjectBackend()
    engine = make(Pictures(emit, Big(blob="x" * (2 << 20))), objects=backend)
    result = call(engine, inputs=(item(value={"n": 1}),))
    (output,) = result.outputs
    ((_, frame),) = listed_objects(output.value, output.object_pointers)
    assert backend.has(frame)
    kept_entries = engine.capture()
    state = kept_entries[_part_key("blob")]
    assert isinstance(state, wire.SnapshotEntryBinary) and backend.has(state.object)
    kept = engine.release_objects()
    assert not backend.has(frame)
    assert backend.has(state.object) and state.object.digest in kept
    assert set(backend.objects) == kept


def test_a_release_keeps_what_it_is_told_to_and_reports_only_what_is_held() -> None:
    """A digest in `keep` that the host does not hold stays out of the answer: the
    answer becomes the exchange's record of what is held, and an object wrongly
    recorded is never fetched."""
    backend = MemoryObjectBackend()
    engine = make(Pictures(), objects=backend)
    needed = backend.add(b"needed")
    backend.add(b"earlier")
    absent = "sha256:" + "0" * 64
    assert engine.release_objects({needed.digest, absent}) == {needed.digest}
    assert set(backend.objects) == {needed.digest}


def test_a_received_value_gets_its_objects_back_at_their_pointers() -> None:
    backend = MemoryObjectBackend()
    engine = make(Pictures(), objects=backend)
    reference = backend.add(b"held-bytes", "image/png")
    ref = dataclasses.asdict(reference)
    looks_alike = dict(ref)
    value = {"parts": [{"image": ref}], "note": looks_alike}
    call(
        engine,
        inputs=(
            dataclasses.replace(
                item(port="seen", value=value),
                object_pointers=("/parts/0/image",),
            ),
        ),
    )
    assert cast(Pictures, engine.component).received == [
        Gallery(
            parts=[Part(image=sdk.Object(b"held-bytes", "image/png"))],
            note=looks_alike,  # not listed: exact data, never an object
        )
    ]


def test_a_delayed_output_keeps_its_nested_objects_across_a_snapshot() -> None:
    png = sdk.Object(b"delayed", "image/png")

    def emit(self: Pictures, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        ctx.emit(self.gallery, Gallery(parts=[Part(image=png, text="n")]), after=1)

    backend = MemoryObjectBackend()
    engine = make(Pictures(emit), objects=backend)
    first = call(engine, inputs=(item(),), bound=0)
    assert first.outputs == ()
    entries = engine.capture()
    held = MemoryObjectBackend()
    held.objects.update(backend.objects)  # the host fetches the entries first
    restored = new_engine(Pictures(emit), objects=held)
    assert restore(restored, entries) is None
    (step,) = timers_of(first)
    (output,) = call(restored, t=R, timers=((step, R),)).outputs
    assert output.value == {
        "parts": [
            {
                "image": {"digest": png.digest, "media_type": "image/png", "size": 7},
                "text": "n",
            }
        ]
    }
    assert list(output.object_pointers) == ["/parts/0/image"]


def test_evidence_may_hold_objects() -> None:
    sent: list[tuple[object, object]] = []
    page = sdk.Object(b"page", "text/plain")

    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.evidence({"pages": [page]})

    engine = make(C(), objects=MemoryObjectBackend())
    engine.advance(
        wire.AdvanceBody(bound=wire.BoundNone(), execution="e", inputs=(item(),), t=0),
        evidence=lambda record, objects: sent.append((record, objects)),
    )
    ((record, objects),) = sent
    assert record == {
        "pages": [{"digest": page.digest, "media_type": "text/plain", "size": 4}]
    }
    assert list(cast(Any, objects)) == ["/pages/0"]
    assert [
        (at, ref.digest) for at, ref in listed_objects(record, cast(Any, objects))
    ] == [("/pages/0", page.digest)]


def test_a_value_that_is_not_plain_data_is_refused() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, cast(Any, {"bad": {1, 2}}))

    with pytest.raises(sdk.SchemaError, match="port 'out'.*at /bad"):
        call(make(C(), objects=MemoryObjectBackend()), inputs=(item(),))

    class Evidence(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.evidence(cast(Any, {"image": sdk.Object(b"x"), "bad": {1, 2}}))

    engine = make(Evidence(), objects=MemoryObjectBackend())
    with pytest.raises(sdk.AuthorError, match="portable"):
        engine.advance(
            wire.AdvanceBody(
                bound=wire.BoundNone(), execution="e", inputs=(item(),), t=0
            ),
            evidence=lambda record, objects: None,
        )


def test_an_input_that_does_not_conform_to_its_port_schema_is_refused() -> None:
    engine = make(Pictures(), objects=MemoryObjectBackend())
    with pytest.raises(sdk.SchemaError):
        call(engine, inputs=(item(port="seen", value={"parts": 3}),))


def test_evidence_goes_through_the_sink_and_only_during_advance() -> None:
    sent: list[object] = []

    class C(Base):
        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            with pytest.raises(sdk.AuthorError):
                ctx.evidence({"x": 1})

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.evidence({"seen": input.id})

    engine = make(C())
    engine.advance(
        wire.AdvanceBody(
            bound=wire.BoundNone(), execution="e", inputs=(item(at=0),), t=0
        ),
        evidence=lambda record, objects: sent.append(record),
    )
    assert sent == [{"seen": "i1"}]


# Credentials are never persisted (S5 5.9) -----------------------------------------------------


@dataclass
class TokenState:
    token: str
    count: int


def test_a_snapshot_refuses_a_state_field_that_holds_a_credential() -> None:
    class C(Base):
        api = sdk.Credential(use="insecure_plaintext", scope="api.example.org")

        def initialize(self, ctx: sdk.Context, config: Config) -> TokenState:
            self.header = "Bearer " + ctx.insecure_credential(self.api)  # transient
            return TokenState(token=self.header, count=0)

    engine = make(C(), credentials={"api": "s3cr3t-value"})
    with pytest.raises(sdk.AuthorError, match="state field 'token'") as refused:
        engine.capture()
    assert "s3cr3t-value" not in str(refused.value)
    # The transient attribute that holds it is not captured.
    cast(Any, engine.component).state.token = "none"
    engine.capture()


def test_the_state_evidence_and_outputs_refuse_a_credential() -> None:
    class C(Holds):
        api = sdk.Credential(use="insecure_plaintext", scope="api.example.org")

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            if input.value == "evidence":
                ctx.evidence({"leak": ctx.insecure_credential(self.api)})
            else:
                ctx.emit(self.out, {"leak": ctx.insecure_credential(self.api)})

    engine = make(
        C({"keys": ["x", {"nested": "has s3cr3t-value inside"}]}),
        credentials={"api": "s3cr3t-value"},
    )
    with pytest.raises(sdk.AuthorError, match=r"the state at \['keys'\]\[1\]"):
        engine.capture()
    with pytest.raises(sdk.AuthorError, match="evidence record"):
        engine.advance(
            wire.AdvanceBody(
                bound=wire.BoundNone(),
                execution="e1",
                inputs=(item(value="evidence"),),
                t=0,
            ),
            evidence=lambda record, objects: None,
        )
    with pytest.raises(sdk.AuthorError, match="output on 'out'"):
        engine.advance(
            wire.AdvanceBody(
                bound=wire.BoundNone(), execution="e2", inputs=(item(value="out"),), t=0
            ),
            evidence=lambda record, objects: None,
        )


@pytest.mark.parametrize("asynchronous", [False, True])
def test_a_request_tag_that_holds_a_credential_is_refused_at_request(
    asynchronous,
) -> None:
    class C(Base):
        ask = sdk.Request(AnyValue, AnyValue, reply_port="reply_in")

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.request(self.ask, "q", tag=input.value)

        @ask.handler
        def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
            pass

    class Task(C):
        async def on_in(self, ctx, input):
            ctx.request(self.ask, "q", tag=input.value)

    engine = make(Task() if asynchronous else C(), credentials={"api": "s3cr3t-value"})
    before = engine.state.next_request
    with pytest.raises(sdk.AuthorError, match="request tag") as refused:
        call(engine, inputs=(item(value="tag s3cr3t-value"),))
    assert engine.state.next_request == before and not engine.state.requests
    assert "s3cr3t-value" not in str(refused.value)


def test_credential_guards_never_repeat_values_in_error_locations() -> None:
    value = "map-key-credential-canary"

    class C(Base):
        api = sdk.Credential(
            use="insecure_plaintext", scope="api.example.org", name=value
        )

    engine = make(C(), credentials={"other": value})
    for record, location in (({value: "x"}, "snapshot"), ({"x": value}, value)):
        with pytest.raises(sdk.AuthorError) as raised:
            engine.refuse_credentials(record, location)
        assert value not in str(raised.value)
        assert "<redacted>" in str(raised.value)
    with pytest.raises(sdk.AuthorError, match="no credential need") as raised:
        EngineContext(
            engine, now=0, handles=engine.handles, evidence=None
        ).insecure_credential(cast(C, engine.component).api)
    assert value not in str(raised.value)


def test_the_engine_context_provides_every_member_of_the_public_context() -> None:
    handles = {"workspace"}  # an instance attribute of the engine's context
    declared = {name for name in vars(sdk.Context) if not name.startswith("_")}
    assert (
        declared
        >= {
            "emit",
            "request",
            "reply",
            "end",
            "set_timer",
            "cancel_timer",
            "wake_on_replies",
            "wake_on_timers",
            "wake_on_any",
            "evidence",
            "insecure_credential",
            "now",
            "instance",
            "scratch",
        }
        | handles
    )
    assert declared - handles <= set(dir(EngineContext))


def test_the_context_names_the_instance_from_initialize_and_restore_on() -> None:
    """Input 19: `ctx.instance` is the instance id of the bootstrap, read-only."""
    seen: list[tuple[str, str]] = []

    class C(Base):
        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            seen.append(("initialize", ctx.instance))

        def restore(
            self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
        ) -> Any:
            seen.append(("restore", ctx.instance))
            return state

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            seen.append(("call", ctx.instance))
            with pytest.raises(AttributeError):
                cast(Any, ctx).instance = "other"

    engine = make(C())
    call(engine, inputs=(item(),))
    restored = new_engine(C(), instance="agents-1")
    assert restore(restored, engine.capture()) is None
    call(restored, inputs=(item(),))
    assert seen == [
        ("initialize", "inst"),
        ("call", "inst"),
        ("restore", "agents-1"),
        ("call", "agents-1"),
    ]


def test_bytes_are_refused_as_an_output_value_on_a_json_port() -> None:
    class C(Base):
        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.out, cast(Any, b"raw"))

    with pytest.raises(sdk.SchemaError, match="bytes is not a portable value"):
        call(make(C()), inputs=(item(at=0),), bound=11)


@dataclass
class NameState:
    name: str


def test_a_changed_configuration_is_never_silently_dropped_on_restore() -> None:
    """The default restore refuses a configuration that differs from the one
    the snapshot was taken under (a derive's set_config); an override applies it."""

    class Default(Base):
        def initialize(self, ctx: sdk.Context, config: Config) -> NameState:
            return NameState(config.name)

    class Applies(Default):
        def restore(
            self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
        ) -> NameState:
            assert previous == Config() and state == NameState("ada")
            return NameState(config.name)

    entries = make(Default()).capture()
    reason = restore(new_engine(Default()), entries, config={"name": "bob"})
    assert reason is not None and "override restore(ctx, config, state" in reason
    same = new_engine(Default())
    assert restore(same, entries, config={"name": "ada"}) is None  # an equal config
    assert cast(Any, same.component).state == NameState("ada")
    applied = new_engine(Applies())
    assert restore(applied, entries, config={"name": "bob"}) is None
    assert cast(Any, applied.component).state == NameState("bob")
    # The configuration it was restored with is the one its next snapshot names.
    assert restore(new_engine(Default()), applied.capture()) is not None
    again = new_engine(Default())
    assert restore(again, applied.capture(), config={"name": "bob"}) is None
    # A configuration that its schema refuses is an author error.
    with pytest.raises(sdk.SchemaError):
        restore(new_engine(Default()), entries, config={"name": 1})


def test_a_component_without_a_configuration_schema_cannot_start() -> None:
    class Untyped(sdk.Component):  # type: ignore[type-arg]
        def initialize(self, ctx: sdk.Context, config: Any) -> None:
            return None

    with pytest.raises(sdk.AuthorError, match="no configuration schema"):
        make(Untyped())


def test_a_large_state_is_a_byte_entry_through_the_object_exchange() -> None:
    """State beyond one frame is not inline; it restores from the object."""
    objects = MemoryObjectBackend()
    first = make(Holds(Big(blob="x" * (3 << 20))), objects=objects)
    entries = first.capture()
    author = entries[_part_key("blob")]
    assert isinstance(author, wire.SnapshotEntryBinary)
    assert isinstance(entries["sdk"], wire.SnapshotEntryJson)
    assert part(entries) == {"records": [], "value": {"n": 0}}
    assert author.object.size > 3 << 20 and objects.has(author.object)
    # The entry id of an unchanged state is stable (the baseline can match it).
    assert entry_id(first.capture()[_part_key("blob")]) == entry_id(author)
    second = new_engine(Holds(), objects=objects)
    assert restore(second, entries) is None
    assert cast(Any, second.component).state == Big(blob="x" * (3 << 20), n=0)


@dataclass
class TwoTexts:
    fixed: str
    blob: str
    n: int = 0


def test_old_byte_entries_of_a_state_are_freed() -> None:
    objects = MemoryObjectBackend()
    engine = make(Holds(TwoTexts("y" * (2 << 20), "x" * (2 << 20))), objects=objects)
    state = cast(Any, engine.component).state
    for n in range(5):
        state.n = n
        state.blob = "x" * (2 << 20) + str(n)
        engine.capture()
    # The part that never changes once, the latest capture's blob and the one before.
    assert len(objects.objects) == 3


@dataclass
class BigState:
    n: int
    fixed: str
    table: dict[str, Any]
    little: dict[str, list[int]]


def _big_state_engine(objects: MemoryObjectBackend | None = None) -> Engine:
    return make(
        Holds(
            BigState(
                n=0,
                fixed="y" * (2 << 20),
                table={f"k{i}": {"i": i, "tag": [i, "t"]} for i in range(5000)},
                little={"a": [1, 2]},
            )
        ),
        objects=objects,
    )


def test_the_author_state_is_several_entries_and_an_unchanged_part_keeps_its_id() -> (
    None
):
    engine = _big_state_engine(MemoryObjectBackend())
    first = engine.capture()
    state: Any = cast(Any, engine.component).state
    # The small fields are the entry `author`; the text and the buckets of the
    # map are entries of their own.
    assert part(first) == {"records": [], "value": {"little": {"a": [1, 2]}, "n": 0}}
    assert isinstance(first[_part_key("fixed")], wire.SnapshotEntryBinary)
    buckets = sorted(k for k in first if k.startswith(_part_key("table") + "/"))
    assert len(buckets) == 4  # 5000 keys at about 1,024 per entry, a power of two
    state.n = 1
    state.table["k7"] = {"i": -7}
    second = engine.capture()
    changed = sorted(k for k in second if entry_id(second[k]) != entry_id(first[k]))
    assert changed == sorted(
        ["author", f"{_part_key('table')}/{zlib.crc32(b'k7') % 4}"]
    )


def test_an_unchanged_large_text_is_not_serialized_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    engine = _big_state_engine(MemoryObjectBackend())
    engine.capture()
    plain = _capture._plain
    seen: list[str] = []

    def spy(value: object, what: str = "") -> bytes:
        seen.append(what)
        return plain(value, what)

    monkeypatch.setattr(_capture, "_plain", spy)
    cast(Any, engine.component).state.n = 1
    engine.capture()
    assert not any("'fixed'" in what for what in seen)
    assert any("'table'" in what for what in seen)  # the buckets are serialized


def test_a_split_state_restores_exactly() -> None:
    objects = MemoryObjectBackend()
    engine = _big_state_engine(objects)
    original: Any = cast(Any, engine.component).state
    original.table["k9"] = {"i": 9, "more": {"z": 1, "a": 2}}
    entries = engine.capture()
    fresh = new_engine(Holds(), objects=objects)
    assert restore(fresh, entries) is None
    restored: Any = cast(Any, fresh.component).state
    assert type(restored) is BigState and restored == original
    # Keys come back in the captured order (the split map records it).
    assert list(restored.table) == list(original.table)
    assert list(restored.table) != sorted(original.table)
    assert list(restored.table["k9"]["more"]) == ["z", "a"]
    # A second capture of the restored component equals the first.
    again = fresh.capture()
    assert {k: entry_id(e) for k, e in again.items()} == {
        k: entry_id(e) for k, e in entries.items()
    }


def test_a_state_that_is_not_a_dataclass_stays_one_entry() -> None:
    first = make(Holds([1, 2, {"a": 3}]))
    entries = first.capture()
    assert set(entries) == {"author", "sdk"}
    assert part(entries) == {"records": [], "value": [1, 2, {"a": 3}]}
    assert part(entries, "sdk")["author"] == {"layout": "value"}
    second = new_engine(Holds())
    assert restore(second, entries) is None
    assert cast(Any, second.component).state == [1, 2, {"a": 3}]
    # A state of None is the default.
    assert part(make(Base()).capture()) == {"records": [], "value": None}


def test_a_snapshot_with_a_missing_part_or_another_state_version_is_refused() -> None:
    engine = _big_state_engine(MemoryObjectBackend())
    entries = engine.capture()
    fresh = new_engine(Holds(), objects=MemoryObjectBackend())
    without = {k: e for k, e in entries.items() if k != _part_key("fixed")}
    assert "unreadable" in str(restore(fresh, without))
    document = cast(dict[str, Any], part(entries, "sdk"))
    assert document["format"] == "awere.sdk-state" and document["version"] == 1
    for changed in (
        {"format": "foreign.state"},
        {"version": 0},
        {"version": 2},
        {"version": 99},
        {"version": True},
        {"version": "1"},
    ):
        other = dict(entries)
        other["sdk"] = wire.SnapshotEntryJson(value={**document, **changed})
        reason = str(restore(fresh, other))
        assert "unreadable" in reason, changed
        if "version" in changed:
            assert "rerun" in reason, changed
    older = dict(entries)
    older["sdk"] = wire.SnapshotEntryJson(value={"format": "awere.sdk-state"})
    assert "unreadable" in str(restore(fresh, older))
    assert "not made by this SDK" in str(restore(fresh, {"x": entries["sdk"]}))


def test_current_sdk_state_requires_a_configuration_schema_member() -> None:

    class Seen(Holds):
        def restore(
            self,
            ctx: sdk.Context,
            config: Config,
            state: Any,
            *,
            previous: Config | None,
        ) -> Any:
            self.previous = previous
            return state

    entries = make(Holds(NameState("ada")), config={"name": "bob"}).capture()
    document = cast(dict[str, Any], part(entries, "sdk"))
    assert document["config_schema"] == {"id": "t.config", "version": "1.0"}
    current = new_engine(Seen())
    assert restore(current, entries, config={"name": "bob"}) is None
    assert cast(Any, current.component).previous == Config(name="bob")
    missing_schema = dict(entries)
    missing_schema["sdk"] = wire.SnapshotEntryJson(
        value={k: v for k, v in document.items() if k != "config_schema"}
    )
    refusal = restore(new_engine(Seen()), missing_schema, config={"name": "bob"})
    assert "unreadable" in str(refusal) and "config_schema" in str(refusal)
    null_schema = dict(entries)
    null_schema["sdk"] = wire.SnapshotEntryJson(
        value={**document, "config_schema": None}
    )
    fresh = new_engine(Seen())
    assert restore(fresh, null_schema, config={"name": "bob"}) is None
    assert cast(Any, fresh.component).previous == Config(name="bob")
    assert cast(Any, fresh.component).state == NameState("ada")


def test_a_snapshot_whose_state_class_does_not_fit_is_refused() -> None:
    entries = make(Holds(NameState("ada"))).capture()
    document = cast(dict[str, Any], part(entries, "sdk"))
    for name, refusal in (
        ("test_engine:Counter", "state_field_unknown"),
        ("test_engine:Gone", "keep the old name bound"),
        ("nowhere:NameState", "keep the old name bound"),
    ):
        forged = dict(entries)
        forged["sdk"] = wire.SnapshotEntryJson(
            value={**document, "author": {**document["author"], "class": name}}
        )
        reason = restore(new_engine(Holds()), forged)
        assert reason is not None and refusal in reason and name in reason


def test_the_host_offers_no_minor_beyond_the_sdks_own() -> None:
    """A manifest that allows 1.3 does not make the host offer 1.3."""
    from awere_sdk._load import Loaded
    from awere_sdk._protocol.constants import SUPPORTED_MINOR_MAX
    from awere_sdk.host import profile_for

    manifest: dict[str, Any] = {
        "protocol": {
            "versions": {"1": {"minor_min": 0, "minor_max": 3}},
            "features": ["wake_on"],
        }
    }
    profile = profile_for(Loaded(Base(), manifest, Path(".")), sdk_bootstrap("pilot"))
    assert SUPPORTED_MINOR_MAX == 0
    assert profile.versions == {1: (0, SUPPORTED_MINOR_MAX)}


def test_splitting_an_object_does_not_keep_it_until_cyclic_gc() -> None:
    import gc
    import weakref

    from awere_sdk._values import split_objects

    was_enabled = gc.isenabled()
    gc.disable()
    try:
        payload = sdk.Object(b"payload")
        reference = weakref.ref(payload)
        split_objects({"blob": payload}, "the value")
        del payload
        assert reference() is None
    finally:
        if was_enabled:
            gc.enable()


def test_the_host_takes_every_object_the_protocol_allows() -> None:
    """The host keeps objects as files, so it takes objects up to the
    protocol's 512 GiB, not the in-memory default of 1 GiB."""
    from awere_sdk._load import Loaded
    from awere_sdk._protocol.constants import MAX_OBJECT_BYTES
    from awere_sdk.host import profile_for

    loaded = Loaded(Base(), {}, Path("."))
    assert profile_for(loaded, sdk_bootstrap()).max_object_size == MAX_OBJECT_BYTES
    assert MAX_OBJECT_BYTES == 512 << 30


@dataclass
class Wide:
    tiny: dict[str, int]
    wide: dict[str, str]


def test_only_small_parts_are_inline_and_together_within_one_frame() -> None:
    objects = MemoryObjectBackend()
    engine = make(
        Holds(
            Wide(
                tiny={f"k{i}": i for i in range(2100)},  # two buckets of 10 KiB
                wide={f"k{i:06d}": "v" * 200 for i in range(60_000)},
            )
        ),
        objects=objects,
    )
    entries = engine.capture()
    parts = {k: e for k, e in entries.items() if k not in ("author", "sdk")}
    inline = [e for e in parts.values() if isinstance(e, wire.SnapshotEntryJson)]
    assert len(inline) == 2 and len(parts) > 60
    sizes = [len(canonical_bytes(e.value)) for e in inline]
    assert max(sizes) <= INLINE_PART_BYTES and sum(sizes) <= INLINE_PARTS_BYTES
    assert all(
        isinstance(e, wire.SnapshotEntryBinary)
        for e in parts.values()
        if e not in inline
    )
    fresh = new_engine(Holds(), objects=objects)
    assert restore(fresh, entries) is None
    assert cast(Any, fresh.component).state == cast(Any, engine.component).state


# sdk.Object in the state (records say where their bytes are) ---------------------------


@dataclass
class HolderState:
    """Objects in a map, a list in a map and a key with `/`."""

    n: int
    files: dict[str, sdk.Object]
    gallery: dict[str, list[Any]]
    twin: sdk.Object


def holder_state() -> HolderState:
    return HolderState(
        n=0,
        files={
            "a.txt": sdk.Object(b"hello" * 100),
            "b/c~d": sdk.Object(b"png", "image/png"),
        },
        gallery={"list": [1, sdk.Object(b"deep", "text/x-deep"), "x"]},
        twin=sdk.Object(b"hello" * 100),
    )


def _holder(objects: MemoryObjectBackend | None) -> Engine:
    return make(Holds(holder_state()), objects=objects)


def test_a_held_object_is_hashed_once_while_it_is_the_same_instance() -> None:
    engine = _holder(MemoryObjectBackend())
    first = engine.capture()
    seen = dict(engine.capture_memory.digests)
    assert len(seen) == 4  # every held object was hashed
    again = engine.capture()
    assert records(again) == records(first)
    assert {k: v[1] for k, v in engine.capture_memory.digests.items()} == {
        k: v[1] for k, v in seen.items()
    }
    # The digests of the same instances are the ones remembered, not new hashes.
    assert all(engine.capture_memory.digests[k][0] is v[0] for k, v in seen.items())
    cast(Any, engine.component).state.files["a.txt"] = sdk.Object(b"changed")
    third = engine.capture()
    assert records(third)["/files/a.txt"] != records(first)["/files/a.txt"]


def test_small_objects_are_packed_into_group_entries_located_by_records() -> None:
    engine = _holder(MemoryObjectBackend())
    entries = engine.capture()
    found = records(entries)
    assert sorted(found) == [
        "/files/a.txt",
        "/files/b~1c~0d",
        "/gallery/list/1",
        "/twin",
    ]
    assert all(r["kind"] == "object" for r in found.values())
    assert found["/files/b~1c~0d"]["media_type"] == "image/png"
    # The plain value has no trace of them but null.
    assert part(entries)["value"] == {
        "files": {"a.txt": None, "b/c~d": None},
        "gallery": {"list": [1, None, "x"]},
        "n": 0,
        "twin": None,
    }
    groups = [k for k in entries if k.startswith("blobs/")]
    assert groups and all(r["entry"] in groups for r in found.values())
    assert set(entries) == {"author", "sdk", *groups}


def test_objects_in_the_state_restore_where_they_were() -> None:
    objects = MemoryObjectBackend()
    original = _holder(objects)
    entries = original.capture()
    fresh = new_engine(Holds(), objects=objects)
    assert restore(fresh, entries) is None
    restored: Any = cast(Any, fresh.component).state
    assert restored == holder_state()
    assert restored.files["b/c~d"] == sdk.Object(b"png", "image/png")
    assert restored.gallery == {"list": [1, sdk.Object(b"deep", "text/x-deep"), "x"]}
    assert restored.twin == sdk.Object(b"hello" * 100)
    again = fresh.capture()
    assert {k: entry_id(e) for k, e in again.items()} == {
        k: entry_id(e) for k, e in entries.items()
    }


def test_an_unchanged_state_is_the_same_entries_and_a_changed_object_alone_differs() -> (
    None
):
    engine = _holder(MemoryObjectBackend())
    first = engine.capture()
    same = engine.capture()
    assert {k: entry_id(e) for k, e in same.items()} == {
        k: entry_id(e) for k, e in first.items()
    }
    state: Any = cast(Any, engine.component).state
    state.n = 1
    state.files["a.txt"] = sdk.Object(b"changed")
    second = engine.capture()
    changed = sorted(k for k in second if entry_id(second[k]) != entry_id(first[k]))
    groups = {r["entry"] for r in records(second).values()}
    # The author entry (n changed) and the group that holds the replaced object; the
    # host sends `unchanged` for every other entry.
    assert changed == sorted(["author", records(second)["/files/a.txt"]["entry"]])
    assert len(groups) >= 1


def test_the_objects_of_the_last_two_captures_are_kept_and_older_freed() -> None:
    objects = MemoryObjectBackend()
    engine = _holder(objects)
    state: Any = cast(Any, engine.component).state
    held_by_capture = []
    for n in range(4):
        state.files["a.txt"] = sdk.Object(b"v%d" % n)
        entries = engine.capture()
        held_by_capture.append(
            {
                e.object.digest
                for e in entries.values()
                if isinstance(e, wire.SnapshotEntryBinary)
            }
        )
    held = set(objects.objects)
    assert held == held_by_capture[3] | held_by_capture[2]
    assert not (held_by_capture[0] - held_by_capture[3] - held_by_capture[2]) & held


def test_a_state_with_objects_round_trips_and_restore_sees_the_new_config() -> None:
    seen: list[object] = []

    class Hooked(Holds):
        def restore(
            self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
        ) -> Any:
            seen.append((config, previous))
            return state

    one = sdk.Object(b"one")
    objects = MemoryObjectBackend()
    first = make(
        Hooked({"items": [one, sdk.Object(b"two", "text/plain")], "k": [{"o": one}]}),
        objects=objects,
    )
    entries = first.capture()
    assert sorted(records(entries)) == ["/items/0", "/items/1", "/k/0/o"]
    second = new_engine(Hooked(), objects=objects)
    # A new configuration (a derive's set_config) reaches the overridden restore.
    assert restore(second, entries, config={"name": "bob"}) is None
    assert cast(Any, second.component).state == {
        "items": [sdk.Object(b"one"), sdk.Object(b"two", "text/plain")],
        "k": [{"o": sdk.Object(b"one")}],
    }
    assert seen == [(Config(name="bob"), Config())]


def test_a_state_that_is_one_object_round_trips() -> None:
    objects = MemoryObjectBackend()
    first = make(Holds(sdk.Object(b"all of it", "text/plain")), objects=objects)
    entries = first.capture()
    assert part(entries)["value"] is None
    assert list(records(entries)) == [""]
    second = new_engine(Holds(), objects=objects)
    assert restore(second, entries) is None
    assert cast(Any, second.component).state == sdk.Object(b"all of it", "text/plain")


def test_an_empty_object_in_the_state_round_trips() -> None:
    objects = MemoryObjectBackend()
    engine = _holder(objects)
    cast(Any, engine.component).state.files["empty"] = sdk.Object(b"", "text/plain")
    entries = engine.capture()
    fresh = new_engine(Holds(), objects=objects)
    assert restore(fresh, entries) is None
    restored = cast(Any, fresh.component).state
    assert restored.files["empty"] == sdk.Object(b"", "text/plain")


@dataclass
class Mixed:
    files: dict[str, Any]


def test_a_state_with_other_values_is_still_refused_and_a_host_without_objects_says_so() -> (
    None
):
    engine = make(
        Holds(Mixed({"a": sdk.Object(b"x"), "bad": complex(1, 2)})),
        objects=MemoryObjectBackend(),
    )
    with pytest.raises(
        sdk.AuthorError, match="state field 'files' at /bad is a complex"
    ):
        engine.capture()
    bare = _holder(None)
    with pytest.raises(sdk.AuthorError, match="serves no objects"):
        bare.capture()


def test_a_missing_object_entry_makes_the_snapshot_unreadable() -> None:
    objects = MemoryObjectBackend()
    entries = _holder(objects).capture()
    name = records(entries)["/twin"]["entry"]
    without = {k: e for k, e in entries.items() if k != name}
    assert "unreadable" in str(restore(new_engine(Holds(), objects=objects), without))
    inline = dict(entries)
    inline[name] = wire.SnapshotEntryJson(value="x")
    assert "unreadable" in str(restore(new_engine(Holds(), objects=objects), inline))


@pytest.mark.parametrize("target", ["outcome", "reason", "timer"])
def test_end_and_timer_fields_refuse_credential_literals(target: str) -> None:
    canary = "journal-credential-canary"

    class C(Base):
        t = sdk.Timer()

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            if target == "timer":
                ctx.set_timer(self.t, key=canary, after=1)
            else:
                ctx.end(
                    canary if target == "outcome" else "done",
                    canary if target == "reason" else "finished",
                )

        @t.handler
        def on_t(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            pass

    engine = make(C(), credentials={"api": canary})
    with pytest.raises(sdk.AuthorError, match="credential") as refused:
        call(engine, inputs=(item(),))
    assert canary not in str(refused.value)


def test_initialize_timer_names_refuse_credential_literals() -> None:
    canary = "initialize-timer-credential-canary"

    class C(Base):
        t = sdk.Timer()

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            ctx.set_timer(self.t, key=canary, after=1)

        @t.handler
        def on_t(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
            pass

    with pytest.raises(sdk.AuthorError, match="credential"):
        make(C(), credentials={"api": canary})


def test_a_deferred_operation_with_a_credential_is_refused_when_queued() -> None:
    """A deferred output, request, reply, end or object is checked when it is
    queued, so a credential never reaches a snapshot; a request's
    tag is the SDK's state, refused at capture (the test below)."""

    class C(Holds):
        api = sdk.Credential(use="insecure_plaintext", scope="api.example.org")
        ask = sdk.Request(AnyValue, AnyValue)
        blobs = sdk.Out(Blob)

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            secret = ctx.insecure_credential(self.api)
            match input.value:
                case "output":
                    ctx.emit(self.out, {"leak": secret}, after=100)
                case "object":
                    ctx.emit(self.blobs, sdk.Object(secret.encode()), after=100)
                case "request":
                    ctx.request(self.ask, [secret], after=100)
                case "end":
                    ctx.end("done", "because " + secret, after=100)

        @ask.handler
        def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
            pass

        serve = sdk.Serve(AnyValue, AnyValue)

        @serve.handler
        def on_request(
            self, ctx: sdk.Context, request: sdk.Requested[Any, Any]
        ) -> None:
            ctx.reply(request, ctx.insecure_credential(self.api), after=100)

    for what, message in (
        ("output", "output on 'out'"),
        ("object", "output on 'blobs'"),
        ("request", "output on 'ask'"),
        ("end", "end.reason"),
        ("reply", "output on 'serve_reply'"),
    ):
        engine = make(C(), credentials={"api": "s3cr3t-value"})
        port = "serve" if what == "reply" else "in"
        with pytest.raises(sdk.AuthorError, match=message) as refused:
            call(engine, inputs=(item(port=port, value=what),))
        assert "s3cr3t-value" not in str(refused.value)
        assert engine.state.steps == {}
        engine.capture()


def test_a_port_value_keeps_the_pointer_of_its_fault() -> None:
    """The port's name is added to the message; `SchemaError.pointer` stays."""
    numbers = sdk.alias("t.numbers", "1.0", list[int])

    class C(Holds):
        many = sdk.Out(numbers)

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.many, [1, "two"])  # type: ignore[list-item]

    engine = make(C())
    with pytest.raises(sdk.SchemaError, match="the value for port 'many'") as error:
        call(engine, inputs=(item(),))
    assert error.value.pointer == "/1"


@pytest.mark.parametrize("mixin_first", [True, False])
def test_mixin_helpers_follow_python_lookup(mixin_first: bool) -> None:
    """A mixin may define ordinary attributes named ports or timer."""

    class Ports:
        ports = [{"name": "in"}]

    class Timers:
        def timer(self, ctx: Any, event: Any) -> None:
            pass

    for mixin, name in ((Ports, "ports"), (Timers, "timer")):
        bases = (mixin, Base) if mixin_first else (Base, mixin)
        component = type("M", bases, {})
        assert getattr(component, name) is getattr(mixin, name)


# A typed snapshot() ---------------------------------------------


@dataclass
class Derived:
    """A state that the component computes at a capture."""

    lines: list[str]


class Projecting(sdk.Component[Config, Derived]):
    """Keeps its lines outside the state, as the World keeps a workspace; `snapshot()`
    projects them into the state only when the framework captures it."""

    inp = sdk.In(AnyValue, name="in")

    def initialize(self, ctx: sdk.Context, config: Config) -> Derived:
        self.outside: list[str] = []
        self.projections = 0
        return Derived([])

    def restore(
        self, ctx: sdk.Context, config: Config, state: Derived, *, previous: Config
    ) -> Derived:
        self.outside = list(state.lines)
        self.projections = 0
        return state

    @inp.handler
    def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        self.outside.append(str(input.value))

    def snapshot(self) -> Derived:
        self.projections += 1
        return Derived(list(self.outside))


def test_snapshot_is_called_only_at_a_capture_and_its_result_is_the_state() -> None:
    engine = make(Projecting())
    component = cast(Projecting, engine.component)
    call(engine, inputs=(item("i1", value="a"),))
    call(engine, t=1, inputs=(item("i2", value="b"),))
    assert component.projections == 0  # calls never project
    assert component.state == Derived([])  # self.state is what initialize returned
    entries = engine.capture()
    assert component.projections == 1
    fresh = new_engine(Projecting())
    assert restore(fresh, entries) is None
    restored = cast(Projecting, fresh.component)
    assert restored.state == Derived(["a", "b"]) and restored.outside == ["a", "b"]
    # The snapshot document names the class of what snapshot() returned.
    assert part(entries, "sdk")["author"]["class"].endswith(":Derived")


def test_a_snapshot_of_another_type_than_the_state_type_is_refused() -> None:
    class Wrong(Projecting):
        def snapshot(self) -> Derived:
            return {"lines": list(self.outside)}  # type: ignore[return-value]

    engine = make(Wrong())
    with pytest.raises(
        sdk.AuthorError, match=r"Wrong.snapshot\(\) returned dict, not Derived"
    ):
        engine.capture()

    class Listed(sdk.Component[Config, list[int]]):
        def initialize(self, ctx: sdk.Context, config: Config) -> list[int]:
            return (1, 2)  # type: ignore[return-value]

    with pytest.raises(
        sdk.AuthorError, match=r"Listed.state is tuple, not list\[int\]"
    ):
        make(Listed()).capture()

    class Nothing(sdk.Component[Config, None]):
        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            return None

        def snapshot(self) -> None:
            return 0  # type: ignore[return-value]

    with pytest.raises(sdk.AuthorError, match=r"returned int, not None"):
        make(Nothing()).capture()
    # Any is not checked.
    assert make(Holds(("free", 1))).capture()


@pytest.mark.parametrize("queued", [False, True])
def test_saved_reply_cannot_persist_a_granted_tag(queued):
    class C(Base):
        ask = sdk.Request(AnyValue, AnyValue, reply_port="reply_in")

        def on_in(self, ctx, input):
            ctx.request(self.ask, "q", tag=input.value)

        @ask.handler
        async def on_reply(self, ctx, reply):
            await ctx.sleep(5)

    engine = make(C())
    for i, tag in enumerate(["first", "placeholder"] if queued else ["placeholder"]):
        call(engine, inputs=(item(id=f"in{i}", value=tag),))
        request = next(iter(engine.state.requests))
        call(engine, inputs=(item(id=f"reply{i}", port="reply_in", reply_to=request),))
    assert not engine.state.requests
    engine.credentials = {"api": "placeholder"}
    with pytest.raises(sdk.AuthorError, match="credential"):
        engine.capture()
    engine.tasks.drop()


@pytest.mark.parametrize("sink", ["state", "evidence", "output", "delayed"])
def test_object_media_type_guard(sink):
    value = sdk.Object(b"content", "application/octet-stream")

    class C(Holds):
        binary = sdk.Out(Blob)

        def on_in(self, ctx, input):
            if sink == "evidence":
                ctx.evidence({"file": value})
            else:
                ctx.emit(self.binary, value, after=int(sink == "delayed"))

    engine = make(
        C(value), objects=MemoryObjectBackend(), credentials={"api": "octet-stream"}
    )
    with pytest.raises(sdk.AuthorError, match="credential"):
        if sink == "state":
            engine.capture()
        else:
            engine.advance(
                wire.AdvanceBody(
                    bound=wire.BoundNone(), execution="e", inputs=(item(),), t=0
                ),
                evidence=lambda *args: None,
            )
