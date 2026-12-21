"""Emits a document with objects inside it every second (S5 5.7.2).

The value holds an image object at `/image`, another at `/gallery/a~1b` (the key
`a/b`) and, in the portable `note`, a map that only looks like an object reference:
exact data, which names no object.
"""

from dataclasses import dataclass

import awere_sdk as sdk
from fixture_schemas import DocDataRoot as Doc
from fixture_schemas import ExampleConfigRoot as Config

LOOKALIKE = {"digest": "sha256:" + "9" * 64, "media_type": "image/png", "size": 1}


@dataclass
class SourceState:
    n: int = 0


class Source(sdk.Component[Config, SourceState]):
    lookahead = "1/10"
    deterministic = True

    doc = sdk.Out(Doc)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> SourceState:
        ctx.set_timer(self.tick, after=1)
        return SourceState()

    def restore(
        self, ctx: sdk.Context, config: Config, state: SourceState, *, previous: Config
    ) -> SourceState:
        return state

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        self.state.n += 1
        n = self.state.n
        image = sdk.Object(bytes([n]) * 3000, "image/png")
        thumb = sdk.Object(b"thumb-%d" % n, "image/png")
        ctx.emit(
            self.doc,
            Doc(
                caption=f"doc {n}",
                image=image,
                gallery={"a/b": thumb},
                note={"looks": LOOKALIKE},
            ),
            after="1/10",
        )
        ctx.set_timer(self.tick, after=1)
