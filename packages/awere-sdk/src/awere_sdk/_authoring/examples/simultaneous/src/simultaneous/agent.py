"""An agent that acts once per round, after thinking for the configured time."""

import awere_sdk as sdk

from simultaneous.schemas import Action, Config, Observation


class SimultaneousAgent(sdk.Component[Config, None]):
    lookahead = "1/10"
    deterministic = True
    retry = "none"

    observation = sdk.In(Observation)
    action = sdk.Out(Action)

    # Its state is empty, and its configuration is kept aside: a restore takes the
    # configuration of the run, so that a derive's set_config applies.
    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        self.config = config

    def restore(
        self, ctx: sdk.Context, config: Config, state: None, *, previous: Config
    ) -> None:
        self.config = config

    @observation.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[Observation]) -> None:
        ctx.emit(
            self.action,
            Action(agent=self.config.agent_id, round=input.value.round),
            after=self.config.think,
        )
