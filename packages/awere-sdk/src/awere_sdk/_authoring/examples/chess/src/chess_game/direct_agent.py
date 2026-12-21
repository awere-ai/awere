"""A chess policy that chooses a legal move from the position, a seed and a strategy."""

from dataclasses import dataclass
from hashlib import sha256

import awere_sdk as sdk

from chess_game.schemas import Action, DirectConfig, Observation


@dataclass
class DirectState:
    seed: int
    strategy: str
    think: str


class DirectAgent(sdk.Component[DirectConfig, DirectState]):
    lookahead = "1/10"
    deterministic = True
    retry = "none"

    observation = sdk.In(Observation)
    action = sdk.Out(Action)

    def initialize(self, ctx: sdk.Context, config: DirectConfig) -> DirectState:
        return DirectState(
            seed=config.seed, strategy=config.strategy, think=config.think
        )

    def restore(
        self,
        ctx: sdk.Context,
        config: DirectConfig,
        state: DirectState,
        *,
        previous: DirectConfig,
    ) -> DirectState:
        return self.initialize(ctx, config)

    @observation.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[Observation]) -> None:
        observation = input.value
        moves = observation.legal_moves
        if self.state.strategy == "first":
            move = moves[0]
        elif self.state.strategy == "last":
            move = moves[-1]
        else:
            key = f"{observation.position}|{self.state.seed}".encode()
            move = moves[int.from_bytes(sha256(key).digest()[:8], "big") % len(moves)]
        ctx.emit(self.action, Action(move=move), after=self.state.think)
