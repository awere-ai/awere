"""`task_diverged` names what differs, and a restored driver keeps the request history."""

from __future__ import annotations

from typing import Any, ClassVar, cast

import pytest

import awere_sdk as sdk
from awere_sdk._tasks import effect_parts
from awere_sdk.testing import Driver


@sdk.schema(id="divergence.config", version="1.0")
class Config(sdk.Struct):
    pass


@sdk.schema(id="divergence.text", version="1.0")
class Text(sdk.Struct):
    text: str


class Shifter(sdk.Component[Config, None]):
    """Emits, then asks and waits: the emit lies in the prefix that a restore repeats."""

    delay: ClassVar[str] = "1/2"
    said: ClassVar[str] = "hello"
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        ctx.emit(self.answer, Text(text=Shifter.said), after=Shifter.delay)
        await ctx.call(self.ask, Text(text="sk-never-printed"))


def restore_with(monkeypatch: pytest.MonkeyPatch, **changes: str) -> str:
    with Driver(Shifter, config=Config()) as d:
        d.inject(Shifter.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        for name, value in changes.items():
            monkeypatch.setattr(Shifter, name, value)
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(snapshot)
    return str(caught.value)


def test_task_diverged_names_a_changed_after(monkeypatch: pytest.MonkeyPatch) -> None:
    message = restore_with(monkeypatch, delay="2")
    assert "task_diverged" in message
    assert "effect 0" in message and "emit 'answer'" in message
    assert "`after`: recorded 1/2 s, now 2 s" in message


def test_task_diverged_names_the_pointer_of_a_changed_value(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = restore_with(monkeypatch, said="a credential-bearing-value")
    assert "emit 'answer'" in message and "`value` differs at /text" in message
    assert "credential-bearing-value" not in message and "hello" not in message


def test_task_diverged_prints_a_one_tick_difference_exactly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    message = restore_with(monkeypatch, delay="500000001/1000000000")
    assert "`after`: recorded 1/2 s, now 500000001/1000000000 s" in message


SECRET = "s/ecret~1"
"""A granted credential whose JSON pointer escaping (`s~1ecret~01`) the redactor does
not know."""


class Leaker(sdk.Component[Config, None]):
    """Records evidence keyed by a name, then waits; changed code keys it by the
    credential."""

    leak: ClassVar[bool] = False
    api = sdk.Credential(use="insecure_plaintext", scope="api.example.org")
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        key = ctx.insecure_credential(self.api) if Leaker.leak else "plain"
        ctx.evidence({key: 1, "seen": input.value.text})
        await ctx.call(self.ask, Text(text="q"))


QUOTES = "a'b\"c"
"""A granted credential with both quote characters: Python repr escapes one of them
(`a\\'b"c`), JSON the other (`a'b\\"c`)."""


@pytest.mark.parametrize(
    ("secret", "spellings"),
    [
        (SECRET, (SECRET, "s~1ecret", "ecret~01", "ecret")),
        (QUOTES, (QUOTES, "a\\'b", 'b\\"c', "a'b", 'b"c')),
    ],
)
def test_task_diverged_never_names_a_key_that_holds_a_credential(
    monkeypatch: pytest.MonkeyPatch, secret: str, spellings: tuple[str, ...]
) -> None:
    with Driver(Leaker, config=Config(), credentials={"api": secret}) as d:
        d.inject(Leaker.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        monkeypatch.setattr(Leaker, "leak", True)
        with pytest.raises(sdk.AuthorError) as caught:
            d.restored(snapshot)
    message = str(caught.value)
    assert "task_diverged" in message and "made a different effect 0" in message
    assert "holds a granted credential" in message
    for spelled in spellings:
        assert spelled not in message


def test_no_pointer_names_a_key_that_holds_a_credential() -> None:
    payload = {"kind": "evidence", "record": {SECRET: 1, "seen": "x"}}
    plain = effect_parts(payload)
    assert set(cast(dict[str, Any], plain["record"])["pointers"]) == {
        "/s~1ecret~01",
        "/seen",
    }
    parts = effect_parts(payload, lambda token: SECRET in str(token))
    record = cast(dict[str, Any], parts["record"])
    assert "pointers" not in record and record["digest"].startswith("sha256:")


def test_a_checkpoint_whose_effects_have_no_parts_is_unreadable() -> None:
    """The SDK state reader requires the parts of each effect in the log."""
    with Driver(Shifter, config=Config()) as d:
        d.inject(Shifter.question, Text(text="x"), at=1)
        d.run()
        snapshot = d.capture()
        stripped = 0
        for entry in snapshot.entries.values():
            document = getattr(entry, "value", None)
            if isinstance(document, dict) and "tasks" in document:
                for task in document["tasks"]["open"]:
                    for effect in task["effects"]:
                        stripped += 1
                        del effect["parts"]
        assert stripped == 2
        with pytest.raises(
            sdk.AuthorError, match="unreadable.*no kind, digest or parts"
        ):
            d.restored(snapshot)


def test_a_restored_driver_lists_the_open_requests_and_takes_a_reply() -> None:
    with Driver(Shifter, config=Config()) as d:
        d.inject(Shifter.question, Text(text="x"), at=1)
        d.run()
        [asked] = d.requests(Shifter.ask)
        with d.restored(d.capture()) as restored:
            [again] = restored.requests(Shifter.ask)
            assert again == asked
            restored.reply(again, Text(text="answer"), at=2)
            restored.run()
            assert restored.tasks == ()
