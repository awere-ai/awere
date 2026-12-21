"""A `Serve` handler that answers in a later batch keeps the `sdk.Requested`
in its state, and a checkpoint between the request and the answer must keep it."""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from typing import Any

import awere_sdk as sdk
from awere_sdk.testing import Driver


@sdk.schema(id="deferred.config", version="1.0")
class Config(sdk.Struct):
    pass


@sdk.schema(id="deferred.question", version="1.0")
class Question(sdk.Struct):
    q: int


@sdk.schema(id="deferred.answer", version="1.0")
class Answer(sdk.Struct):
    a: int


@dataclass
class Held:
    waiting: list[sdk.Requested[Question, Answer]] = field(default_factory=list)
    last: sdk.Requested[Question, Answer] | None = None
    seen: dict[str, Fraction] = field(default_factory=dict)


class Deferring(sdk.Component[Config, Held]):
    """Keeps each request and answers all of them when its timer fires."""

    serve = sdk.Serve(Question, Answer)
    release = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> Held:
        return Held()

    @serve.handler
    def on_question(
        self, ctx: sdk.Context, request: sdk.Requested[Question, Answer]
    ) -> None:
        self.state.waiting.append(request)
        self.state.last = request
        self.state.seen[request.id] = request.stamp
        ctx.set_timer(self.release, after=2)

    @release.handler
    def on_release(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        for request in self.state.waiting:
            ctx.reply(request, Answer(a=10 * request.value.q))
        self.state.waiting.clear()


def test_a_kept_request_survives_capture_and_restore_through_the_driver() -> None:
    with Driver(Deferring, config=Config()) as driver:
        sent = driver.request(Deferring.serve, Question(q=4), at="1/5")
        driver.run_until(1)
        assert driver.replies(sent) == []
        assert driver.state.waiting[0].stamp == Fraction(1, 5)
        snapshot = (
            driver.capture()
        )  # before: "a Fraction, which a snapshot cannot keep"
        with driver.restored(snapshot) as restored:
            kept = restored.state.waiting[0]
            assert kept == driver.state.waiting[0]
            assert type(kept.stamp) is Fraction and type(kept.effective) is Fraction
            assert restored.state.seen == driver.state.seen
            restored.run()
            (answer,) = restored.replies(sent)
            assert answer.value == Answer(a=40)
            assert answer.time == Fraction(11, 5)
        driver.run()
        assert [r.value for r in driver.replies(sent)] == [Answer(a=40)]


def test_a_request_kept_across_two_restores_is_still_answered() -> None:
    with Driver(Deferring, config=Config()) as driver:
        first = driver.request(Deferring.serve, Question(q=1), at=0)
        second = driver.request(Deferring.serve, Question(q=2), at="1/2")
        driver.run_until(1)
        with driver.restored(driver.capture()) as once:
            with once.restored(once.capture()) as twice:
                twice.run()
                answers: dict[str, Any] = {
                    "first": twice.replies(first),
                    "second": twice.replies(second),
                }
        assert [a.value for a in answers["first"]] == [Answer(a=10)]
        assert [a.value for a in answers["second"]] == [Answer(a=20)]


def test_restore_retains_the_sequence_of_delivered_requests():
    with Driver(Deferring, config=Config()) as driver:
        first = driver.request(Deferring.serve, Question(q=1))
        driver.run_until(1)
        snapshot = driver.capture()
        with driver.restored(snapshot) as restored:
            second = restored.request(Deferring.serve, Question(q=2))
            assert second.id != first.id
            restored.run()
            assert [r.value for r in restored.replies(first)] == [Answer(a=10)]
            assert [r.value for r in restored.replies(second)] == [Answer(a=20)]
            assert not hasattr(snapshot, "requests")
