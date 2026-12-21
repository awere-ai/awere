"""The coroutine authoring style: tasks, the task log and re-execution at restore
(docs/component-authoring/tasks.md)."""

from __future__ import annotations

import asyncio
import copy
import gc
import os
import tempfile
import threading
import uuid
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Annotated, Any, ClassVar, cast

import pytest

import awere_sdk as sdk
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.testing import Driver, Snapshot, TaskView


@sdk.schema(id="tasks.config", version="1.0")
class Config(sdk.Struct):
    pass


@sdk.schema(id="tasks.text", version="1.0")
class Text(sdk.Struct):
    text: str


Blob = sdk.alias(
    "tasks.blob",
    "1.0",
    Annotated[sdk.Object, sdk.MediaTypes("application/octet-stream")],
)


@dataclass
class Count:
    n: int = 0
    seen: list[str] = field(default_factory=list)


class Asker(sdk.Component[Config, Count]):
    """Asks twice per input (the second under a logical timeout), thinks, answers."""

    deterministic = True
    variant: ClassVar[str] = ""
    """Changed by tests between a capture and a restore: other code."""
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)  # used only with ctx.call: no reply handler
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Count:
        return Count()

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        if Asker.variant == "local-timer":
            # A timer set and cancelled within one item stays local: no effect.
            async with asyncio.timeout(100):
                await asyncio.sleep(0)
        first = await ctx.call(self.ask, Text(text=f"first {input.value.text}"))
        if Asker.variant == "after-prefix":
            ctx.evidence({"changed": "after the pending await"})
        try:
            async with asyncio.timeout(30):
                second: Text | None = await ctx.call(
                    self.ask, Text(text=f"check {first.text}")
                )
        except TimeoutError:
            second = None
        await ctx.sleep("1/4")
        text = first.text + "|" + ("timeout" if second is None else second.text)
        ctx.emit(self.answer, Text(text=text))
        self.state.n = self.state.n + 1  # after the last await: idempotent
        self.state.seen = [*self.state.seen, text]


def answer_all(d: Driver[Any, Any], port: Any, prefix: str, *, at: Any = None) -> None:
    """Reply to every call that a task waits for."""
    waited = {w[2] for view in d.tasks for w in view.waiting if w[0] == "call"}
    for sent in d.requests(port):
        if sent.id in waited:
            d.reply(sent, Text(text=f"{prefix}{sent.value.text}"), at=at)


def test_a_coroutine_handler_runs_as_a_task_across_calls() -> None:
    with Driver(Asker, config=Config()) as d:
        d.inject(Asker.question, Text(text="x"), at=1)
        d.run()
        [view] = d.tasks
        assert view.id == 1 and view.handler == "on_question" and not view.queued
        assert view.trigger == ("input", "question", "test-1", Fraction(1))
        [sent] = d.requests(Asker.ask)
        assert view.waiting == (("call", "ask", sent.id),)
        d.reply(sent, Text(text="A"), at=2)
        d.run_until(3)
        [view] = d.tasks
        second = d.requests(Asker.ask)[1]
        assert second.value == Text(text="check A")
        # The timeout is a pending timer of the task, at 2 + 30 logical seconds; the
        # SDK's task timers are not among the component's timers.
        assert view.waiting == (("call", "ask", second.id), ("timer", Fraction(32)))
        assert d.timers == {}
        d.reply(second, Text(text="B"), at=10)
        d.run()
        assert [(o.time, o.value.text) for o in d.outputs(Asker.answer)] == [
            (Fraction(41, 4), "A|B")
        ]
        assert d.tasks == () and d.state.n == 1


def test_waits_are_logical_and_a_late_reply_to_a_cancelled_call_is_dropped() -> None:
    with Driver(Asker, config=Config()) as d:
        d.inject(Asker.question, Text(text="x"), at=1)
        d.run()
        answer_all(d, Asker.ask, "", at=2)
        d.run_until(3)
        late = d.requests(Asker.ask)[1]
        d.run_until(40)  # the timeout fires at 32 logical seconds
        assert [o.value.text for o in d.outputs(Asker.answer)] == ["first x|timeout"]
        assert d.outputs(Asker.answer)[0].time == Fraction(129, 4)
        assert d.tasks == ()
        # The reply still comes; it is dropped by its request id, without an error.
        d.reply(late, Text(text="late"), at=41)
        d.run()
        assert len(d.outputs(Asker.answer)) == 1 and d.state.n == 1


def test_a_restore_re_executes_the_open_task_without_sending_its_effects_again() -> (
    None
):
    with Driver(Asker, config=Config()) as d:
        d.inject(Asker.question, Text(text="x"), at=1)
        d.run()
        answer_all(d, Asker.ask, "", at=2)
        d.run_until(3)
        snapshot = d.capture()
        restored = d.restored(snapshot)
        # Re-execution compared the two requests instead of sending them again: the
        # restored driver lists the history of the capture, each request once.
        assert restored.requests(Asker.ask) == d.requests(Asker.ask)
        assert len(restored.requests(Asker.ask)) == 2
        assert restored.tasks == d.tasks
        second = d.requests(Asker.ask)[1]
        for driver in (d, restored):
            driver.reply(second, Text(text="B"), at=5)
            driver.run()
        assert [o.value for o in restored.outputs(Asker.answer)] == [
            o.value for o in d.outputs(Asker.answer)
        ]
        assert restored.state == d.state


def _sdk_document(snapshot: Snapshot) -> dict[str, Any]:
    entry = snapshot.entries["sdk"]
    assert isinstance(entry, wire.SnapshotEntryJson)
    return cast(dict[str, Any], entry.value)


def _with_document(snapshot: Snapshot, document: dict[str, Any]) -> Snapshot:
    forged = copy.copy(snapshot)
    forged.entries = {**snapshot.entries, "sdk": wire.SnapshotEntryJson(value=document)}
    return forged


def test_the_task_log_numbers_calls_and_timers_separately() -> None:
    with Driver(Asker, config=Config()) as d:
        d.inject(Asker.question, Text(text="x"), at=1)
        d.run()
        answer_all(d, Asker.ask, "", at=2)
        d.run_until(3)
        document = _sdk_document(d.capture())
    assert document["version"] == 1
    tasks = document["tasks"]
    assert tasks["next"] == 2 and tasks["queue"] == []
    [task] = tasks["open"]
    assert task["id"] == 1 and task["handler"] == "on_question"
    # The configuration the task ran under, kept once by digest; no switch.
    assert tasks["configs"] == {task["config"]: {}} and task["switches"] == []
    assert task["config"].startswith("sha256:")
    assert task["started"] == 1_000_000_000
    trigger = task["trigger"]
    assert trigger["kind"] == "input"
    assert trigger["input"]["port"] == "question"
    assert trigger["input"]["value"] == {"records": [], "value": {"text": "x"}}
    assert [item["kind"] for item in task["log"]] == ["reply"]
    assert task["log"][0]["call"] == 0 and task["log"][0]["time"] == 2_000_000_000
    assert task["log"][0]["reply"]["value"]["value"] == {"text": "first x"}
    effects = task["effects"]
    assert [e["kind"] for e in effects] == ["request", "request", "timer_set"]
    assert [e.get("call") for e in effects] == [0, 1, None]
    assert effects[2]["timer"] == "~task-1-0"
    assert all(e["digest"].startswith("sha256:") for e in effects)
    # The requests of calls name their task and call.
    held = document["requests"][effects[1]["request"]]
    assert held["task"] == 1 and held["call"] == 1


def test_a_timer_set_and_cancelled_within_an_item_is_no_effect() -> None:
    """Only timers still pending at the end of an item are framework timers, so an
    extra internal timer does not turn a harmless rebind into task_diverged."""
    try:
        with Driver(Asker, config=Config()) as d:
            d.inject(Asker.question, Text(text="x"), at=1)
            d.run()
            snapshot = d.capture()
            Asker.variant = "local-timer"
            restored = d.restored(snapshot)
            assert len(restored.tasks) == 1
    finally:
        Asker.variant = ""


def test_changed_code_that_keeps_the_prefix_is_accepted_and_takes_effect() -> None:
    try:
        with Driver(Asker, config=Config()) as d:
            d.inject(Asker.question, Text(text="x"), at=1)
            d.run()
            snapshot = d.capture()
            Asker.variant = "after-prefix"
            restored = d.restored(snapshot)
            [sent] = d.requests(Asker.ask)
            restored.reply(sent, Text(text="A"), at=2)
            restored.run_until(3)
            assert restored.evidence == [{"changed": "after the pending await"}]
    finally:
        Asker.variant = ""


def test_changed_code_that_changes_the_prefix_refuses_the_snapshot() -> None:
    try:
        with Driver(Asker, config=Config()) as d:
            d.inject(Asker.question, Text(text="x"), at=1)
            d.run()
            answer_all(d, Asker.ask, "", at=2)
            d.run_until(3)  # the evidence of the variant lies in the prefix now
            snapshot = d.capture()
            Asker.variant = "after-prefix"
            with pytest.raises(sdk.AuthorError) as caught:
                d.restored(snapshot)
    finally:
        Asker.variant = ""
    message = str(caught.value)
    assert "task_diverged" in message and "task 1 of on_question" in message
    assert "the input test-1 on 'question' at 1 s" in message
    assert "effect 1" in message and "evidence" in message and "'ask'" in message


def test_a_missing_handler_refuses_the_snapshot() -> None:
    with Driver(Asker, config=Config()) as d:
        d.inject(Asker.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        document = copy.deepcopy(_sdk_document(snapshot))
        document["tasks"]["open"][0]["handler"] = "on_gone"
        with pytest.raises(sdk.AuthorError, match="task_handler_missing"):
            d.restored(_with_document(snapshot, document))
        document["tasks"]["open"][0]["handler"] = "initialize"  # not async def
        with pytest.raises(sdk.AuthorError, match="task_handler_missing"):
            d.restored(_with_document(snapshot, document))


@dataclass
class Tally:
    n: int = 0


class Increments(sdk.Component[Config, Tally]):
    """Writes self.state before an await: read-modify-write that re-execution repeats."""

    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Tally:
        return Tally()

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        self.state.n += 1
        await ctx.call(self.ask, input.value)


def test_a_task_whose_state_writes_do_not_repeat_refuses_the_snapshot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[str] = []
    mkdtemp = tempfile.mkdtemp

    def recording(*args: Any, **kwargs: Any) -> str:
        made.append(mkdtemp(*args, **kwargs))
        return made[-1]

    monkeypatch.setattr(tempfile, "mkdtemp", recording)
    with Driver(Increments, config=Config()) as d:
        d.inject(Increments.question, Text(text="x"), at=1)
        d.run()
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(d.capture())
        # Nothing is left of the refused driver.
        assert len(made) == 2 and not os.path.exists(made[1])
    message = str(caught.value)
    assert "task_changed_state" in message and "task 1 of on_question" in message
    assert "'n'" in message and "from what restore() returned" in message


class Serial(sdk.Component[Config, None]):
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        reply = await ctx.call(self.ask, input.value)
        ctx.emit(self.answer, Text(text=f"{reply.text}@{ctx.now}"))


class Concurrent(Serial, tasks="concurrent"):
    pass


def test_serial_triggers_wait_in_order_and_start_when_the_open_task_returns() -> None:
    with Driver(Serial, config=Config()) as d:
        d.inject(Serial.question, Text(text="a"), at=1)
        d.inject(Serial.question, Text(text="b"), at=2)
        d.run()
        assert [v.queued for v in d.tasks] == [False, True]
        assert d.tasks[1] == TaskView(
            None,
            "on_question",
            ("input", "question", "test-2", Fraction(2)),
            queued=True,
        )
        [first] = d.requests(Serial.ask)
        # The queue is SDK state: a restore keeps it.
        restored = d.restored(d.capture())
        assert restored.tasks == d.tasks
        for driver in (d, restored):
            driver.reply(first, Text(text="A"), at=5)
            driver.run()
            assert [o.value.text for o in driver.outputs(Serial.answer)] == ["A@5"]
        # The queued task started at the batch time at which the first returned.
        second = d.requests(Serial.ask)[1]
        assert second.value == Text(text="b") and second.time == 5
        assert restored.requests(Serial.ask) == [first, second]
        assert d.requests(Serial.ask) == [first, second]


def test_concurrent_tasks_interleave_at_their_awaits() -> None:
    with Driver(Concurrent, config=Config()) as d:
        d.inject(Concurrent.question, Text(text="a"), at=1)
        d.inject(Concurrent.question, Text(text="b"), at=2)
        d.run()
        assert [v.id for v in d.tasks] == [1, 2]
        first, second = d.requests(Concurrent.ask)
        d.reply(second, Text(text="B"), at=3)
        d.reply(first, Text(text="A"), at=4)
        d.run()
        assert [o.value.text for o in d.outputs(Concurrent.answer)] == ["B@3", "A@4"]


SHARED: list[asyncio.Event] = []


class Wakes(sdk.Component[Config, None], tasks="concurrent"):
    question = sdk.In(Text)
    nudge = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        if input.value.text == "wait":
            SHARED.append(asyncio.Event())
            pending = asyncio.ensure_future(ctx.call(self.ask, input.value))
            await SHARED[-1].wait()
            await pending
        else:
            SHARED[-1].set()  # wakes the other task
            await ctx.call(self.ask, input.value)

    @nudge.handler
    def on_nudge(self, ctx: sdk.Context, input: sdk.Input[Text]) -> None:
        SHARED[-1].set()


def test_a_task_that_wakes_another_is_refused() -> None:
    with Driver(Wakes, config=Config()) as d:
        d.inject(Wakes.question, Text(text="wait"), at=1)
        d.inject(Wakes.question, Text(text="set"), at=2)
        with pytest.raises(sdk.AuthorError, match="tasks are independent"):
            d.run()


def test_a_handler_that_wakes_a_task_is_refused() -> None:
    with Driver(Wakes, config=Config()) as d:
        d.inject(Wakes.question, Text(text="wait"), at=1)
        d.inject(Wakes.nudge, Text(text="set"), at=2)
        with pytest.raises(sdk.AuthorError, match="woken only by its own awaits"):
            d.run()


class Misuse(sdk.Component[Config, None]):
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        kind = input.value.text
        if kind == "deadlock":
            await asyncio.get_running_loop().create_future()
        elif kind == "thread":
            try:
                threading.Thread(target=lambda: None).start()
            except Exception:  # the author catches it; the SDK still refuses
                pass
            await ctx.call(self.ask, input.value)
        elif kind == "socket":
            await asyncio.open_connection("localhost", 9)
        elif kind == "subprocess":
            await asyncio.create_subprocess_exec("true")
        elif kind == "executor":
            found = await asyncio.to_thread(lambda: threading.get_ident())
            assert found == threading.get_ident()  # inline
            await ctx.call(self.ask, input.value)
        elif kind == "fail":
            raise sdk.Fail("no answer", code="no_answer", diagnosis={"q": 1})
        elif kind == "wake":
            cast(Any, ctx).wake_on_timers()


@pytest.mark.parametrize(
    ("kind", "match"),
    [
        ("deadlock", "task 1 of on_question waits for nothing that can arrive"),
        ("thread", "a task uses no threads.*disable_threads"),
        ("socket", "a task does no I/O: use ctx"),
        ("subprocess", "a task does no I/O: use ctx"),
        ("wake", "a task waits with await"),
    ],
)
def test_what_a_task_must_not_do_fails_the_call(kind: str, match: str) -> None:
    with Driver(Misuse, config=Config()) as d:
        d.inject(Misuse.question, Text(text=kind), at=1)
        with pytest.raises(sdk.AuthorError, match=match):
            d.run()


class Stale(sdk.Component[Config, None]):
    """A task keeps its ctx; a later input emits with it after the task returned."""

    question = sdk.In(Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        self.kept: sdk.TaskContext | None = None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        if self.kept is None:
            self.kept = ctx
        else:
            self.kept.emit(self.answer, input.value)


def test_a_task_ctx_used_after_its_task_ended_raises() -> None:
    with Driver(Stale, config=Config()) as d:
        d.inject(Stale.question, Text(text="keep"), at=1)
        d.inject(Stale.question, Text(text="late"), at=2)
        with pytest.raises(sdk.AuthorError, match="task 1 of on_question, which has"):
            d.run()
        assert d.outputs(Stale.answer) == []


def test_run_in_executor_runs_inline() -> None:
    with Driver(Misuse, config=Config()) as d:
        d.inject(Misuse.question, Text(text="executor"), at=1)
        d.run()
        assert len(d.tasks) == 1


def test_an_exception_that_leaves_a_task_fails_the_call_with_its_code() -> None:
    with Driver(Misuse, config=Config()) as d:
        d.inject(Misuse.question, Text(text="fail"), at=1)
        with pytest.raises(sdk.Fail) as caught:
            d.run()
    assert caught.value.code == "no_answer" and caught.value.diagnosis == {"q": 1}


def test_call_soon_threadsafe_from_another_thread_is_refused() -> None:
    from awere_sdk._loop import TaskLoop, Violations

    violations = Violations()
    loop = TaskLoop(violations, 10, 0, "task 1 of h")
    errors: list[BaseException] = []

    def other() -> None:
        try:
            loop.call_soon_threadsafe(lambda: None)
        except sdk.AuthorError as error:
            errors.append(error)

    worker = threading.Thread(target=other)
    worker.start()
    worker.join()
    assert len(errors) == 1 and "a task uses no threads" in str(errors[0])
    assert violations.take() is not None  # reported at the end of the item as well


def test_task_callbacks_require_the_task_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from asyncio import events

    from awere_sdk._loop import TaskLoop, Violations

    async def drive() -> None:
        loop = TaskLoop(Violations(), 10, 0, "task 1 of h")
        with loop.feeding():
            loop.call_soon(lambda: pytest.fail("ran a callback on the outer loop"))
        with monkeypatch.context() as patch:
            patch.setattr(events, "_set_running_loop", lambda _: None)
            with pytest.raises(
                RuntimeError, match="did not install the task event loop"
            ):
                loop.run()

    asyncio.run(drive())


def test_the_loop_keeps_logical_time_in_ticks() -> None:
    from awere_sdk._loop import TaskLoop, Violations

    loop = TaskLoop(Violations(), 1_000_000_000, 3_000_000_000, "task 1 of h")
    assert loop.time() == 3.0
    fired: list[int] = []
    with loop.feeding():
        loop.call_later(0.5, lambda: fired.append(loop.now))
        loop.call_at(3.25, lambda: fired.append(loop.now))
        loop.call_later(0, lambda: fired.append(loop.now))
    loop.run()
    assert fired == [3_000_000_000]  # due at the current tick: within the item
    later = loop.unpromoted()
    assert [h.tick for h in later] == [3_250_000_000, 3_500_000_000]
    for handle in later:
        loop.fire(handle, handle.tick)
    assert fired == [3_000_000_000, 3_250_000_000, 3_500_000_000]


class Mixed(sdk.Component[Config, Count]):
    """Sync and async handlers together, a request whose replies reach a handler
    besides calls, an async timer handler and a served port answered by a task."""

    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    served = sdk.Serve(Text, Text)
    out = sdk.Out(Text)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> Count:
        ctx.set_timer(self.tick, after=1)
        return Count()

    @tick.handler
    async def on_tick(self, ctx: sdk.TaskContext, event: sdk.TimerEvent) -> None:
        pending = ctx.request(
            self.ask,
            Text(text="to the handler"),
            tag={"why": "tag", "a": {"b": 1, "a": 2}},
        )
        assert isinstance(pending.tag, dict) and list(pending.tag) == ["a", "why"]
        reply = await ctx.call(self.ask, Text(text="to the task"))
        ctx.emit(self.out, Text(text=f"task got {reply.text} at {event.time}"))

    @ask.handler
    def on_ask_reply(self, ctx: sdk.Context, reply: sdk.Reply[Text]) -> None:
        ctx.emit(
            self.out, Text(text=f"handler got {reply.value.text} {reply.request.tag}")
        )

    @question.handler
    def on_question(self, ctx: sdk.Context, input: sdk.Input[Text]) -> None:
        ctx.emit(self.out, Text(text=f"sync {input.value.text}"))

    @served.handler
    async def on_served(
        self, ctx: sdk.TaskContext, request: sdk.Requested[Text, Text]
    ) -> None:
        await ctx.sleep(1)
        ctx.reply(request, Text(text=request.value.text.upper()))


def test_sync_and_async_handlers_mix_and_replies_are_routed_by_request_id() -> None:
    with Driver(Mixed, config=Config(), check_restore=True) as d:
        d.run_until(1)
        to_handler, to_task = d.requests(Mixed.ask)
        assert to_handler.value.text == "to the handler"
        d.reply(to_task, Text(text="T"), at=2)
        d.reply(to_handler, Text(text="H"), at=2)
        d.inject(Mixed.question, Text(text="q"), at=2)
        sent = d.request(Mixed.served, Text(text="up"), at=2)
        d.run()
        assert [o.value.text for o in d.outputs(Mixed.out)] == [
            "task got T at 1",
            "handler got H {'a': {'a': 2, 'b': 1}, 'why': 'tag'}",
            "sync q",
        ]
        assert [(r.time, r.value.text) for r in d.replies(sent)] == [(3, "UP")]


@dataclass
class Carry:
    rounds: int
    total: int


@dataclass
class Totals:
    totals: list[int] = field(default_factory=list)


class Loops(sdk.Component[Config, Totals]):
    start = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Totals:
        return Totals()

    @start.handler
    async def on_start(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        ctx.spawn(self.loop, Carry(rounds=0, total=0))

    @sdk.task
    async def loop(self, ctx: sdk.TaskContext, carry: Carry) -> None:
        for _ in range(2):
            reply = await ctx.call(self.ask, Text(text=str(carry.total)))
            carry = Carry(carry.rounds + 1, carry.total + int(reply.text))
        if carry.rounds < 6:
            ctx.spawn(self.loop, carry)  # continue as new: the log starts again
        else:
            self.state.totals = [*self.state.totals, carry.total]


def test_continue_as_new_keeps_each_log_short() -> None:
    with Driver(Loops, config=Config(), check_restore=True) as d:
        d.inject(Loops.start, Text(text="go"), at=1)
        d.run()
        longest = 0
        for step in range(6):
            [sent] = [s for s in d.requests(Loops.ask)][step : step + 1]
            d.reply(sent, Text(text="1"), at=2 + step)
            d.run()
            document = _sdk_document(d.capture())
            for task in document["tasks"]["open"]:
                longest = max(longest, len(task["log"]))
                assert task["trigger"]["kind"] == "spawned"
                assert task["handler"] == "loop"
        assert longest == 1
        assert d.state.totals == [6] and d.tasks == ()


@dataclass
class Bodies:
    sizes: list[int] = field(default_factory=list)


class Objects(sdk.Component[Config, Bodies]):
    question = sdk.In(Blob)
    fetch = sdk.Request(Text, Blob)
    out = sdk.Out(Blob)

    def initialize(self, ctx: sdk.Context, config: Config) -> Bodies:
        return Bodies()

    @question.handler
    async def on_question(
        self, ctx: sdk.TaskContext, input: sdk.Input[sdk.Object]
    ) -> None:
        body = await ctx.call(self.fetch, Text(text=str(len(input.value.data))))
        more = await ctx.call(self.fetch, Text(text=str(len(body.data))))
        ctx.emit(
            self.out, sdk.Object(body.data + more.data, "application/octet-stream")
        )
        self.state.sizes = [len(body.data), len(more.data)]


def test_objects_in_triggers_and_replies_are_entries_of_the_snapshot() -> None:
    blob = sdk.Object(b"\x00" * 100_000, "application/octet-stream")
    with Driver(Objects, config=Config(), check_restore=True) as d:
        d.inject(Objects.question, blob, at=1)
        d.run()
        [first] = d.requests(Objects.fetch)
        d.reply(first, sdk.Object(b"\x01" * 70_000, "application/octet-stream"), at=2)
        d.run()
        document = _sdk_document(d.capture())
        [task] = document["tasks"]["open"]
        assert task["trigger"]["input"]["value"]["records"][0]["kind"] == "object"
        assert task["log"][0]["reply"]["value"]["records"][0]["kind"] == "object"
        second = d.requests(Objects.fetch)[1]
        assert second.value == Text(text="70000")
        d.reply(second, sdk.Object(b"\x02", "application/octet-stream"), at=3)
        d.run()
        [out] = d.outputs(Objects.out)
        assert out.value.data == b"\x01" * 70_000 + b"\x02"


NOISE: list[str] = []


class Unseeded(sdk.Component[Config, None]):
    """Takes a value that re-execution cannot reproduce (a uuid)."""

    where: ClassVar[str] = "after"
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    out = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        if Unseeded.where == "before":
            await ctx.call(self.ask, Text(text=str(uuid.uuid4())))
        else:
            await ctx.call(self.ask, input.value)
        await ctx.call(self.ask, Text(text=str(uuid.uuid4())))
        ctx.emit(self.out, Text(text="done"))


def test_re_execution_refuses_nondeterminism_in_the_prefix() -> None:
    try:
        Unseeded.where = "before"
        with Driver(Unseeded, config=Config()) as d:
            d.inject(Unseeded.question, Text(text="x"), at=1)
            d.run()
            with pytest.raises(sdk.AuthorError, match="task_diverged.*effect 0"):
                d.restored(d.capture())
    finally:
        Unseeded.where = "after"


def test_check_restore_finds_nondeterminism_after_the_prefix() -> None:
    # A plain restore is accepted: the uuid comes after the pending await.
    with Driver(Unseeded, config=Config()) as d:
        d.inject(Unseeded.question, Text(text="x"), at=1)
        d.run()
        d.restored(d.capture())
    # check_restore compares with an uninterrupted instance and finds it.
    with Driver(Unseeded, config=Config(), check_restore=True) as d:
        d.inject(Unseeded.question, Text(text="x"), at=1)
        d.run()
        [sent] = d.requests(Unseeded.ask)
        d.reply(sent, Text(text="A"), at=2)
        with pytest.raises(sdk.AuthorError, match="check_restore.*outputs"):
            d.run()


def test_check_restore_restores_at_every_boundary() -> None:
    with Driver(Increments, config=Config(), check_restore=True) as d:
        d.inject(Increments.question, Text(text="x"), at=1)
        with pytest.raises(sdk.AuthorError, match="check_restore.*task_changed_state"):
            d.run()


CANCELLED: list[str] = []


class Dropped(sdk.Component[Config, None]):
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        try:
            await ctx.call(self.ask, input.value)
        except asyncio.CancelledError:
            CANCELLED.append(input.value.text)
            raise


def test_the_open_tasks_of_a_discarded_instance_are_dropped_not_cancelled() -> None:
    with Driver(Dropped, config=Config()) as d:
        d.inject(Dropped.question, Text(text="x"), at=1)
        d.run()
        assert len(d.tasks) == 1
    gc.collect()
    assert CANCELLED == []


class Children(sdk.Component[Config, None]):
    question = sdk.In(Text)
    out = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        async def forever() -> None:
            try:
                await ctx.sleep(1000)
            except asyncio.CancelledError:
                ctx.emit(self.out, Text(text="cleaned up"))
                raise

        asyncio.ensure_future(forever())
        await asyncio.sleep(0)


def test_the_leftover_asyncio_tasks_of_a_returned_task_are_cancelled() -> None:
    with Driver(Children, config=Config()) as d:
        d.inject(Children.question, Text(text="x"), at=1)
        d.run()
        assert [o.value.text for o in d.outputs(Children.out)] == ["cleaned up"]
        assert d.tasks == () and d.timers == {}


@pytest.mark.parametrize("target", ["helper", "on_question", "on_tick"])
def test_spawn_requires_a_declared_task(target):
    calls = []

    class Spawns(Serial):
        tick = sdk.Timer()

        async def on_question(self, ctx, value):
            if value is not None:
                ctx.spawn(getattr(self, target), None)
            else:
                calls.append("input")

        @tick.handler
        async def on_tick(self, ctx, value):
            calls.append("timer")

        async def helper(self, ctx, value):
            calls.append("helper")

    with Driver(Spawns, config=Config()) as d:
        d.inject(Spawns.question, Text(text="go"))
        with pytest.raises(sdk.AuthorError, match="add @sdk.task"):
            d.run()
        assert not calls


def test_spawn_refuses_a_declared_method_of_another_instance():
    class Spawns(Serial):
        async def on_question(self, ctx, value):
            ctx.spawn(Spawns().follow, None)

        @sdk.task
        async def follow(self, ctx, value):
            pass

    with Driver(Spawns, config=Config()) as d:
        d.inject(Spawns.question, Text(text="go"))
        with pytest.raises(sdk.AuthorError, match="self.<method>.*@sdk.task"):
            d.run()


@pytest.mark.parametrize("descriptor", [staticmethod, classmethod])
def test_task_requires_an_instance_method(descriptor):
    with pytest.raises(sdk.DeclarationError, match="wrong.*instance method"):

        class Invalid(Serial):
            @descriptor
            @sdk.task
            async def wrong(self, ctx, value):
                pass


def test_task_requires_an_async_method():
    with pytest.raises(sdk.DeclarationError, match="wrong.*async def"):

        class Invalid(Serial):
            @sdk.task
            def wrong(self, ctx, value):
                pass


def test_task_requires_three_positional_parameters():
    async def missing(self, ctx): ...
    async def extra(self, ctx, value, more): ...
    async def keyword(self, ctx, *, value): ...
    async def variadic(self, ctx, *values): ...

    for method in (missing, extra, keyword, variadic):
        with pytest.raises(
            sdk.DeclarationError, match=method.__name__ + ".*self, ctx, value"
        ):
            type("Invalid", (Serial,), {method.__name__: sdk.task(method)})


@pytest.mark.parametrize("declaration", [sdk.In, sdk.Request, sdk.Serve, sdk.Timer])
def test_task_cannot_also_handle_a_port_or_timer(declaration):
    with pytest.raises(sdk.DeclarationError, match="both.*@sdk.task"):

        class Invalid(Serial):
            if declaration is sdk.Timer:
                source = sdk.Timer()
            elif declaration is sdk.In:
                source = sdk.In(Text)
            else:
                source = declaration(Text, Text)

            @source.handler
            @sdk.task
            async def both(self, ctx, value):
                pass


def test_task_overrides_follow_method_resolution_order():
    class Parent(Serial):
        async def on_question(self, ctx, value):
            ctx.spawn(self.follow, 1)
            await ctx.sleep(1)

        @sdk.task
        async def follow(self, ctx, value):
            ctx.emit(self.answer, Text(text="parent"))
            await ctx.sleep(1)

    class Inherited(Parent):
        pass

    class Override(Parent):
        @sdk.task
        async def follow(self, ctx, value):
            ctx.emit(self.answer, Text(text="override"))
            await ctx.sleep(1)

    class Ordinary(Parent):
        async def follow(self, ctx, value):
            pass

    class Removed(Parent):
        follow = None

    for cls, expected in ((Inherited, "parent"), (Override, "override")):
        with Driver(cls, config=Config()) as d:
            d.inject(cls.question, Text(text="go"))
            d.step()
            queued = d.capture()
            assert _sdk_document(queued)["tasks"]["queue"][0]["handler"] == "follow"
            resumed = d.restored(queued)
            resumed.step()
            assert [o.value.text for o in resumed.outputs(cls.answer)] == [expected]
            assert resumed.restored(resumed.capture()).tasks == resumed.tasks

    for cls in (Ordinary, Removed):
        with Driver(cls, config=Config()) as d:
            with pytest.raises(sdk.AuthorError, match="task_handler_missing"):
                d.restored(queued)


def test_spawn_takes_an_async_method_of_the_component() -> None:
    class Spawns(sdk.Component[Config, None]):
        question = sdk.In(Text)

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            return None

        @question.handler
        async def on_question(
            self, ctx: sdk.TaskContext, input: sdk.Input[Text]
        ) -> None:
            ctx.spawn(cast(Any, self.initialize), None)

    with Driver(Spawns, config=Config()) as d:
        d.inject(Spawns.question, Text(text="x"), at=1)
        with pytest.raises(
            sdk.AuthorError, match="ctx.spawn starts an async def method"
        ):
            d.run()


def test_declarations_that_rule_out_tasks_are_refused() -> None:
    with pytest.raises(sdk.DeclarationError, match="defines advance"):

        class OwnAdvance(sdk.Component[Config, None]):
            question = sdk.In(Text)

            @question.handler
            async def on_question(self, ctx: sdk.TaskContext, input: Any) -> None:
                pass

            def advance(self, ctx: sdk.Context, batch: sdk.Batch) -> None:
                pass

    with pytest.raises(
        sdk.DeclarationError, match="initialize is a coroutine function"
    ):

        class AsyncInit(sdk.Component[Config, None]):
            async def initialize(self, ctx: sdk.Context, config: Config) -> None:  # type: ignore[override]
                return None

    with pytest.raises(sdk.DeclarationError, match="task mode tasks='parallel'"):

        class Wrong(sdk.Component[Config, None], tasks=cast(Any, "parallel")):
            pass

    # Without a coroutine handler, a reply port still needs its handler.
    with pytest.raises(sdk.AuthorError, match="no handler for port 'ask_reply'"):

        class NoReplies(sdk.Component[Config, None]):
            ask = sdk.Request(Text, Text)


class Waits(sdk.Component[Config, None]):
    question = sdk.In(Text)
    nudge = sdk.In(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        await ctx.sleep(1)

    @nudge.handler
    def on_nudge(self, ctx: sdk.Context, input: sdk.Input[Text]) -> None:
        ctx.wake_on_timers()


def test_a_component_with_coroutine_handlers_does_not_use_wake_on() -> None:
    with Driver(Waits, config=Config()) as d:
        d.inject(Waits.nudge, Text(text="x"), at=1)
        with pytest.raises(sdk.AuthorError, match="does not use ctx.wake_on"):
            d.run()


def test_the_names_of_the_coroutine_style_are_the_approved_ones() -> None:
    """See docs/reference/api/components.md and docs/reference/api/testing.md."""
    from awere_sdk import testing

    assert all(
        hasattr(sdk.TaskContext, name) for name in ("call", "sleep", "spawn", "now")
    )
    assert all(
        not hasattr(sdk.TaskContext, name)
        for name in ("wake_on_replies", "wake_on_timers", "wake_on_any")
    )
    assert not hasattr(sdk.Component, "tasks")  # a class keyword
    assert set(testing.TaskView.__dataclass_fields__) == {
        "id",
        "handler",
        "trigger",
        "waiting",
        "queued",
    }
    assert hasattr(testing.Driver, "tasks") and "TaskView" in testing.__all__


# Task declarations and scheduling ------------------------------------------------------


class Modes(sdk.Component[Config, None]):
    """The task mode is a class keyword: `tasks` stays free for a port."""

    tasks = sdk.Out(Text)
    question = sdk.In(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        await ctx.sleep(1)
        ctx.emit(self.tasks, input.value)


class ConcurrentModes(Modes, tasks="concurrent"):
    pass


class StillConcurrent(ConcurrentModes):
    """A subclass that does not name the mode keeps its base's."""


def test_the_task_mode_is_a_class_keyword_and_tasks_is_no_reserved_name() -> None:
    from awere_sdk._declarations import declared_of

    assert declared_of(Modes).task_mode == "serial"
    assert declared_of(ConcurrentModes).task_mode == "concurrent"
    assert declared_of(StillConcurrent).task_mode == "concurrent"
    assert declared_of(Modes).ports["tasks"].direction == "out"

    class Plain(sdk.Component[Config, None]):
        tasks: ClassVar[list[str]] = ["a plain attribute"]

    assert declared_of(Plain).task_mode == "serial"
    for component, open_at_once in ((Modes, 1), (StillConcurrent, 2)):
        with Driver(component, config=Config()) as d:
            d.inject(component.question, Text(text="a"), at=1)
            d.inject(component.question, Text(text="b"), at=1)
            d.run_until(1)
            assert len([v for v in d.tasks if not v.queued]) == open_at_once
            d.run()
            assert [o.value.text for o in d.outputs(component.tasks)] == ["a", "b"]


@dataclass
class Notes:
    file: sdk.FileState
    folder: sdk.DirectoryState


class Appends(sdk.Component[Config, Notes]):
    """Writes to a state file, or to a file in a state directory, before an await."""

    variant: ClassVar[str] = "file"
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Notes:
        (ctx.scratch / "notes.txt").write_text("")
        (ctx.scratch / "folder").mkdir()
        return Notes(
            sdk.FileState(ctx.scratch / "notes.txt"),
            sdk.DirectoryState(ctx.scratch / "folder"),
        )

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        if Appends.variant == "file":
            with open(self.state.file.path, "a") as notes:
                notes.write("asked\n")  # appends again when re-executed
        elif Appends.variant == "directory":
            with open(Path(self.state.folder.path) / "log.txt", "a") as log:
                log.write("asked\n")
        else:
            Path(self.state.file.path).write_text("asked\n")  # repeats exactly
        await ctx.call(self.ask, input.value)


@pytest.mark.parametrize(
    ("variant", "field"), [("file", "'file'"), ("directory", "'folder'")]
)
def test_a_task_whose_writes_to_state_files_do_not_repeat_refuses_the_snapshot(
    variant: str, field: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(Appends, "variant", variant)
    with Driver(Appends, config=Config()) as d:
        d.inject(Appends.question, Text(text="x"), at=1)
        d.run()
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(d.capture())
    message = str(caught.value)
    assert "task_changed_state" in message and field in message


def test_a_task_whose_writes_to_state_files_repeat_is_restored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Appends, "variant", "assign")
    with Driver(Appends, config=Config()) as d:
        d.inject(Appends.question, Text(text="x"), at=1)
        d.run()
        restored = d.restored(d.capture())
        assert Path(restored.state.file.path).read_text() == "asked\n"


def test_a_queued_trigger_whose_handler_is_gone_refuses_the_snapshot() -> None:
    with Driver(Serial, config=Config()) as d:
        d.inject(Serial.question, Text(text="a"), at=1)
        d.inject(Serial.question, Text(text="b"), at=2)
        d.run()
        snapshot = d.capture()
    document = copy.deepcopy(_sdk_document(snapshot))
    document["tasks"]["queue"][0]["handler"] = "on_question_renamed"
    with Driver(Serial, config=Config()) as d:
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(_with_document(snapshot, document))
    message = str(caught.value)
    assert "task_handler_missing" in message and "queued trigger 0" in message
    assert "the input test-2 on 'question' at 2 s" in message
    assert "'on_question_renamed'" in message
    # A queued spawn is checked the same way, also without an open task.
    document["tasks"]["open"] = []
    document["tasks"]["queue"][0]["trigger"] = {
        "kind": "spawned",
        "value": {"records": [], "value": None},
    }
    with Driver(Serial, config=Config()) as d:
        with pytest.raises(sdk.AuthorError, match="task_handler_missing.*ctx.spawn"):
            d.restored(_with_document(snapshot, document))


def test_a_snapshot_whose_tasks_do_not_fit_the_task_mode_is_refused() -> None:
    with Driver(Serial, config=Config()) as d:
        d.inject(Serial.question, Text(text="a"), at=1)
        d.inject(Serial.question, Text(text="b"), at=2)
        d.run()
        queued = d.capture()
        d.component_class = Concurrent  # the code changed to concurrent
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(queued)
    message = str(caught.value)
    assert "task_mode_changed" in message and "1 queued triggers" in message
    assert "restore with the code that made the checkpoint" in message
    with Driver(Concurrent, config=Config()) as d:
        d.inject(Concurrent.question, Text(text="a"), at=1)
        d.run()
        one = d.capture()
        d.inject(Concurrent.question, Text(text="b"), at=2)
        d.run()
        two = d.capture()
        d.component_class = Serial  # the code changed to serial
        with pytest.raises(sdk.AuthorError, match="task_mode_changed: .* 2 open tasks"):
            d.restored(two)
        # One open task and no queue fit either mode.
        assert len(d.restored(one).tasks) == 1


class Gathers(sdk.Component[Config, None], tasks="concurrent"):
    """Timers due at one tick, within a task and across tasks."""

    question = sdk.In(Text)
    out = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        async def one(index: int) -> None:
            await asyncio.sleep(5)
            ctx.emit(self.out, Text(text=f"{input.value.text}{index}"))

        count = 12 if input.value.text == "many" else 1
        await asyncio.gather(*(one(index) for index in range(count)))


def test_task_timers_due_at_one_tick_fire_in_the_order_they_were_set() -> None:
    with Driver(Gathers, config=Config(), check_restore=True) as d:
        d.inject(Gathers.question, Text(text="many"), at=1)
        d.run()
        assert [o.value.text for o in d.outputs(Gathers.out)] == [
            f"many{index}" for index in range(12)
        ]
    with Driver(Gathers, config=Config()) as d:
        for task in range(1, 12):
            d.inject(Gathers.question, Text(text=f"t{task}-"), at=1)
        d.run()
        assert [o.value.text for o in d.outputs(Gathers.out)] == [
            f"t{task}-0" for task in range(1, 12)
        ]


class Leftovers(sdk.Component[Config, None]):
    """Returns with children whose cleanup emits, makes a refused call or fails."""

    question = sdk.In(Text)
    out = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        kind = input.value.text

        async def child(index: int) -> None:
            try:
                await ctx.sleep(1000)
            except asyncio.CancelledError:
                if kind == "emit":
                    ctx.emit(self.out, Text(text=str(index)))
                elif kind == "io":
                    try:
                        asyncio.get_running_loop().getaddrinfo("localhost", 80)
                    except sdk.AuthorError:
                        pass  # caught: the SDK still refuses it
                elif kind == "callback":
                    asyncio.get_running_loop().call_soon(_fails)
                raise

        for index in range(24 if kind == "emit" else 1):
            if index % 2:
                asyncio.Task(child(index))  # not through create_task
            else:
                asyncio.ensure_future(child(index))
        await asyncio.sleep(0)


def _fails() -> None:
    raise ValueError("cleanup failed")


def test_leftover_children_are_cancelled_in_the_order_they_were_created() -> None:
    with Driver(Leftovers, config=Config(), check_restore=True) as d:
        d.inject(Leftovers.question, Text(text="emit"), at=1)
        d.run()
        assert [o.value.text for o in d.outputs(Leftovers.out)] == [
            str(index) for index in range(24)
        ]


@pytest.mark.parametrize(
    ("kind", "match"),
    [("io", "a task does no I/O: use ctx"), ("callback", "cleanup failed")],
)
def test_what_the_cleanup_of_a_returned_task_must_not_do_fails_the_call(
    kind: str, match: str
) -> None:
    with Driver(Leftovers, config=Config()) as d:
        d.inject(Leftovers.question, Text(text=kind), at=1)
        with pytest.raises(sdk.AuthorError, match=match):
            d.run()


@dataclass
class Status:
    status: str = ""


class Shares(sdk.Component[Config, Status]):
    """A task assigns a field that a sync handler also writes while the task is open
    (tasks.md rule 1): every capture taken meanwhile is refused at restore."""

    question = sdk.In(Text)
    note = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Status:
        return Status()

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        self.state.status = "asking"
        await ctx.call(self.ask, input.value)

    @note.handler
    def on_note(self, ctx: sdk.Context, input: sdk.Input[Text]) -> None:
        self.state.status = "noted"


def test_an_assignment_to_a_field_that_a_handler_also_writes_refuses_captures() -> None:
    with Driver(Shares, config=Config()) as d:
        d.inject(Shares.question, Text(text="x"), at=1)
        d.run()
        d.restored(d.capture())  # nothing else wrote the field: accepted
        d.inject(Shares.note, Text(text="y"), at=2)
        d.run()
        with pytest.raises(sdk.AuthorError, match="task_changed_state.*'status'"):
            d.restored(d.capture())


@pytest.mark.parametrize("spawn", [False, True])
def test_long_ready_queue_keeps_order_and_time(spawn: bool) -> None:
    class Drain(sdk.Component[Config, list[int]]):
        start = sdk.In(Text)

        def initialize(self, ctx: sdk.Context, config: Config) -> list[int]:
            return []

        @start.handler
        async def run(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
            number = int(input.value.text)
            if number == 0:
                await ctx.sleep(2)
            await self.append(ctx, number)

        @sdk.task
        async def append(self, ctx: sdk.TaskContext, number: int) -> None:
            assert ctx.now == 2
            self.state.append(number)
            if spawn and number < 399:
                ctx.spawn(self.append, number + 1)

    with Driver(Drain, config=Config()) as driver:
        for i in range(1 if spawn else 400):
            driver.inject(Drain.start, Text(text=str(i)), at=0)
        driver.step()
        driver.step()
        assert driver.state == list(range(400))


@pytest.mark.parametrize(
    ("channel", "changed"),
    [
        ("outputs", True),
        ("outputs", 1.0),
        ("evidence", True),
        ("evidence", 1.0),
        ("evidence", sdk.Object(b"x")),
    ],
)
def test_driver_detects_a_changed_json_type(channel: str, changed: Any) -> None:
    class Divergent(sdk.Component[Config, int]):
        start = sdk.In(Text)
        out = sdk.Out(sdk.alias("tasks.any", "1.0", sdk.JsonValue))
        restored = False

        def initialize(self, ctx: sdk.Context, config: Config) -> int:
            return 0

        def restore(
            self, ctx: sdk.Context, config: Config, state: int, *, previous: Config
        ) -> int:
            self.restored = True
            return state

        @start.handler
        async def run(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
            await ctx.sleep(1)
            original = (
                {"digest": changed.digest, "size": 1, "media_type": changed.media_type}
                if isinstance(changed, sdk.Object)
                else 1
            )
            value = {"x": [changed if self.restored else original]}
            if channel == "outputs":
                ctx.emit(self.out, value)
            else:
                ctx.evidence(value)

    with Driver(Divergent, config=Config(), check_restore=True) as driver:
        driver.inject(Divergent.start, Text(text="go"), at=0)
        driver.step()
        with pytest.raises(sdk.AuthorError, match=f"differs .*{channel}"):
            driver.step()


@pytest.mark.parametrize("section", ["open", "queue"])
@pytest.mark.parametrize("kind", ["input", "timer", "spawned"])
def test_restore_checks_dispatch_before_the_hook(section, kind, monkeypatch):
    from awere_sdk import _blobs

    calls = []
    monkeypatch.setattr(
        _blobs.Snapshot, "write_back", lambda self: calls.append("files")
    )

    class Checked(Serial):
        tick = sdk.Timer()

        @tick.handler
        async def on_tick(self, ctx, event):
            await ctx.sleep(1)

        async def unrelated(self, ctx, argument):
            calls.append("task")

        def restore(self, ctx, config, state, *, previous):
            calls.append("hook")

    with Driver(Checked, config=Config()) as d:
        for i in range(2):
            d.inject(Serial.question, Text(text="a"), at=i)
        d.run()
        snapshot = d.capture()
        document = copy.deepcopy(_sdk_document(snapshot))
        entry = document["tasks"][section][0]
        if kind == "timer":
            entry["trigger"] = {"kind": "timer", "timer": "tick", "time": 0}
        elif kind == "spawned":
            entry["trigger"] = {
                "kind": "spawned",
                "value": {"value": None, "records": []},
            }
        entry["handler"] = "unrelated"
        with pytest.raises(sdk.AuthorError, match="task_handler_missing"):
            d.restored(_with_document(snapshot, document))
        assert not calls


def test_task_value_cannot_import_a_class(tmp_path, monkeypatch):
    marker = tmp_path / "imported"
    (tmp_path / "task_marker.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    monkeypatch.syspath_prepend(tmp_path)
    with Driver(Loops, config=Config()) as d:
        d.inject(Loops.start, Text(text="go"))
        d.run()
        snapshot = d.capture()
        document = copy.deepcopy(_sdk_document(snapshot))
        part = document["tasks"]["open"][0]["trigger"]["value"]
        part["records"][0]["class"] = "task_marker:Missing"
        with pytest.raises(sdk.AuthorError, match="task_marker"):
            d.restored(_with_document(snapshot, document))
        assert not marker.exists()
