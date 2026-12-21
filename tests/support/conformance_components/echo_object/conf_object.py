"""A replier whose request port requires an object: answers with the object's size."""

import awere_sdk as sdk
from fixture_schemas import ConfConfigRoot as Config
from fixture_schemas import ObjAnswerRoot as Answer
from fixture_schemas import ObjAskRoot as Ask


class Echo(sdk.Component[Config, None]):
    lookahead = "1/10"
    deterministic = True

    ask = sdk.Serve(Ask, Answer, reply_port="answer")

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @ask.handler
    def on_ask(self, ctx: sdk.Context, item: sdk.Requested[Ask, Answer]) -> None:
        image = item.value.image
        assert image.media_type == "image/png"
        ctx.reply(
            item,
            Answer(caption=item.value.caption, size=len(image.data)),
            after="1/5",
        )
