"""Objects: a request that holds one inside it, answered with a value that is one."""

from dataclasses import dataclass

import awere_sdk as sdk
from features.schemas import Blob, Config, Picture


@dataclass
class PicturesState:
    seen: int = 0
    last: sdk.Object | None = None


class Pictures(sdk.Component[Config, PicturesState]):
    deterministic = True
    lookahead = "1/10"

    pictures = sdk.Serve(Picture, Blob, reply_port="blobs")

    def initialize(self, ctx: sdk.Context, config: Config) -> PicturesState:
        return PicturesState()

    @pictures.handler
    def on_picture(
        self, ctx: sdk.Context, request: sdk.Requested[Picture, sdk.Object]
    ) -> None:
        self.state.seen += 1
        self.state.last = request.value.image
        data = request.value.caption.encode() + request.value.image.data
        ctx.reply(request, sdk.Object(data), after="1/10")
        ctx.evidence({"caption": request.value.caption, "image": request.value.image})
