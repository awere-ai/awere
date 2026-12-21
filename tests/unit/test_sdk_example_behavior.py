"""Exercise the shipped SDK examples and generated projects with the Driver."""

from __future__ import annotations

import importlib
import json
from pathlib import Path
from typing import Any, cast

import awere_sdk as sdk
import pytest
from awere_sdk._authoring.template import init
from awere_sdk.testing import Driver

EXAMPLES = (
    Path(__file__).resolve().parents[2]
    / "packages/awere-sdk/src/awere_sdk/_authoring/examples"
)


def example(name: str, module: str, monkeypatch: pytest.MonkeyPatch) -> Any:
    monkeypatch.syspath_prepend(str(EXAMPLES / name / "src"))
    return importlib.import_module(
        f"{'chess_game' if name == 'chess' else name.replace('-', '_')}.{module}"
    )


def template(kind: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Any:
    project = tmp_path / kind.replace("-", "_")
    init(project, None, None, kind=kind)
    monkeypatch.syspath_prepend(str(project / "src"))
    return importlib.import_module(f"{project.name}.world")


@pytest.mark.parametrize("lookup", [False, True])
def test_tool_world_grades_only_lookup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, lookup: bool
) -> None:
    world = template("tool-use", tmp_path, monkeypatch)
    with Driver(world.World, config=world.Config(max_calls=1)) as driver:
        driver.inject(
            world.World.decision,
            world.Decision(tool="lookup" if lookup else "missing", call_id="call-1"),
            at=2,
        )
        driver.run_until("5/2")
        result = driver.outputs(world.World.observation)[-1].value
        assert result.call_id == "call-1"
        assert result.text == ("42" if lookup else "Unknown tool")
        driver.inject(world.World.decision, world.Decision(answer="42"), at=3)
        driver.run_until(4)
        assert driver.ended is not None
        assert driver.evidence == [
            {"answer": "42", "lookups": int(lookup), "score": float(lookup)}
        ]


@pytest.mark.parametrize(("branch", "count"), [(False, 7), (True, 11)])
def test_meeting_conversation(
    monkeypatch: pytest.MonkeyPatch, branch: bool, count: int
) -> None:
    """Drive the actual components, restoring Ben just after Chloe objects."""
    from contextlib import ExitStack

    room = example("meeting", "room", monkeypatch)
    agent = example("meeting", "attendee", monkeypatch)
    drafts = EXAMPLES / "meeting/drafts"
    spec = json.loads((drafts / "meeting-setup.json").read_text())
    (change,) = json.loads((drafts / "ben-forgets.json").read_text())["changes"]
    assert change["set"] == {"memory": 1}
    changed = {**spec["instances"]["ben"]["config"], **change["set"]}
    with ExitStack() as stack:
        world = stack.enter_context(
            Driver(room.Room, config=room.Limits(), check_restore=True)
        )
        people = {
            name: stack.enter_context(
                Driver(
                    agent.Attendee,
                    config=agent.Schedule.from_json(spec["instances"][name]["config"]),
                    check_restore=True,
                )
            )
            for name in room.ORDER
        }
        world.run_until("1/2")
        for t in range(1, count + 1):
            turn = world.outputs(room.Room.floor)[-1].value
            for person in people.values():
                person.inject(agent.Attendee.listen, turn, at=f"{2 * t - 1}/2")
                person.run_until(t)
            if t == 4 and branch:
                ben = people["ben"]
                people["ben"] = stack.enter_context(
                    ben.restored(
                        ben.capture(), config=agent.Schedule.from_json(changed)
                    )
                )
            speaker = turn.next_speaker
            reply = people[speaker].outputs(agent.Attendee.speak)[-1].value
            world.inject(room.Room.hear, reply, at=t, sender=speaker)
            world.run_until(f"{2 * t + 1}/2")
        records = cast(list[dict[str, Any]], world.evidence)
        assert records[-1] == {"day": "Friday", "messages": count}
        assert records[4]["text"].endswith("Monday?" if branch else "Friday?")


def test_memory_bot_reads_bound_script(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bot = example("memory-bot", "user", monkeypatch)
    (tmp_path / "lines.txt").write_text("My name is Mei.\nWhat is my name?\n")
    with Driver(
        bot.User,
        config=bot.Config(lines=["fallback", "second"], start=2),
        data={"script": tmp_path},
    ) as driver:
        driver.run_until(2)
        assert driver.outputs(bot.User.says)[0].value.text == "My name is Mei."
    (tmp_path / "lines.txt").unlink()
    with Driver(
        bot.User, config=bot.Config(lines=["fallback"]), data={"script": tmp_path}
    ) as driver:
        driver.run_until(2)
        assert driver.outputs(bot.User.says)[0].value.text == "fallback"


def test_model_bot_recording_matches_requests(monkeypatch: pytest.MonkeyPatch) -> None:
    from awere.network.replay import content

    project = EXAMPLES / "model-bot"
    draft = json.loads((project / "drafts/model-recorded.json").read_text())
    from awere.runs.history import open_run, source_recording

    with open_run(EXAMPLES / "model-bot/model-live.awere-run") as history:
        recording = source_recording(history, "openrouter.ai")
    entries = list(recording.entries("openrouter.ai"))
    monkeypatch.setenv("AWERE_NETWORK_BINDINGS", '{"provider":"openrouter.ai"}')
    monkeypatch.setenv("AWERE_MODEL_PROVIDER", "awere-provider-placeholder")

    def network(request: sdk.FetchRequest) -> sdk.Fetched:
        entry = entries.pop(0)
        headers = [
            ("authorization", "Bearer awere-provider-placeholder"),
            ("content-type", "application/json"),
        ]

        def fingerprint(body: bytes) -> str:
            return content(
                ("https", "openrouter.ai", 443),
                "POST",
                "/api/v1/chat/completions",
                headers,
                body,
            )

        assert entry.content == fingerprint(request.body)
        if len(entries) == 2:
            changed = request.body.replace(b"My name is Ana.", b"My name is Jo.")
            assert fingerprint(changed) != entry.content
        assert entry.response is not None
        return sdk.Fetched(200, (), recording.body(cast(Any, entry.response["body"])))

    user = example("memory-bot", "user", monkeypatch)
    model = example("model-bot", "bot", monkeypatch)
    with (
        Driver(
            user.User,
            config=user.Config.from_json(draft["instances"]["user"]["config"]),
        ) as script,
        Driver(
            model.Bot,
            config=model.Config.from_json(draft["instances"]["bot"]["config"]),
            network=network,
        ) as bot,
    ):
        for i in range(3):
            script.run_until(2 * i + 2)
            line = script.outputs(user.User.says)[-1].value
            bot.inject(model.Bot.hears, model.Message(text=line.text), at=i)
            bot.run_until(i)
            answer = bot.outputs(model.Bot.says)[-1].value
            script.inject(user.User.hears, user.Message(text=answer.text), at=2 * i + 2)
        assert not entries


def test_chess_ends_at_a_terminal_start_without_a_move(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = example("chess", "world", monkeypatch)
    with Driver(
        world.ChessWorld,
        config=world.WorldConfig(initial_fen="7K/6q1/6k1/8/8/8/8/8 w - - 0 1"),
    ) as driver:
        driver.run_until(1)
        assert driver.ended is not None
        assert not driver.outputs(world.ChessWorld.white_observation)


def warehouse_config() -> Any:
    return json.loads((EXAMPLES / "warehouse/drafts/warehouse-setup.json").read_text())[
        "instances"
    ]["world"]["config"]


@pytest.mark.parametrize("robot", ["robot-b", "unknown"])
def test_warehouse_action_port_cannot_control_other_robot(
    robot: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    warehouse = example("warehouse", "world", monkeypatch)
    with Driver(
        warehouse.WarehouseWorld,
        config=warehouse.WorldConfig.from_json(warehouse_config()),
    ) as driver:
        driver.inject(
            warehouse.WarehouseWorld.action_a,
            warehouse.Action(
                robot_id=robot,
                kind="move",
                issued_tick=0,
                expires_tick=3,
                direction="north",
            ),
            at="1/2",
        )
        driver.run_until(1)
        evidence = cast(dict[str, Any], driver.evidence[-1])
        assert evidence["invalid_actions"] == 1
        assert evidence["robots"]["robot-b"]["position"] == [2, 2]


def test_seeded_gym_start_makes_goal_reachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    gym = template("gym", tmp_path, monkeypatch)
    with Driver(gym.World, config=gym.Config(seed=0, max_steps=1, goal=3)) as driver:
        driver.inject(gym.World.decision, gym.Decision(choice="jump"), at=2)
        driver.run_until(3)
        assert cast(dict[str, Any], driver.evidence[0])["position"] == 3


def test_warehouse_tick_evidence_includes_state_used_by_future_ticks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warehouse = example("warehouse", "world", monkeypatch)
    with Driver(
        warehouse.WarehouseWorld,
        config=warehouse.WorldConfig.from_json(warehouse_config()),
    ) as driver:
        driver.inject(
            warehouse.WarehouseWorld.action_a,
            warehouse.Action(
                robot_id="robot-a",
                kind="wait",
                issued_tick=0,
                expires_tick=3,
            ),
            at="1/2",
        )
        driver.inject(
            warehouse.WarehouseWorld.action_b,
            warehouse.Action(
                robot_id="robot-b",
                kind="radio",
                issued_tick=0,
                expires_tick=1,
                recipient="robot-a",
                message="greetings",
            ),
            at="1/2",
        )
        driver.run_until(2)
        first, second = cast(list[dict[str, Any]], driver.evidence)
        assert first["robots"]["robot-a"]["hold"]["kind"] == "wait"
        assert first["pending_messages"] == [[2, "robot-b", "robot-a", "greetings"]]
        assert second["robots"]["robot-a"]["inbox"][0]["message"] == "greetings"


def test_warehouse_stationary_robot_stops_a_line_of_three(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    warehouse = example("warehouse", "world", monkeypatch)
    config = warehouse_config()
    robots = config["scenario"]["robots"]
    for x, robot in enumerate(robots):
        robot["position"] = [x, 2]
    world = warehouse.WarehouseWorld
    with Driver(world, config=warehouse.WorldConfig.from_json(config)) as driver:
        for port, robot in zip(
            (world.action_a, world.action_b), robots[:2], strict=True
        ):
            driver.inject(
                port,
                warehouse.Action(
                    robot_id=robot["id"],
                    kind="move",
                    issued_tick=0,
                    expires_tick=3,
                    direction="east",
                ),
                at="1/2",
            )
        driver.run_until(1)
        evidence = cast(dict[str, Any], driver.evidence[-1])
        assert evidence["collisions"] == 1
        for robot in robots:
            assert evidence["robots"][robot["id"]]["position"] == robot["position"]
