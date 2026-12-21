"""Drive the shipped studies in process and check every published frame."""

import importlib
import json
from contextlib import ExitStack
from fractions import Fraction
from typing import Any

import pytest
from awere_sdk.testing import Driver

from docs._tools.explorer import ASSETS, EXAMPLES, ROOT

PROJECTS = ROOT / "packages/awere-sdk/src/awere_sdk/_authoring/examples"


def drive(example: str, changed: bool) -> list[dict[str, Any]]:
    project = PROJECTS / example / "drafts"
    setup, edit, _ = EXAMPLES[example]
    spec = json.loads((project / f"{setup}.json").read_text())
    (change,) = json.loads((project / f"{edit}.json").read_text())["changes"]
    cut = Fraction(spec["options"]["checkpoints"][0])
    config = {k: v.get("config", {}) for k, v in spec["instances"].items()}
    package = "warehouse" if example == "warehouse" else "chess_game"
    world = importlib.import_module(f"{package}.world")
    frames = []

    def record(room):
        assert len(frames) + 1 == len(room.evidence)
        frames.append({"t": int(room.now * 10**9), "state": room.evidence[-1]})

    with ExitStack() as stack:

        def make(cls, settings):
            return stack.enter_context(Driver(cls, config=settings))

        def restore(agent, name, cls):
            settings = (
                {**config[name], **change["set"]}
                if changed and change["instance"] == name
                else config[name]
            )
            return stack.enter_context(
                agent.restored(agent.capture(), config=cls.from_json(settings))
            )

        cfg = world.WorldConfig.from_json(config["world"])
        if example == "warehouse":
            courier = importlib.import_module("warehouse.courier")
            cls = world.WarehouseWorld
            room = make(cls, cfg)
            bots = {
                name: make(
                    courier.WarehouseCourier, courier.CourierConfig.from_json(settings)
                )
                for name, settings in config.items()
                if name != "world"
            }
            for tick in range(1, cfg.scenario["maximum_tick"]):
                if tick == cut:
                    bots = {
                        name: restore(agent, name, courier.CourierConfig)
                        for name, agent in bots.items()
                    }
                room.run_until(tick)
                record(room)
                for name, agent in bots.items():
                    view = room.outputs(getattr(cls, "observation_" + name[-1]))[-1]
                    agent.inject(
                        courier.WarehouseCourier.observation, view.value, at=view.time
                    )
                    agent.run_until(tick + Fraction(1, 2))
                    move = agent.outputs(courier.WarehouseCourier.action)[-1]
                    room.inject(
                        getattr(cls, "action_" + name[-1]), move.value, at=move.time
                    )
            room.run_until(cfg.scenario["maximum_tick"])
            record(room)
        else:
            white = importlib.import_module("chess_game.direct_agent")
            black = importlib.import_module("chess_game.tactical_agent")
            room = make(world.ChessWorld, cfg)
            players = {
                "white": (
                    white.DirectAgent,
                    make(
                        white.DirectAgent, white.DirectConfig.from_json(config["white"])
                    ),
                ),
                "black": (
                    black.TacticalAgent,
                    make(
                        black.TacticalAgent,
                        black.TacticalConfig.from_json(config["black"]),
                    ),
                ),
            }
            now = Fraction(0)
            for i in range(cfg.maximum_plies):
                side = "black" if i % 2 else "white"
                room.run_until(now + Fraction(1, 10))
                cls, agent = players[side]
                view = room.outputs(getattr(world.ChessWorld, side + "_observation"))[
                    -1
                ]
                if side == "white" and now - Fraction(7, 10) < cut <= now:
                    agent = restore(agent, side, white.DirectConfig)
                    players[side] = (cls, agent)
                agent.inject(cls.observation, view.value, at=view.time)
                agent.run_until(view.time + Fraction(1, 4))
                action = agent.outputs(cls.action)[-1]
                now = action.time
                room.inject(
                    getattr(world.ChessWorld, side + "_action"), action.value, at=now
                )
                room.run_until(now)
                record(room)
                if room.evidence[-1]["termination_reason"] != "ongoing":
                    break
        return frames


@pytest.mark.parametrize("example", ["warehouse", "chess"])
def test_shipped_story(example: str, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(PROJECTS / example / "src"))
    data = json.loads((ASSETS / f"{example}.json").read_text())
    baseline = drive(example, False)
    branch = drive(example, True)
    cut = data["checkpoint"]["cut"]["time"]
    assert data["frames"]["run"] == baseline
    assert data["frames"]["derive"] == [f for f in branch if f["t"] >= cut]
    original = [f["state"] for f in baseline]
    changed = [f["state"] for f in branch]
    if example == "warehouse":
        assert original[-1]["deliveries"] == 6
        assert changed[-1]["deliveries"] == 2
        assert changed[-1]["robots"]["robot-a"]["position"] == [2, 2]
        assert all(
            row["invalid_actions"] == row["collisions"] == 0
            for row in original + changed
        )
    else:
        assert original[-1]["termination_reason"] == "checkmate"
        assert changed[-1]["termination_reason"] != "checkmate"


def test_castling_and_promotion_preserve_piece_identity() -> None:
    from docs._tools.scenes import board, chess, square

    # Both pieces cross the board on castling. The next move changes
    # the sprite of the same pawn at the far end of its slide.
    positions = [
        ("e8d8", "3k4/8/8/8/8/8/p7/4K2R", "white"),
        ("e1g1", "3k4/8/8/8/8/8/p7/5RK1", "black"),
        ("a2a1q", "3k4/8/8/8/8/8/8/q4RK1", "white"),
    ]
    states = [
        dict(position=fen, move=move, side_to_move=turn, termination_reason="ongoing")
        for move, fen, turn in positions
    ]
    original, castled, promoted = chess(board(), states, -1, False, {})
    assert castled["objects"]["at-e1"] == ("piece-lk", *square("g1"), 0)
    assert castled["objects"]["at-h1"] == ("piece-lr", *square("f1"), 0)
    assert original["objects"]["at-a2"][0] == "piece-dp"
    assert promoted["objects"]["at-a2"] == ("piece-dq", *square("a1"), 0)
