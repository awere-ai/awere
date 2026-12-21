"""Receives documents with objects inside them, holding them for a while.

On its first document it waits for its own timer (`wake_on: timers`), so the
documents of the next 2 s are held: a checkpoint in that time keeps them, with
their objects, in the framework state. When the timer fires it reports each
document (evidence that holds the image object, and the image's size and first
byte on `seen`). `config.at` and `config.marker` make it fail once on that report,
so that a catch-up replays the held documents.
"""

from dataclasses import dataclass, field
from pathlib import Path

import awere_sdk as sdk
from fixture_schemas import ChaosConfigRoot as Config
from fixture_schemas import DocDataRoot as Doc
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class SinkState:
    at: int
    marker: str | None
    held: list[str] = field(default_factory=list)
    reports: int = 0


class Sink(sdk.Component[Config, SinkState]):
    deterministic = True

    doc = sdk.In(Doc)
    seen = sdk.Out(Obs)
    flush = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> SinkState:
        return SinkState(at=config.at, marker=config.marker)

    def restore(
        self, ctx: sdk.Context, config: Config, state: SinkState, *, previous: Config
    ) -> SinkState:
        return state

    @doc.handler
    def on_doc(self, ctx: sdk.Context, input: sdk.Input[Doc]) -> None:
        state = self.state
        if state.reports == 0 and not state.held:
            ctx.wake_on_timers()
            ctx.set_timer(self.flush, after=2)
        state.held.append(input.id)
        self.report(ctx, input.value)

    @flush.handler
    def on_flush(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        ctx.wake_on_any()

    def report(self, ctx: sdk.Context, value: Doc) -> None:
        state = self.state
        state.reports += 1
        if (
            state.reports == state.at
            and state.marker
            and not Path(state.marker).exists()
        ):
            Path(state.marker).write_text("fired")
            raise RuntimeError(f"failing at report {state.reports}")
        image = value.image
        if image is None:  # the image is optional (a derive may replace a document)
            ctx.emit(self.seen, Obs(turn=0, action=0))
            return
        ctx.evidence({"caption": value.caption, "image": image})
        ctx.emit(self.seen, Obs(turn=len(image.data), action=image.data[0]))
