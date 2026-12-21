"""A dynamic-instance reply repeats the `reference` of its request (`awere.dynamic-instances`,
S3 3.8). The SDK sets the reference of a request to the request id, so the reply is
matched to its request by that id: the tag of the `sdk.Pending`, the handlers and
`ctx.call` work whatever the order of emission and answer, with `after=`, with several
requests in flight, and across captures and restores."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, cast

import pytest
from engine_support import Base, call, item, make, new_engine, restore

import awere_sdk as sdk
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.dynamic_instances import (
    DynamicInstance,
    DynamicInstanceAdd,
    DynamicInstanceAdded,
    DynamicInstanceRefused,
    DynamicInstanceRemove,
    DynamicInstanceRemoved,
)
from awere_sdk.testing import Driver

REPLY = "pop_reply"


def _kind(value: object) -> str:
    """`added`, `refused` or `removed`: the variant of a reply."""
    return type(value).__name__.removeprefix("DynamicInstance").lower()


@dataclass
class Census:
    pending: list[sdk.Pending[Any]] = field(default_factory=list)
    answered: list[tuple[str, str, str]] = field(default_factory=list)
    """(tag, kind, detail) of each reply, in the order of arrival."""


class Requester(Base):
    """Sends `adds` requests on a timer, with one `remove` of an unknown dynamic instance as the
    request number `refusal`, each with a tag; keeps each `Pending` until its reply."""

    adds = 12
    refusal = 5

    pop = sdk.Request(DynamicInstance, DynamicInstance)
    go = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Any) -> Census:
        return Census()

    @go.handler
    def on_go(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
        for number in range(1, self.adds + 1):
            if number == self.refusal:
                request: DynamicInstance = DynamicInstanceRemove(instance="agents-9")
            else:
                request = DynamicInstanceAdd(group="agents", name=f"a{number}")
            self.state.pending.append(
                ctx.request(self.pop, request, tag=f"request-{number}")
            )

    @pop.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        if reply.request.id:
            self.state.pending.remove(reply.request)
        value = reply.value
        match value:
            case DynamicInstanceAdded(instance=instance):
                detail = instance
            case DynamicInstanceRefused(reason=reason):
                detail = reason
            case DynamicInstanceRemoved(instance=instance):
                detail = instance
            case _:
                raise AssertionError(value)
        self.state.answered.append((str(reply.request.tag), _kind(value), detail))


def _framework_replies() -> list[dict[str, str]]:
    """What the framework sends for the requests of `Requester`, in request order: the
    adds are added, one is refused at `max_instances`, the remove of an unknown dynamic instance is
    refused. Each reply repeats the reference of its request: the request id."""
    replies: list[dict[str, str]] = []
    count = 0
    for number in range(1, Requester.adds + 1):
        if number == Requester.refusal:
            reply = {
                "kind": "refused",
                "request": "remove",
                "reason": "unknown_instance",
            }
        elif number == 9:
            reply = {"kind": "refused", "request": "add", "reason": "max_instances"}
        else:
            count += 1
            reply = {"kind": "added", "instance": f"agents-{count}", "name": ""}
        replies.append({**reply, "reference": f"inst-rq{number}"})
    return replies


def _expected() -> list[tuple[str, str, str]]:
    found: list[tuple[str, str, str]] = []
    for number, reply in enumerate(_framework_replies(), 1):
        detail = reply.get("instance", reply.get("reason", ""))
        found.append((f"request-{number}", reply["kind"], detail))
    return found


def _reply(index: int, at: int) -> wire.Input:
    """The framework's reply number `index`: from `awere`, with a `reference` and no
    `reply_to`."""
    return item(
        id=f"awere:{index}",
        port=REPLY,
        at=at,
        value=_framework_replies()[index],
        reply_to=None,
    )


def _opened() -> Any:
    engine = make(Requester())
    body = call(engine, t=0, timers=(("go", 0),))
    outputs = [o for o in body.outputs if isinstance(o, wire.Output)]
    assert [o.request_id for o in outputs] == [
        f"inst-rq{n}" for n in range(1, Requester.adds + 1)
    ]
    # The SDK sets the reference of a request to its id.
    assert [cast(dict[str, Any], o.value)["reference"] for o in outputs] == [
        o.request_id for o in outputs
    ]
    return engine


def _state(engine: Any) -> Census:
    return cast(Requester, engine.component).state


def test_a_request_is_sent_with_its_id_as_reference() -> None:
    engine = make(Requester())
    body = call(engine, t=0, timers=(("go", 0),))
    first = body.outputs[0]
    assert isinstance(first, wire.Output)
    assert first.value == {
        "kind": "add",
        "group": "agents",
        "name": "a1",
        "reference": "inst-rq1",
    }


def test_a_reference_that_the_author_set_is_kept() -> None:
    class Own(Base):
        pop = sdk.Request(DynamicInstance, DynamicInstance)
        go = sdk.Timer()

        @go.handler
        def on_go(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
            ctx.request(
                self.pop, DynamicInstanceAdd(group="agents", reference="mine"), tag="t"
            )

        @pop.handler
        def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
            pass

    body = call(make(Own()), t=0, timers=(("go", 0),))
    (out,) = body.outputs
    assert isinstance(out, wire.Output)
    assert cast(dict[str, Any], out.value)["reference"] == "mine"


def test_replies_are_matched_to_their_requests_by_reference_in_any_order() -> None:
    for order in (list(range(Requester.adds)), list(reversed(range(Requester.adds)))):
        engine = _opened()
        for at, index in enumerate(order, 1):
            call(engine, t=at, inputs=(_reply(index, at),))
        assert sorted(_state(engine).answered) == sorted(_expected())
        assert _state(engine).pending == []
        assert engine.state.requests == {}


def test_replies_of_one_batch_are_matched_whatever_their_order() -> None:
    engine = _opened()
    call(
        engine,
        t=1,
        inputs=tuple(_reply(i, 1) for i in reversed(range(Requester.adds))),
    )
    assert sorted(_state(engine).answered) == sorted(_expected())
    assert _state(engine).pending == []


def test_a_restore_between_replies_keeps_the_open_requests() -> None:
    """The snapshot keeps the open requests sorted by id (`inst-rq10` before `inst-rq3`);
    the reference names the request, so the order of the map does not matter."""
    engine = _opened()
    for index in range(2):
        call(engine, t=1 + index, inputs=(_reply(index, 1 + index),))
    for index in range(2, Requester.adds):
        # A restore between every two replies, from a capture of the last engine.
        fresh = new_engine(Requester())
        assert restore(fresh, engine.capture(), t=index) is None
        assert list(_state(fresh).pending) == _state(engine).pending
        engine = fresh
        call(engine, t=1 + index, inputs=(_reply(index, 1 + index),))
    assert _state(engine).answered == _expected()
    assert _state(engine).pending == []
    assert engine.state.requests == {}


def test_a_refusal_is_matched_to_its_request_by_the_tag() -> None:
    engine = _opened()
    for index in range(Requester.adds):
        call(engine, t=1 + index, inputs=(_reply(index, 1 + index),))
    refusals = {
        tag: detail
        for tag, kind, detail in _state(engine).answered
        if kind == "refused"
    }
    assert refusals == {"request-5": "unknown_instance", "request-9": "max_instances"}


def test_a_reply_that_names_its_request_still_wins() -> None:
    """A reply with a `reply_to` (a driver of an older kind) is matched by that id."""
    engine = _opened()
    named = item(
        id="awere:x",
        port=REPLY,
        at=1,
        value={"kind": "added", "instance": "agents-3", "name": ""},
        reply_to="inst-rq3",
    )
    call(engine, t=1, inputs=(named,))
    assert _state(engine).answered == [("request-3", "added", "agents-3")]
    assert "inst-rq3" not in engine.state.requests


# Replies that name no open request ---------------------------------------------------


def test_a_reply_without_a_matching_reference_has_no_pending() -> None:
    """A plain `sdk.Out` request, an old request, or a reference that names nothing: the
    reply reaches the handler with no `Pending` and leaves open requests alone."""
    engine = _opened()
    bare = {"kind": "added", "instance": "agents-1", "name": ""}
    for number, value in enumerate(
        (bare, {**bare, "reference": "inst-rq99"}, {**bare, "reference": "other"}), 1
    ):
        call(
            engine,
            t=number,
            inputs=(item(id=f"awere:{number}", port=REPLY, at=number, value=value),),
        )
    assert _state(engine).answered == [("None", "added", "agents-1")] * 3
    assert len(engine.state.requests) == Requester.adds
    assert len(_state(engine).pending) == Requester.adds


def test_the_ports_of_other_schemas_keep_their_rule() -> None:
    """A reply with no `reply_to` on a port that is not a dynamic-instance reply port is not
    matched to anything, whatever its value holds."""

    class Plain(Base):
        ask = sdk.Request(
            sdk.alias("t.any", "1.0", sdk.JsonValue),
            sdk.alias("t.any", "1.0", sdk.JsonValue),
            reply_port="reply_in",
        )
        go = sdk.Timer()
        seen: list[sdk.Pending[Any]] = []

        @go.handler
        def on_go(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
            ctx.request(self.ask, {"kind": "add"}, tag="t")

        @ask.handler
        def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
            self.seen.append(reply.request)

    engine = make(Plain())
    body = call(engine, t=0, timers=(("go", 0),))
    (out,) = body.outputs
    assert isinstance(out, wire.Output)
    assert out.value == {"kind": "add"}  # no reference on a port of another schema
    reply = {"kind": "added", "reference": "inst-rq1"}
    call(engine, t=1, inputs=(item(port="reply_in", at=1, value=reply),))
    assert Plain.seen == [sdk.Pending("", "ask", None)]
    assert list(engine.state.requests) == ["inst-rq1"]


class Mixed(Base):
    """A tracked request and a plain `sdk.Out(DynamicInstance)` output on the same
    dynamic-instance ports: the framework answers both on the one reply port."""

    pop = sdk.Request(DynamicInstance, DynamicInstance)
    raw = sdk.Out(DynamicInstance)
    go = sdk.Timer()
    seen: list[tuple[str, str]] = []

    @go.handler
    def on_go(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
        ctx.emit(self.raw, DynamicInstanceAdd(group="agents", name="plain"))
        ctx.request(
            self.pop, DynamicInstanceAdd(group="agents", name="tracked"), tag="t"
        )

    @pop.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        self.seen.append((reply.request.id, _kind(reply.value)))


def test_a_plain_dynamic_instance_output_beside_a_tracked_request() -> None:
    """The reply to the plain output has no reference and consumes no request: the
    tracked request keeps its reply (the order-based rule gave it to the plain one)."""
    Mixed.seen = []
    engine = make(Mixed())
    body = call(engine, t=0, timers=(("go", 0),))
    plain, tracked = (o for o in body.outputs if isinstance(o, wire.Output))
    assert cast(dict[str, Any], plain.value).get("reference") is None
    assert tracked.request_id == "inst-rq1"
    answers = [
        {"kind": "added", "instance": "agents-1", "name": "plain"},
        {
            "kind": "refused",
            "request": "add",
            "reason": "max_instances",
            "reference": "inst-rq1",
        },
    ]
    for number, value in enumerate(answers, 1):
        call(
            engine,
            t=number,
            inputs=(item(id=f"awere:{number}", port=REPLY, at=number, value=value),),
        )
    assert Mixed.seen == [("", "added"), ("inst-rq1", "refused")]
    assert engine.state.requests == {}


# Snapshot request matching ------------------------------------------------------------------


def test_a_stale_request_does_not_consume_a_new_reply() -> None:
    """A stale pending entry cannot consume a reply to another request."""
    engine = make(Requester())
    call(engine, t=0, timers=(("go", 0),))
    for index in range(Requester.adds):
        call(engine, t=1 + index, inputs=(_reply(index, 1 + index),))
    assert engine.state.requests == {}
    # Simulate a stale pending entry in a current snapshot.
    engine.state.requests["inst-rq1"] = {"port": "pop", "tag": "request-1"}
    fresh = new_engine(Requester())
    assert restore(fresh, engine.capture(), t=20) is None
    assert list(fresh.state.requests) == ["inst-rq1"]
    # A new request is numbered after the old ones, and its reply is its own.
    Requester.adds = 1
    try:
        body = call(fresh, t=20, timers=(("go", 20),))
    finally:
        Requester.adds = 12
    (out,) = (o for o in body.outputs if isinstance(o, wire.Output))
    assert out.request_id == "inst-rq13"
    answer = item(
        id="awere:new",
        port=REPLY,
        at=21,
        value={
            "kind": "added",
            "instance": "agents-13",
            "name": "",
            "reference": "inst-rq13",
        },
    )
    call(fresh, t=21, inputs=(answer,))
    answered = cast(Requester, fresh.component).state.answered
    assert answered[-1] == ("request-1", "added", "agents-13")
    assert list(fresh.state.requests) == ["inst-rq1"]


# wake_on_replies --------------------------------------


def test_wake_on_replies_cannot_wait_for_a_dynamic_instance_reply() -> None:
    class Waits(Base):
        pop = sdk.Request(DynamicInstance, DynamicInstance)
        go = sdk.Timer()

        @go.handler
        def on_go(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
            ctx.wake_on_replies(
                ctx.request(self.pop, DynamicInstanceAdd(group="agents"), tag="waits")
            )

        @pop.handler
        def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
            pass

    with pytest.raises(sdk.AuthorError, match="not the `reply_to`"):
        call(make(Waits()), t=0, timers=(("go", 0),))


def test_ctx_call_refuses_a_reference_of_its_own_before_sending_anything() -> None:
    """The call owns the reference (the reply is matched by the request id the SDK puts
    there), so an explicit one is an `AuthorError` and nothing is sent or registered;
    `ctx.request` keeps an author's reference (`Chooser`)."""

    class Owns(Base, tasks="concurrent"):
        pop = sdk.Request(DynamicInstance, DynamicInstance)
        go = sdk.Timer()

        @go.handler
        async def on_go(self, ctx: sdk.TaskContext, fired: sdk.TimerEvent) -> None:
            own = DynamicInstanceAdd(group="agents", reference="mine")
            await ctx.call(self.pop, own)

    engine = make(Owns(), wake_on=False)
    with pytest.raises(sdk.AuthorError, match="its own reference"):
        call(engine, t=0, timers=(("go", 0),))
    assert engine.state.requests == {}


# Delayed emission and concurrent calls ---------------------------------------------------


@sdk.schema(id="delayed.config", version="1.0")
class DelayedConfig(sdk.Struct):
    pass


@dataclass
class Tags:
    answered: list[tuple[str, str, str]] = field(default_factory=list)


class Delayed(sdk.Component[DelayedConfig, Tags]):
    """`rq1` is sent 10 s from now and `rq2` 1 s from now, both adding to
    a group of `max_instances` one. The framework answers `rq2` first (added) and `rq1`
    later (refused at `max_instances`)."""

    pop = sdk.Request(DynamicInstance, DynamicInstance)
    go = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: DelayedConfig) -> Tags:
        ctx.set_timer(self.go, after=0)
        return Tags()

    @go.handler
    def on_go(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
        late = DynamicInstanceAdd(group="agents", name="late")
        early = DynamicInstanceAdd(group="agents", name="early")
        ctx.request(self.pop, late, tag="late", after=10)
        ctx.request(self.pop, early, tag="early", after=1)

    @pop.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        detail = getattr(reply.value, "instance", getattr(reply.value, "reason", ""))
        self.state.answered.append((str(reply.request.tag), _kind(reply.value), detail))


def test_a_delayed_request_is_matched_by_reference_not_by_number() -> None:
    with Driver(Delayed, config=DelayedConfig()) as driver:
        driver.run_until(2)
        (early,) = driver.requests(Delayed.pop)
        assert early.id == "subject-rq2"  # numbered second, emitted first
        driver.reply(
            early, DynamicInstanceAdded(instance="agents-1", name="early"), at=2
        )
        driver.run_until(11)
        (late,) = [s for s in driver.requests(Delayed.pop) if s.id != early.id]
        assert late.id == "subject-rq1"
        driver.reply(
            late, DynamicInstanceRefused(request="add", reason="max_instances"), at=11
        )
        driver.run()
        assert driver.state.answered == [
            ("early", "added", "agents-1"),
            ("late", "refused", "max_instances"),
        ]
        assert driver._engine.state.requests == {}


@dataclass
class Called:
    answers: list[tuple[str, str]] = field(default_factory=list)


class Caller(Base, tasks="concurrent"):
    """Two tasks in flight on the dynamic-instance port, each awaiting its reply with
    `after=`: the second task's request is emitted first."""

    pop = sdk.Request(
        DynamicInstance, DynamicInstance
    )  # used with ctx.call: no reply handler
    first = sdk.Timer()
    second = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Any) -> Called:
        return Called()

    @first.handler
    async def on_first(self, ctx: sdk.TaskContext, fired: sdk.TimerEvent) -> None:
        add = DynamicInstanceAdd(group="agents", name="first")
        reply = await ctx.call(self.pop, add, after=5)
        self.state.answers.append(("first", _kind(reply)))

    @second.handler
    async def on_second(self, ctx: sdk.TaskContext, fired: sdk.TimerEvent) -> None:
        remove = DynamicInstanceRemove(instance="agents-9")
        reply = await ctx.call(self.pop, remove, after=1)
        self.state.answers.append(("second", _kind(reply)))


def test_concurrent_calls_with_after_get_their_own_replies() -> None:
    """The first task asks to add (emitted late), the second to remove (emitted early,
    refused). Their replies come in the order of emission, the second task's first; a
    removal result must not reach the add call."""
    engine = make(Caller(), wake_on=False)
    start = call(engine, t=0, timers=(("first", 0), ("second", 0)))
    assert [o.request_id for o in start.outputs if isinstance(o, wire.Output)] == [
        "inst-rq2"
    ]
    assert start.timers is not None and start.timers.set[0].at == 50  # rq1, later
    assert sorted(engine.state.requests) == ["inst-rq1", "inst-rq2"]
    refused = {
        "kind": "refused",
        "request": "remove",
        "reason": "unknown_instance",
        "reference": "inst-rq2",
    }
    added = {
        "kind": "added",
        "instance": "agents-1",
        "name": "first",
        "reference": "inst-rq1",
    }
    call(engine, t=10, inputs=(item(id="r2", port=REPLY, at=10, value=refused),))
    fresh = new_engine(Caller(), wake_on=False)
    assert restore(fresh, engine.capture(), t=10) is None
    step = call(fresh, t=50, timers=((start.timers.set[0].id, 50),))
    (late,) = (o for o in step.outputs if isinstance(o, wire.Output))
    assert (
        late.request_id == "inst-rq1"
        and cast(dict[str, Any], late.value)["reference"] == "inst-rq1"
    )
    call(fresh, t=50, inputs=(item(id="r1", port=REPLY, at=50, value=added),))
    assert cast(Caller, fresh.component).state.answers == [
        ("second", "refused"),
        ("first", "added"),
    ]
    assert fresh.state.requests == {}


class Chooser(sdk.Component[DelayedConfig, Tags]):
    pop = sdk.Request(DynamicInstance, DynamicInstance)
    go = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: DelayedConfig) -> Tags:
        ctx.set_timer(self.go, after=0)
        return Tags()

    @go.handler
    def on_go(self, ctx: sdk.Context, fired: sdk.TimerEvent) -> None:
        ctx.request(self.pop, DynamicInstanceAdd(group="agents"), tag="sdk")
        own = DynamicInstanceAdd(group="agents", reference="mine")
        ctx.request(self.pop, own, tag="mine")

    @pop.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[DynamicInstance]) -> None:
        self.state.answered.append((str(reply.request.tag), reply.sender, ""))


def test_the_driver_answers_a_dynamic_instance_request_the_way_the_framework_does() -> (
    None
):
    """With the request's `reference` and no `reply_to`, from `awere`; a request whose
    reference the author chose is answered with that reference, which names no open
    request, so the reply has no `Pending`."""
    with Driver(Chooser, config=DelayedConfig()) as driver:
        driver.run_until(1)
        sdk_sent, mine = driver.requests(Chooser.pop)
        driver.reply(sdk_sent, DynamicInstanceAdded(instance="agents-1", name=""))
        driver.reply(mine, DynamicInstanceAdded(instance="agents-2", name=""))
        with pytest.raises(sdk.AuthorError, match="has a reply already"):
            driver.reply(mine, DynamicInstanceAdded(instance="agents-3", name=""))
        queued = [entry[2] for entry in driver._queue]
        assert [(i.reply_to, i.sender) for i in queued] == [(None, "awere")] * 2
        assert [cast(dict[str, Any], i.value)["reference"] for i in queued] == [
            sdk_sent.id,
            "mine",
        ]
        driver.run()
        assert driver.state.answered == [("sdk", "awere", ""), ("None", "awere", "")]
