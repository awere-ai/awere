"""Calls destinations through the mediator's proxy on each tick, with the standard
library's client and the proxy variables the launcher sets, and reports the answers as
evidence. The run spec's config names the URLs, in `name`, separated by spaces; a
word `pause=N` there makes the call at tick N wait three seconds after each answer."""

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field, replace

import awere_sdk as sdk


@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = ""
    """The URLs to call, separated by spaces."""


@dataclass
class State:
    urls: list[str] = field(default_factory=list)
    ticks: int = 0
    pause: int = 0


IMAGE = "sha256:" + "0" * 64
"""Replaced by the digest of the test's image before the component is packed."""


def _state(name: str) -> State:
    words = name.split()
    pause = [int(w.removeprefix("pause=")) for w in words if w.startswith("pause=")]
    urls = [w for w in words if not w.startswith("pause=")]
    return State(urls=urls, pause=pause[0] if pause else 0)


def fetch(url: str) -> list:
    try:
        with urllib.request.urlopen(url, timeout=30) as answer:
            return [answer.status, answer.read().decode("latin-1")]
    except urllib.error.HTTPError as error:
        return [error.code, error.read().decode("latin-1")]
    except Exception as error:
        return [0, repr(error)]


class Caller(sdk.Component[Config, State]):
    deterministic = True
    image = sdk.Image(IMAGE)

    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> State:
        ctx.set_timer(self.tick, after=1)
        return _state(config.name)

    def restore(
        self, ctx: sdk.Context, config: Config, state: State, *, previous: Config
    ) -> State:
        if config.name != previous.name:  # a changed config calls other URLs
            return replace(_state(config.name), ticks=state.ticks)
        return state

    @tick.handler
    def on_tick(self, ctx, event) -> None:
        self.state.ticks += 1
        answers = {}
        for url in self.state.urls:
            answers[url] = fetch(url.format(tick=self.state.ticks))
            if self.state.ticks == self.state.pause:
                time.sleep(3)  # a host killed now has no request in flight
        ctx.evidence({"tick": self.state.ticks, "answers": json.dumps(answers)})
        ctx.set_timer(self.tick, after=1)
