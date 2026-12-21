"""A restore re-executes open tasks under the configurations they ran with, then
switches to the restore's configuration (a derive's `set_config`)."""

from __future__ import annotations

import copy
from fractions import Fraction
from typing import Any, ClassVar, cast

import pytest

import awere_sdk as sdk
from awere_sdk._schemas import codec_of
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.testing import Driver


@sdk.schema(id="task-config.config", version="1.0")
class Config(sdk.Struct):
    delay: int = 1


@sdk.schema(id="task-config.text", version="1.0")
class Text(sdk.Struct):
    text: str


class Waiter(sdk.Component[Config, None]):
    """Asks three times, each request delayed by the configuration in force; the
    answer uses the delay read at the start, kept in a local variable."""

    deterministic = True
    first: ClassVar[str] = "first"
    """Changed by a test between a capture and a restore: other code."""
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    def restore(
        self, ctx: sdk.Context, config: Config, state: None, *, previous: Config
    ) -> None:
        assert self.config == config  # the new configuration is in force
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        kept = self.config.delay  # keeps its value for the rest of the task
        texts = []
        for text in (Waiter.first, "second", "third"):
            reply = await ctx.call(self.ask, Text(text=text), after=self.config.delay)
            texts.append(reply.text)
        ctx.emit(self.answer, Text(text=f"{kept}:{'|'.join(texts)}"), after=kept)


def _switch(d: Driver[Any, Any], config: Config) -> None:
    """Apply a configuration to a live instance, as no restore does: the reference
    run of a derive at this point."""
    engine = d._engine
    assert engine.config_schema is not None
    value = codec_of(engine.config_schema).to_value(config)
    engine.state.config = value
    engine.component.config = config
    engine.tasks.configure(value)


def _reply_open(d: Driver[Any, Any], at: int) -> None:
    waited = {w[2] for view in d.tasks for w in view.waiting if w[0] == "call"}
    for sent in d.requests(Waiter.ask):
        if sent.id in waited:
            d.reply(sent, Text(text=sent.value.text.upper()), at=at)
    d.run()


def _sent(d: Driver[Any, Any]) -> list[tuple[str, Fraction]]:
    return [(s.value.text, s.time) for s in d.requests(Waiter.ask)]


def _answers(d: Driver[Any, Any]) -> list[tuple[str, Fraction]]:
    return [(o.value.text, o.time) for o in d.outputs(Waiter.answer)]


def _tasks_document(d: Driver[Any, Any]) -> dict[str, Any]:
    entry = d.capture().entries["sdk"]
    assert isinstance(entry, wire.SnapshotEntryJson)
    return cast(dict[str, Any], entry.value)["tasks"]


@pytest.mark.parametrize("check_restore", [False, True])
def test_a_derive_changes_the_configuration_of_an_open_task(
    check_restore: bool,
) -> None:
    with (
        Driver(Waiter, config=Config(delay=1), check_restore=check_restore) as d,
        Driver(Waiter, config=Config(delay=1)) as reference,
    ):
        for driver in (d, reference):
            driver.inject(Waiter.question, Text(text="x"), at=1)
            driver.run()
        assert _sent(d) == [("first", Fraction(2))]
        # A derive with the task open: the request in its executed part was sent
        # under delay 1; the derive sets delay 5.
        derived = d.restored(d.capture(), config=Config(delay=5))
        _switch(reference, Config(delay=5))
        assert len(derived.tasks) == 1
        for driver in (derived, reference):
            _reply_open(driver, at=3)
            _reply_open(driver, at=10)
            _reply_open(driver, at=16)
        # The pending reply resumed the task, and the requests after the await use
        # the new delay; the value read before the await keeps the old one.
        assert _sent(derived) == [
            ("first", Fraction(2)),
            ("second", Fraction(8)),
            ("third", Fraction(15)),
        ]
        assert _answers(derived) == [("1:FIRST|SECOND|THIRD", Fraction(17))]
        assert _sent(derived) == _sent(reference)
        assert _answers(derived) == _answers(reference)
        assert derived.tasks == ()


def test_a_task_open_across_two_derives_re_executes_under_each_configuration() -> None:
    with (
        Driver(Waiter, config=Config(delay=1)) as d,
        Driver(Waiter, config=Config(delay=1)) as reference,
    ):
        for driver in (d, reference):
            driver.inject(Waiter.question, Text(text="x"), at=1)
            driver.run()
        first = d.restored(d.capture(), config=Config(delay=2))
        _switch(reference, Config(delay=2))
        for driver in (first, reference):
            _reply_open(driver, at=3)  # "second" goes under delay 2
        second = first.restored(first.capture(), config=Config(delay=3))
        _switch(reference, Config(delay=3))
        for driver in (second, reference):
            _reply_open(driver, at=6)  # "third" goes under delay 3
        tasks = _tasks_document(second)
        [task] = tasks["open"]
        assert len(tasks["configs"]) == 3 and task["config"] in tasks["configs"]
        assert [s["log"] for s in task["switches"]] == [0, 1]  # items before each
        assert {task["config"], *(s["config"] for s in task["switches"])} == set(
            tasks["configs"]
        )
        # A third restore re-executes each part under the configuration in force
        # then: delay 1 for the first request, 2 for the second, 3 for the third.
        third = second.restored(second.capture())
        for driver in (third, reference):
            _reply_open(driver, at=10)
        assert _sent(third) == [
            ("first", Fraction(2)),
            ("second", Fraction(5)),
            ("third", Fraction(9)),
        ]
        assert _answers(third) == [("1:FIRST|SECOND|THIRD", Fraction(11))]
        assert _answers(third) == _answers(reference)


def test_derives_without_an_item_between_them_record_one_switch() -> None:
    with Driver(Waiter, config=Config(delay=1)) as d:
        d.inject(Waiter.question, Text(text="x"), at=1)
        d.run()
        _reply_open(d, at=3)
        once = d.restored(d.capture(), config=Config(delay=2))
        twice = once.restored(once.capture(), config=Config(delay=3))
        [task] = _tasks_document(twice)["open"]
        assert [s["log"] for s in task["switches"]] == [1]
        assert len(_tasks_document(twice)["configs"]) == 2
        # Back to the configuration the task ran under: no switch remains.
        back = twice.restored(twice.capture(), config=Config(delay=1))
        tasks = _tasks_document(back)
        assert tasks["open"][0]["switches"] == [] and len(tasks["configs"]) == 1
        _reply_open(back, at=5)
        _reply_open(back, at=7)
        assert _answers(back) == [("1:FIRST|SECOND|THIRD", Fraction(8))]


def test_changed_code_that_diverges_is_refused_with_a_new_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    with Driver(Waiter, config=Config(delay=1)) as d:
        d.inject(Waiter.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        monkeypatch.setattr(Waiter, "first", "other")
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(snapshot, config=Config(delay=5))
    message = str(caught.value)
    assert "task_diverged" in message and "made a different effect 0" in message
    assert "`value` differs at /text" in message


def test_the_configurations_of_a_task_must_fit_its_log() -> None:
    with Driver(Waiter, config=Config(delay=1)) as d:
        d.inject(Waiter.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        entry = snapshot.entries["sdk"]
        assert isinstance(entry, wire.SnapshotEntryJson)
        document = cast(dict[str, Any], entry.value)
        task = document["tasks"]["open"][0]
        for forged in (
            {"config": "sha256:" + "0" * 64},  # not in the table
            {"switches": [{"log": 5, "config": task["config"]}]},  # beyond the log
        ):
            changed = copy.deepcopy(document)
            changed["tasks"]["open"][0].update(forged)
            other = copy.copy(snapshot)
            other.entries = {
                **snapshot.entries,
                "sdk": wire.SnapshotEntryJson(value=changed),
            }
            with pytest.raises(sdk.AuthorError, match="unreadable"):
                d.restored(other)
