"""`ctx.emit(..., to=receiver)`: the SDK's side of directed delivery (S3 3.3 item 5)."""

from __future__ import annotations

from typing import ClassVar

import pytest

import awere_sdk as sdk
from awere_sdk._component import config_handle
from awere_sdk._manifest import FEATURES
from awere_sdk.testing import Driver, Emitted


@sdk.schema(id="directed.config", version="1.0")
class Config(sdk.Struct):
    level: int = 0


@sdk.schema(id="directed.text", version="1.0")
class Text(sdk.Struct):
    text: str


class Serial(sdk.Component[Config, None]):
    to: ClassVar[object] = "alice"
    after: ClassVar[str] = "0"
    question = sdk.In(Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    def on_question(self, ctx: sdk.Context, input: sdk.Input[Text]) -> None:
        ctx.emit(self.answer, Text(text="all"))
        ctx.emit(self.answer, Text(text="one"), to=Serial.to, after=Serial.after)  # type: ignore[arg-type]


class Tasked(sdk.Component[Config, None]):
    to: ClassVar[str | None] = "alice"
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        ctx.emit(self.answer, Text(text="one"), to=Tasked.to)
        await ctx.call(self.ask, Text(text="q"))


def text(items: list[Emitted[Text]]) -> list[str]:
    return [item.value.text for item in items]


def test_the_driver_shows_the_receiver_and_filters_by_it() -> None:
    with Driver(Serial, config=Config()) as d:
        d.inject(Serial.question, Text(text="x"), at=1)
        d.run()
        assert text(d.outputs(Serial.answer)) == ["all", "one"]
        assert [o.to for o in d.outputs(Serial.answer)] == [None, "alice"]
        assert text(d.outputs(Serial.answer, to="alice")) == ["one"]
        assert d.outputs(Serial.answer, to="bob") == []


def test_a_task_directs_its_outputs() -> None:
    with Driver(Tasked, config=Config()) as d:
        d.inject(Tasked.question, Text(text="x"), at=1)
        d.run()
        assert [o.to for o in d.outputs(Tasked.answer)] == ["alice"]


@pytest.mark.parametrize("component", [Serial, Tasked])
@pytest.mark.parametrize("bad", ["", 7, b"alice", ["alice"]])
def test_to_is_nonempty_text(
    component: type, bad: object, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(component, "to", bad)
    with Driver(component, config=Config()) as d:
        d.inject(component.question, Text(text="x"), at=1)
        with pytest.raises(sdk.AuthorError, match="to= on 'answer' takes a receiver"):
            d.run()


def test_a_receiver_that_holds_a_credential_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Serial, "to", "sk-secret-1")
    with Driver(Serial, config=Config()) as d:
        d._engine.credentials = {"key": "sk-secret"}  # noqa: SLF001
        d.inject(Serial.question, Text(text="x"), at=1)
        with pytest.raises(sdk.AuthorError, match="holds a granted credential"):
            d.run()


@pytest.mark.parametrize("component", [Serial, Tasked])
def test_to_needs_the_feature(component: type) -> None:
    with Driver(component, config=Config()) as d:
        d._engine.features = frozenset({"wake_on"})  # noqa: SLF001
        d.inject(component.question, Text(text="x"), at=1)
        with pytest.raises(sdk.AuthorError, match="directed_delivery"):
            d.run()


def test_the_package_declares_the_feature() -> None:
    assert "directed_delivery" in FEATURES


def test_a_kept_step_keeps_its_receiver_over_a_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Serial, "after", "5")
    with Driver(Serial, config=Config()) as d:
        d.inject(Serial.question, Text(text="x"), at=1)
        d.run_until(2)
        snapshot = d.capture()
        assert text(d.outputs(Serial.answer)) == ["all"]
        restored = d.restored(snapshot)
    with restored as r:
        r.run_until(10)
        assert [(o.time, o.to) for o in r.outputs(Serial.answer)][-1] == (6, "alice")


def test_a_changed_receiver_of_an_open_task_is_a_divergence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Driver(Tasked, config=Config()) as d:
        d.inject(Tasked.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        monkeypatch.setattr(Tasked, "to", "bob")
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(snapshot)
    assert "task_diverged" in str(caught.value)
    assert "`to`: recorded 'alice', now 'bob'" in str(caught.value)


def test_an_open_task_with_a_directed_emit_restores() -> None:
    with Driver(Tasked, config=Config()) as d:
        d.inject(Tasked.question, Text(text="x"), at=1)
        d.run()
        assert d.restored(d.capture()).outputs(Tasked.answer) == []


def test_a_snapshot_without_to_is_as_0_5_0_wrote_it() -> None:
    """Neither a kept step nor a task effect names a receiver that was not given, so
    old snapshots and task logs compare equal and restore."""

    class Plain(sdk.Component[Config, None]):
        question = sdk.In(Text)
        ask = sdk.Request(Text, Text)
        answer = sdk.Out(Text)

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            return None

        @question.handler
        async def on_question(
            self, ctx: sdk.TaskContext, input: sdk.Input[Text]
        ) -> None:
            ctx.emit(self.answer, Text(text="later"), after=5)
            await ctx.call(self.ask, Text(text="q"))

    with Driver(Plain, config=Config()) as d:
        d.inject(Plain.question, Text(text="x"), at=1)
        d.run_until(2)
        snapshot = d.capture()
        assert '"receiver"' not in repr(snapshot) and "'to'" not in repr(snapshot)
        assert d.restored(snapshot).outputs(Plain.answer) == []


def test_a_scenario_is_written_at_the_current_version() -> None:
    handle = config_handle(Serial)
    assert handle is not None
    plain = sdk.Scenario(Serial, config=Config(), end=2)
    document = plain.document(handle)[0]
    assert document["version"] == 1 and "receivers" not in document
    directed = sdk.Scenario(Serial, config=Config(), end=2, receivers=("alice", "bob"))
    document = directed.document(handle)[0]
    assert document["version"] == 1 and document["receivers"] == ["alice", "bob"]
    grouped = sdk.Scenario(Serial, config=Config(), end=2, dynamic_group="crowd")
    assert grouped.document(handle)[0]["version"] == 1


@pytest.mark.parametrize("after", ["0", "1"])
def test_an_awere_injection_cannot_be_answered_to_its_sender(after: str) -> None:
    class Echo(sdk.Component[Config, None]):
        question = sdk.In(Text)
        answer = sdk.Out(Text)

        def initialize(self, ctx: sdk.Context, config: Config) -> None:
            return None

        @question.handler
        def respond(self, ctx: sdk.Context, input: sdk.Input[Text]) -> None:
            ctx.emit(self.answer, input.value, after=after)
            ctx.emit(self.answer, input.value, to=input.sender, after=after)

    with Driver(Echo, config=Config()) as driver:
        driver.inject(Echo.question, Text(text="x"), sender="awere")
        with pytest.raises(sdk.AuthorError, match="output_receiver_unknown.*awere"):
            driver.run()
        assert driver.outputs(Echo.answer) == []
