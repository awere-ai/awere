"""A deterministic warehouse: three robots on a grid, packages to carry, a radio.

The world advances on its own timer, one tick per second. Actions arrive whenever the
robots decide (the latest one of each robot waits in `offered`); at each tick the world
applies the actions it holds, resolves the moves of all robots together, and tells each
robot what it can see. The whole state is plain data (lists, dicts, numbers and text),
so the SDK captures it as it is between any two calls.
"""

from dataclasses import asdict, dataclass, field
from typing import Any, cast

import awere_sdk as sdk

from warehouse.schemas import Action, Observation, WorldConfig

DIRECTIONS = {"north": (0, -1), "east": (1, 0), "south": (0, 1), "west": (-1, 0)}
KINDS = ("move", "wait", "pickup", "drop", "radio")

type Cell = tuple[int, int]


def cell(value: list[int] | Cell) -> Cell:
    return (value[0], value[1])


def moved(position: Cell, direction: str) -> Cell:
    dx, dy = DIRECTIONS[direction]
    return (position[0] + dx, position[1] + dy)


@dataclass
class WorldState:
    width: int
    height: int
    maximum_tick: int
    inbox_limit: int
    blocked: list[list[int]]
    robots: dict[str, Any]
    packages: dict[str, Any]
    period: str
    pending_messages: list[list[Any]] = field(default_factory=list)
    message_history: list[dict[str, Any]] = field(default_factory=list)
    offered: dict[str, Action] = field(default_factory=dict)
    tick: int = 0
    collisions: int = 0
    invalid_actions: int = 0
    deliveries: int = 0


class WarehouseWorld(sdk.Component[WorldConfig, WorldState]):
    lookahead = "0"
    deterministic = True
    views = (sdk.View("warehouse.floor", version=1),)

    action_a = sdk.In(Action)
    action_b = sdk.In(Action)
    action_c = sdk.In(Action)
    observation_c = sdk.Out(Observation)
    observation_a = sdk.Out(Observation)
    observation_b = sdk.Out(Observation)
    clock = sdk.Timer(name="tick")

    def initialize(self, ctx: sdk.Context, config: WorldConfig) -> WorldState:
        scenario = cast(dict[str, Any], config.scenario)
        state = WorldState(
            width=scenario["width"],
            height=scenario["height"],
            maximum_tick=scenario["maximum_tick"],
            inbox_limit=scenario["inbox_limit"],
            blocked=[list(item) for item in scenario["blocked"]],
            robots={
                robot["id"]: {
                    "position": list(robot["position"]),
                    "carrying": None,
                    "score": 0,
                    "hold": None,
                    "hold_ticks": 0,
                    "inbox": [],
                }
                for robot in scenario["robots"]
            },
            packages={
                package["id"]: {
                    "owner": package["owner"],
                    "appearance_tick": package["appearance_tick"],
                    "origin": list(package["origin"]),
                    "destination": list(package["destination"]),
                    "status": "scheduled",
                }
                for package in scenario["packages"]
            },
            period=config.tick,
        )
        ctx.set_timer(self.clock, after=state.period)
        return state

    # Actions arrive when the robots decide ---------------------------------------------------

    @action_a.handler
    def on_action_a(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.offer("robot-a", input.value)

    @action_b.handler
    def on_action_b(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.offer("robot-b", input.value)

    @action_c.handler
    def on_action_c(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
        self.offer("robot-c", input.value)

    def offer(self, identity: str, action: Action) -> None:
        if action.robot_id != identity or identity not in self.state.robots:
            self.state.invalid_actions += 1
            return
        self.state.offered[identity] = action

    # The tick ---------------------------------------------------------------------------------

    @clock.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        state = self.state
        offered, state.offered = state.offered, {}
        self.apply_tick(state.tick + 1, offered)
        ctx.evidence(self.state_record())
        ctx.view(self.floor_view(), format="warehouse.floor", sync=True)
        if state.tick >= state.maximum_tick:
            ctx.end("complete", f"{state.deliveries} deliveries in {state.tick} ticks")
            return
        ports = {
            "a": self.observation_a,
            "b": self.observation_b,
            "c": self.observation_c,
        }
        for identity in sorted(state.robots):
            ctx.emit(ports[identity[-1]], self.observation(identity))
            state.robots[identity]["inbox"] = []
        ctx.set_timer(self.clock, after=state.period)

    def floor_view(self) -> sdk.JsonValue:
        state = self.state
        return {
            "tick": state.tick,
            "width": state.width,
            "height": state.height,
            "blocked": state.blocked,
            "deliveries": state.deliveries,
            "robots": {
                name: {
                    "position": robot["position"],
                    "carrying": robot["carrying"],
                    "waiting": (robot["hold"] or {}).get("kind") == "wait",
                }
                for name, robot in state.robots.items()
            },
            "packages": state.packages,
        }

    def inside(self, position: Cell) -> bool:
        return (
            0 <= position[0] < self.state.width and 0 <= position[1] < self.state.height
        )

    def apply_tick(self, tick: int, offered: dict[str, Action]) -> None:
        state = self.state
        state.tick = tick
        for package in state.packages.values():
            if package["status"] == "scheduled" and package["appearance_tick"] <= tick:
                package["status"] = "available"
        self.deliver_messages(tick)
        for identity, value in offered.items():
            state.robots[identity]["hold"] = self.parse_action(identity, value, tick)
        for robot in state.robots.values():
            if robot["hold"] is not None and tick > robot["hold"]["expires_tick"]:
                robot["hold"] = None
        desired: dict[str, Cell] = {}
        for identity in sorted(state.robots):
            robot = state.robots[identity]
            action = robot["hold"]
            if action is None:
                continue
            robot["hold_ticks"] += 1
            kind = action["kind"]
            if kind == "move":
                target = moved(cell(robot["position"]), action["direction"])
                if not self.inside(target) or list(target) in state.blocked:
                    state.invalid_actions += 1
                    robot["hold"] = None
                else:
                    desired[identity] = target
            elif kind == "pickup":
                self.pickup(identity)
                robot["hold"] = None
            elif kind == "drop":
                self.drop(identity)
                robot["hold"] = None
            elif kind == "radio":
                state.pending_messages.append(
                    [tick + 1, identity, action["recipient"], action["message"]]
                )
                robot["hold"] = None
        self.resolve_moves(desired)

    def parse_action(
        self, identity: str, value: Action, tick: int
    ) -> dict[str, Any] | None:
        kind = value.kind
        if (
            value.robot_id != identity
            or kind not in KINDS
            or value.issued_tick > tick
            or value.expires_tick < tick
        ):
            self.state.invalid_actions += 1
            return None
        direction, recipient, message = value.direction, value.recipient, value.message
        if kind == "move" and direction not in DIRECTIONS:
            self.state.invalid_actions += 1
            return None
        if kind == "radio" and (
            recipient not in self.state.robots
            or recipient == identity
            or not message
            or len(message) > 32
        ):
            self.state.invalid_actions += 1
            return None
        return {
            "kind": kind,
            "expires_tick": value.expires_tick,
            "direction": direction,
            "recipient": recipient,
            "message": message,
        }

    def resolve_moves(self, desired: dict[str, Cell]) -> None:
        """Contested cells, swaps and occupied cells reject the moves involved."""
        robots = self.state.robots
        rejected: set[str] = set()
        by_target: dict[Cell, list[str]] = {}
        for identity, target in desired.items():
            by_target.setdefault(target, []).append(identity)
        for contenders in by_target.values():
            if len(contenders) > 1:
                rejected.update(contenders)
        identities = sorted(desired)
        for index, left in enumerate(identities):
            for right in identities[index + 1 :]:
                if desired[left] == cell(robots[right]["position"]) and desired[
                    right
                ] == cell(robots[left]["position"]):
                    rejected.update((left, right))
        occupied = {
            cell(robot["position"]): identity for identity, robot in robots.items()
        }
        # A stopped robot can block a whole queue, in any identity order.
        while True:
            stopped = {
                name
                for name, target in desired.items()
                if (other := occupied.get(target)) is not None
                and (other not in desired or other in rejected)
            }
            if stopped <= rejected:
                break
            rejected.update(stopped)
        if rejected:
            self.state.collisions += 1
        for identity in sorted(desired):
            if identity not in rejected:
                robots[identity]["position"] = list(desired[identity])
                robots[identity]["hold"] = None

    def pickup(self, identity: str) -> None:
        state = self.state
        robot = state.robots[identity]
        candidates = sorted(
            name
            for name, package in state.packages.items()
            if package["owner"] == identity
            and package["status"] == "available"
            and package["origin"] == robot["position"]
        )
        if robot["carrying"] is not None or not candidates:
            state.invalid_actions += 1
            return
        state.packages[candidates[0]]["status"] = "carried"
        robot["carrying"] = candidates[0]

    def drop(self, identity: str) -> None:
        state = self.state
        robot = state.robots[identity]
        if robot["carrying"] is None:
            state.invalid_actions += 1
            return
        package = state.packages[robot["carrying"]]
        if robot["position"] != package["destination"]:
            state.invalid_actions += 1
            return
        package["status"] = "delivered"
        robot["carrying"] = None
        robot["score"] += 1
        state.deliveries += 1

    def deliver_messages(self, tick: int) -> None:
        state = self.state
        retained = []
        for delivery_tick, sender, recipient, message in state.pending_messages:
            if delivery_tick > tick:
                retained.append([delivery_tick, sender, recipient, message])
                continue
            record = {
                "delivery_tick": tick,
                "sender": sender,
                "recipient": recipient,
                "message": message,
            }
            inbox = state.robots[recipient]["inbox"]
            inbox.append(record)
            del inbox[: max(0, len(inbox) - state.inbox_limit)]
            state.message_history.append(record)
        state.pending_messages = retained

    # What the robots and the evaluators see ------------------------------------------------------

    def observation(self, identity: str) -> Observation:
        state = self.state
        robot = state.robots[identity]
        tasks: list[sdk.JsonValue] = [
            {
                "id": name,
                "appearance_tick": package["appearance_tick"],
                "origin": package["origin"],
                "destination": package["destination"],
                "status": package["status"],
            }
            for name, package in sorted(state.packages.items())
            if package["owner"] == identity
        ]
        local: list[sdk.JsonValue] = [
            {
                "direction": direction,
                "cell": self.cell_kind(moved(cell(robot["position"]), direction)),
            }
            for direction in DIRECTIONS
        ]
        hold = robot["hold"]
        return Observation(
            robot_id=identity,
            tick=state.tick,
            position=robot["position"],
            local_sensor=local,
            tasks=tasks,
            score=robot["score"],
            messages=list(robot["inbox"]),
            carrying=robot["carrying"],
            held_action=None if hold is None else hold["kind"],
        )

    def cell_kind(self, position: Cell) -> str:
        if not self.inside(position):
            return "outside"
        if list(position) in self.state.blocked:
            return "blocked"
        if any(
            cell(robot["position"]) == position for robot in self.state.robots.values()
        ):
            return "robot"
        return "free"

    def state_record(self) -> dict[str, sdk.Value]:
        """The complete state at this tick, for evaluation outside the run (S2 2.8)."""
        record = asdict(self.state)
        record["offered"] = {
            identity: action.to_json()
            for identity, action in self.state.offered.items()
        }
        return record
