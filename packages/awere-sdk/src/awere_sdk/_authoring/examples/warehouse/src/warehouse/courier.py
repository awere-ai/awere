"""A courier: plans one action per observation toward its package, then its destination."""

from dataclasses import dataclass
from typing import Any, cast

import awere_sdk as sdk

from warehouse.schemas import Action, CourierConfig, Observation


@dataclass
class CourierState:
    mode: str
    think: str
    decisions: int = 0


class WarehouseCourier(sdk.Component[CourierConfig, CourierState]):
    lookahead = "1/10"
    deterministic = True
    retry = "none"

    observation = sdk.In(Observation)
    action = sdk.Out(Action)

    def initialize(self, ctx: sdk.Context, config: CourierConfig) -> CourierState:
        return CourierState(mode=config.mode, think=config.think)

    def restore(
        self,
        ctx: sdk.Context,
        config: CourierConfig,
        state: CourierState,
        *,
        previous: CourierConfig,
    ) -> CourierState:
        return CourierState(
            mode=config.mode, think=config.think, decisions=state.decisions
        )

    @observation.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[Observation]) -> None:
        self.state.decisions += 1
        ctx.emit(self.action, self.choose(input.value), after=self.state.think)

    def act(
        self, observation: Observation, kind: str, direction: str | None = None
    ) -> Action:
        tick = observation.tick
        return Action(
            robot_id=observation.robot_id,
            kind=kind,
            issued_tick=tick,
            expires_tick=tick + 3,
            direction=direction,
        )

    def choose(self, observation: Observation) -> Action:
        if self.state.mode == "wait":
            return self.act(observation, "wait")
        tasks = cast(list[dict[str, Any]], observation.tasks)
        task = next((item for item in tasks if item["status"] == "carried"), None)
        if task is None:
            task = next((item for item in tasks if item["status"] == "available"), None)
        if task is None:
            return self.act(observation, "wait")
        current = tuple(observation.position)
        carrying = observation.carrying is not None
        target = tuple(task["destination"] if carrying else task["origin"])
        if current == target:
            return self.act(observation, "drop" if carrying else "pickup")
        # Follow the aisle, turning at a rack. Queue behind a robot rather
        # than trying to squeeze past it in the same tick.
        cells = {
            item["direction"]: item["cell"]
            for item in cast(list[dict[str, Any]], observation.local_sensor)
        }
        directions = []
        if current[1] != target[1]:
            directions.append("south" if current[1] < target[1] else "north")
        if current[0] != target[0]:
            directions.append("east" if current[0] < target[0] else "west")
        for direction in directions:
            obstacle = cells.get(direction)
            if obstacle == "robot":
                break
            if obstacle not in ("blocked", "outside"):
                return self.act(observation, "move", direction)
        return self.act(observation, "wait")
