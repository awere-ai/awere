"""A restore calls `restore()` before it re-executes the open tasks: the
tasks are rebuilt on the state `restore()` returned. While a task is open or queued,
`restore()` may not change the state (restore_changed_state); a change of the
configuration is accepted."""

from __future__ import annotations

import dataclasses
from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any, ClassVar

import pytest

import awere_sdk as sdk
from awere_sdk.testing import Driver


@sdk.schema(id="task-restore.config", version="1.0")
class Config(sdk.Struct):
    level: int = 0


@sdk.schema(id="task-restore.text", version="1.0")
class Text(sdk.Struct):
    text: str


@dataclass
class Inner:
    n: int = 0


@dataclass
class Counter:
    n: int = 0
    inner: Inner = field(default_factory=Inner)


class Holder(sdk.Component[Config, Counter]):
    """Holds `self.state` and a part of it across an await, and writes through them
    after it; `restore()` replaces the state or only its part."""

    deterministic = True
    replace: ClassVar[str] = "whole"
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Counter:
        return Counter()

    def restore(
        self, ctx: sdk.Context, config: Config, state: Counter, *, previous: Config
    ) -> Counter:
        assert self.config == config  # restore() runs under the new configuration
        if Holder.replace == "whole":
            return dataclasses.replace(state, inner=dataclasses.replace(state.inner))
        state.inner = dataclasses.replace(state.inner)
        return state

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        held, inner = self.state, self.state.inner
        await ctx.call(self.ask, Text(text="q"))
        held.n = 1
        inner.n = 2
        level = self.config.level
        ctx.emit(self.answer, Text(text=f"{self.state.n}:{self.state.inner.n}:{level}"))


def _reply(d: Driver[Any, Any], at: int, ask: Any = Holder.ask) -> None:
    for sent in d.requests(ask):
        d.reply(sent, Text(text="a"), at=at)
    d.run()


@pytest.mark.parametrize("replace", ["whole", "nested"])
@pytest.mark.parametrize("level", [0, 3])
def test_a_task_holding_the_state_continues_on_the_state_restore_returned(
    monkeypatch: pytest.MonkeyPatch, replace: str, level: int
) -> None:
    monkeypatch.setattr(Holder, "replace", replace)
    with (
        Driver(Holder, config=Config()) as d,
        Driver(Holder, config=Config()) as reference,
    ):
        for driver in (d, reference):
            driver.inject(Holder.question, Text(text="x"), at=1)
            driver.run()
        derived = d.restored(d.capture(), config=Config(level=level))
        assert len(derived.tasks) == 1
        reference._engine.component.config = Config(level=level)
        for driver in (derived, reference):
            _reply(driver, at=2)
        # The writes through the held state reach the state in force, as in the
        # uninterrupted run; none is lost on a state restore() discarded.
        assert derived.snapshot() == reference.snapshot() == Counter(1, Inner(2))
        answers = [(o.value.text, o.time) for o in derived.outputs(Holder.answer)]
        assert answers == [(f"1:2:{level}", Fraction(2))]
        assert answers == [
            (o.value.text, o.time) for o in reference.outputs(Holder.answer)
        ]


class Adjuster(sdk.Component[Config, Counter]):
    """Reads or writes `self.state.n` in the executed part; `restore()` changes it."""

    deterministic = True
    writes: ClassVar[bool] = False
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Counter:
        return Counter()

    def restore(
        self, ctx: sdk.Context, config: Config, state: Counter, *, previous: Config
    ) -> Counter:
        return dataclasses.replace(state, n=config.level)

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        if Adjuster.writes:
            self.state.n = 0
        else:
            ctx.emit(self.answer, Text(text=str(self.state.n)))
        await ctx.call(self.ask, Text(text="q"))


@pytest.mark.parametrize("writes", [False, True])
def test_a_restore_that_changes_what_an_executed_part_touches_is_refused(
    monkeypatch: pytest.MonkeyPatch, writes: bool
) -> None:
    monkeypatch.setattr(Adjuster, "writes", writes)
    with Driver(Adjuster, config=Config()) as d:
        d.inject(Adjuster.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        # restore() leaving n as it was is accepted.
        d.restored(snapshot, config=Config(level=0))
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(snapshot, config=Config(level=5))
    message = str(caught.value)
    assert "restore_changed_state: restore() changed the state field 'n'" in message
    assert "1 open task" in message and "self.config" in message


class Delayed(sdk.Component[Config, Counter]):
    """Read `self.state.n` before an await and use it afterward.
    Re-execution reproduces every effect regardless of n, so only the check of
    `restore()` refuses a change of n."""

    deterministic = True
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Counter:
        return Counter()

    def restore(
        self, ctx: sdk.Context, config: Config, state: Counter, *, previous: Config
    ) -> Counter:
        return dataclasses.replace(state, n=config.level)

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        saved = self.state.n
        await ctx.call(self.ask, Text(text="q"))
        ctx.emit(self.answer, Text(text=f"{saved}:{self.config.level}"))


def test_a_restore_that_changes_a_value_used_after_an_await_is_refused() -> None:
    with Driver(Delayed, config=Config()) as d:
        d.inject(Delayed.question, Text(text="x"), at=1)
        d.run()
        with pytest.raises(sdk.AuthorError, match="restore_changed_state.*'n'"):
            d.restored(d.capture(), config=Config(level=5))


def test_a_restore_that_changes_nothing_is_accepted_with_an_open_task() -> None:
    with Driver(Delayed, config=Config()) as d:
        d.inject(Delayed.question, Text(text="x"), at=1)
        d.run()
        derived = d.restored(d.capture(), config=Config(level=0))
        assert len(derived.tasks) == 1
        _reply(derived, at=2, ask=Delayed.ask)
        assert [o.value.text for o in derived.outputs(Delayed.answer)] == ["0:0"]


def test_a_restore_may_change_the_state_with_no_open_task() -> None:
    with Driver(Delayed, config=Config()) as d:
        d.inject(Delayed.question, Text(text="x"), at=1)
        d.run()
        _reply(d, at=2, ask=Delayed.ask)
        assert not d.tasks
        derived = d.restored(d.capture(), config=Config(level=5))
        assert derived.snapshot() == Counter(n=5)


class Configured(Delayed):
    """Derives only from the configuration: `restore()` leaves the state as it is."""

    def restore(
        self, ctx: sdk.Context, config: Config, state: Counter, *, previous: Config
    ) -> Counter:
        return state


def test_a_configuration_only_derive_is_accepted_with_an_open_task() -> None:
    with Driver(Configured, config=Config()) as d:
        d.inject(Configured.question, Text(text="x"), at=1)
        d.run()
        derived = d.restored(d.capture(), config=Config(level=5))
        assert len(derived.tasks) == 1
        _reply(derived, at=2, ask=Configured.ask)
        # The task saw n = 0 before the await and the new configuration after it.
        assert [o.value.text for o in derived.outputs(Configured.answer)] == ["0:5"]


@dataclass
class Base:
    n: int = 0


@dataclass
class Derived(Base):
    """The same fields as Base: only its class differs."""


class Subclassing(sdk.Component[Config, Base]):
    """Save the state's class before an await and emit it afterward.
    `restore()` returns a copy of the same class or, under a nonzero level,
    of a subclass with the same fields."""

    deterministic = True
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Base:
        return Base()

    def restore(
        self, ctx: sdk.Context, config: Config, state: Base, *, previous: Config
    ) -> Base:
        return (Derived if config.level else Base)(n=state.n)

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        saved = type(self.state).__name__
        await ctx.call(self.ask, Text(text="q"))
        ctx.emit(self.answer, Text(text=saved))


def test_a_restore_that_replaces_the_root_with_a_same_field_subclass_is_refused() -> (
    None
):
    with Driver(Subclassing, config=Config()) as d:
        d.inject(Subclassing.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(snapshot, config=Config(level=1))
        message = str(caught.value)
        assert "restore_changed_state: restore() changed the state's class" in message
        # An equal copy of the same class is accepted and continues as the original.
        derived = d.restored(snapshot, config=Config(level=0))
        assert len(derived.tasks) == 1
        _reply(derived, at=2, ask=Subclassing.ask)
        assert [o.value.text for o in derived.outputs(Subclassing.answer)] == ["Base"]


class Toggling(sdk.Component[Config, Base]):
    """Replaces the root with a copy of the other class each time its executed part
    runs, so re-execution leaves the fields as they were and the class changed."""

    deterministic = True
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> Base:
        return Base()

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        other = Base if isinstance(self.state, Derived) else Derived
        self.state = other(n=self.state.n)
        await ctx.call(self.ask, Text(text="q"))


def test_a_task_that_changes_the_class_of_the_root_refuses_the_snapshot() -> None:
    with Driver(Toggling, config=Config()) as d:
        d.inject(Toggling.question, Text(text="x"), at=1)
        d.run()
        assert type(d.snapshot()) is Derived
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(d.capture())
    message = str(caught.value)
    assert "task_changed_state" in message and "the state's class" in message


def test_open_task_restores_with_an_added_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import sys

    with Driver(Holder, config=Config()) as driver:
        driver.inject(Holder.question, Text(text="x"), at=1)
        driver.run()
        snapshot = driver.capture()
        assert len(driver.tasks) == 1

        evolved = dataclasses.make_dataclass(
            "Inner", [("n", int, 0), ("added", int, 42)], module=__name__
        )
        monkeypatch.setattr(sys.modules[__name__], "Inner", evolved)
        with driver.restored(snapshot) as resumed:
            assert len(resumed.tasks) == 1
            assert getattr(resumed.state.inner, "added") == 42
            _reply(resumed, at=2)
            assert getattr(resumed.state.inner, "added") == 42
            with resumed.restored(resumed.capture()) as again:
                assert again.state == resumed.state
