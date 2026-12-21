"""A replier whose answer breaks the schema of its reply port."""

import awere_sdk as sdk
from awere_sdk._schemas import root_of
from fixture_schemas import ConfAnswerRoot as Answer
from fixture_schemas import ConfAskRoot as Ask
from fixture_schemas import ConfConfigRoot as Config

_answer = root_of(Answer)
assert _answer is not None
# The reply port declares conf.answer, but the engine does not check its values: the
# fault is a reply that the framework must reject.
UncheckedAnswer = sdk.alias(
    _answer.id, _answer.version, sdk.JsonValue, source_digest=_answer.source_digest
)


class BadReply(sdk.Component[Config, None]):
    lookahead = "1/10"
    deterministic = True

    ask = sdk.Serve(Ask, UncheckedAnswer, reply_port="answer")

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @ask.handler
    def on_ask(self, ctx: sdk.Context, item: sdk.Requested[Ask, sdk.JsonValue]) -> None:
        ctx.reply(item, {"a": "not a number"}, after="1/5")
