"""`Driver.request` takes the sender of the request, as `inject` does."""

from __future__ import annotations

import awere_sdk as sdk
from awere_sdk.testing import Driver


@sdk.schema(id="requester.config", version="1.0")
class Config(sdk.Struct):
    pass


@sdk.schema(id="requester.question", version="1.0")
class Question(sdk.Struct):
    q: int


@sdk.schema(id="requester.answer", version="1.0")
class Answer(sdk.Struct):
    who: str


class Asked(sdk.Component[Config, None]):
    """Answers each request with the sender that it came from."""

    serve = sdk.Serve(Question, Answer)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @serve.handler
    def on_question(
        self, ctx: sdk.Context, request: sdk.Requested[Question, Answer]
    ) -> None:
        ctx.reply(request, Answer(who=request.sender))


def test_a_request_comes_from_the_sender_that_the_test_names() -> None:
    with Driver(Asked, config=Config()) as driver:
        default = driver.request(Asked.serve, Question(q=1))
        named = driver.request(Asked.serve, Question(q=2), sender="alice")
        driver.run()
        assert [r.value for r in driver.replies(default)] == [Answer(who="test")]
        assert [r.value for r in driver.replies(named)] == [Answer(who="alice")]
