"""The examples run end to end with real hosts and pass the component conformance suite."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any
from xml.etree import ElementTree

import chess
import pytest

from examples.__main__ import (
    EXAMPLES,
    HOST_EXAMPLES,
    SDK_SOURCE,
    SOURCE,
    ExampleRun,
    awere,
    awere_sdk,
    check_example,
    example_source,
    jsonl,
    release_path,
    run_example,
    run_spec,
    spec_path,
    summary,
)

SDK_SPECS = [
    ("turn-based", "run-spec.json"),
    ("turn-based", "run-spec-tasks.json"),
    ("simultaneous", "run-spec.json"),
    ("timer-driven", "run-spec.json"),
    ("mixed-timing", "run-spec.json"),
    ("chess", "run-spec.json"),
    ("chess", "run-spec-text.json"),
    ("warehouse", "run-spec.json"),
    ("meeting", "drafts/meeting-setup.json"),
    ("memory-bot", "drafts/memory-bot-setup.json"),
]
SPECS = SDK_SPECS + [(name, "run-spec.json") for name in HOST_EXAMPLES]
IDS = [f"{name}/{spec}" for name, spec in SPECS]


def evidence(result: ExampleRun, instance: str) -> list[Any]:
    return result.records(instance)


def outputs(result: ExampleRun, sender: str) -> list[Any]:
    return [o for o in result.outputs if o["sender"] == sender]


@pytest.fixture(scope="module")
def results(tmp_path_factory: pytest.TempPathFactory) -> dict[str, ExampleRun]:
    base = tmp_path_factory.mktemp("examples")
    return {
        f"{name}/{spec}": run_example(name, base / f"{name}-{spec}", spec)
        for name, spec in SPECS
    }


def test_every_example_is_listed() -> None:
    # `model-bot` has its own integration tests with the `memory-bot` user.
    assert {path.parent.name for path in SDK_SOURCE.glob("*/pyproject.toml")} == {
        *EXAMPLES,
        "model-bot",
    }
    assert {path.parent.name for path in SOURCE.glob("*/run-spec.json")} == {
        *HOST_EXAMPLES,
    }
    assert set(EXAMPLES) == {name for name, _ in SDK_SPECS}


def test_pack_requires_a_safe_destination_and_an_existing_spec(tmp_path: Path) -> None:
    destination = tmp_path / "packed"
    destination.mkdir()
    invocation = [
        sys.executable,
        "-m",
        "examples",
        "turn-based",
        "--pack",
        str(destination),
    ]

    def pack(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*invocation, *args], capture_output=True, text=True, check=False
        )

    for spec in ("missing.json", "../run-spec.json", "conformance.json"):
        failed = pack("--spec", spec)
        assert failed.returncode == 2 and not failed.stdout
        assert not list(destination.iterdir())
    packed = pack("--spec", "run-spec-tasks.json")
    assert packed.returncode == 0, packed.stderr
    assert Path(packed.stdout.strip()) == destination / "run-spec-tasks.json"
    before = (destination / "run-spec-tasks.json").read_bytes()
    failed = pack()
    assert failed.returncode == 2 and "new or empty" in failed.stderr
    assert (destination / "run-spec-tasks.json").read_bytes() == before


@pytest.mark.parametrize(("name", "spec"), SPECS, ids=IDS)
def test_the_example_runs_to_its_end(
    name: str, spec: str, results: dict[str, ExampleRun]
) -> None:
    result = results[f"{name}/{spec}"]
    assert result.state == "succeeded", summary(result)
    assert result.failures == {} and result.hold is None
    assert result.end is not None


@pytest.mark.parametrize(("name", "spec"), SPECS, ids=IDS)
def test_every_host_of_the_example_exits_cleanly(
    name: str, spec: str, tmp_path: Path
) -> None:
    """The command line reports host logs for failed instances only, so the exit status
    of every host is read from the run layer's result, inside the tests."""
    from awere import runs as runs

    study = tmp_path / "study"
    awere("init", study)
    path = spec_path(name, spec)
    package = release_path(path)
    if package is not None:
        awere("install", package, cwd=study)
    document = json.loads(path.read_text())
    if package is not None:
        installed = {}
        for key in list(document["components"]):
            if "." in key:
                short = key.rpartition(".")[2]
                installed[key] = short
                del document["components"][key]
                document["components"][short] = {
                    "path": str(package / "components" / short)
                }
        for subject in [
            *document["instances"].values(),
            *document.get("dynamic_instances", []),
        ]:
            key = subject["component"]
            subject["component"] = installed.get(key, key)
    result = runs.run(
        document,
        tmp_path / "run",
        pool=study / ".awere" / "components",
        base=path.parent,
    )
    assert result.state == "succeeded"
    statuses = {
        instance: [log.exit_status for log in logs]
        for instance, logs in result.logs.items()
    }
    assert statuses and all(
        status == [0] * len(status) and status for status in statuses.values()
    ), statuses


@pytest.mark.parametrize(("name", "spec"), SPECS, ids=IDS)
def test_the_example_is_deterministic(
    name: str, spec: str, results: dict[str, ExampleRun], tmp_path: Path
) -> None:
    again = run_example(name, tmp_path, spec)
    first = results[f"{name}/{spec}"]
    # The whole trajectory, batches included (`read trajectory --batches`).
    assert any(line["part"] == "batches" for line in first.trajectory)
    assert again.trajectory == first.trajectory
    # The order in which instances' records reach the journal depends on wall time;
    # the order of each instance's own records does not.
    for instance in {e["instance"] for e in first.evidence}:
        assert evidence(again, instance) == evidence(first, instance)


def test_turn_based(results: dict[str, ExampleRun]) -> None:
    result = results["turn-based/run-spec.json"]
    assert result.condition == "end_time"
    assert len(outputs(result, "world")) == 6 and len(outputs(result, "agent")) == 5
    first = outputs(result, "agent")[0]
    assert first["value"] == {"agent": "ada", "action": 1, "observed": 0}
    assert [r["thought"] for r in evidence(result, "agent")] == [1, 2, 3, 4, 5, 6]


def test_the_coroutine_agent_behaves_as_the_state_machine_agent(
    results: dict[str, ExampleRun],
) -> None:
    """`TurnBasedTaskAgent` (an async def handler, a task per observation) gives the same
    outputs and evidence as `TurnBasedAgent`; the conformance suite re-executes its tasks at
    its restore points."""
    tasks = results["turn-based/run-spec-tasks.json"]
    plain = results["turn-based/run-spec.json"]
    assert tasks.condition == plain.condition == "end_time"
    for sender in ("world", "agent"):
        assert [(o["value"], o["position"]) for o in outputs(tasks, sender)] == [
            (o["value"], o["position"]) for o in outputs(plain, sender)
        ]
    assert evidence(tasks, "agent") == evidence(plain, "agent")


def test_simultaneous(results: dict[str, ExampleRun]) -> None:
    result = results["simultaneous/run-spec.json"]
    rounds = evidence(result, "world")
    assert [r["round"] for r in rounds] == [1, 2, 3, 4, 5, 6]
    assert all(r["acted"] == {"a": "fast", "b": "slow"} for r in rounds)
    # The fast agent waits for the slow one: it is asked once per round, at the same times.
    fast = [o["position"][0] for o in outputs(result, "fast")]
    slow = [o["position"][0] for o in outputs(result, "slow")]
    assert fast[0] == 200_000_000 and slow[0] == 600_000_000
    assert [s - f for f, s in zip(fast, slow, strict=False)] == [400_000_000] * len(
        slow
    )


def test_timer_driven(results: dict[str, ExampleRun]) -> None:
    result = results["timer-driven/run-spec.json"]
    reports = outputs(result, "agent")
    assert [o["value"] for o in reports] == [
        {"batch": [1, 2], "batches": 1},
        {"batch": [3, 4], "batches": 2},
    ]
    assert [o["position"][0] for o in reports] == [2_200_000_000, 4_200_000_000]
    assert [o["value"]["tick"] for o in outputs(result, "world")] == [1, 2, 3, 4]


def test_mixed_timing(results: dict[str, ExampleRun]) -> None:
    result = results["mixed-timing/run-spec.json"]
    assert [r["at"] for r in evidence(result, "sink")] == ["11", "21", "31"]
    assert [r["at"] for r in evidence(result, "observer")] == ["12", "20", "32"]
    assert [r["sent"] for r in evidence(result, "observer")] == ["10", "20", "30"]


def test_minimal_host_records_its_inputs(results: dict[str, ExampleRun]) -> None:
    result = results["minimal_host/run-spec.json"]
    assert evidence(result, "echo") == [
        {"received": "first"},
        {"received": "second"},
        {"received": "third"},
    ]


def test_minimal_host_is_the_component_init_template(tmp_path: Path) -> None:
    awere("component", "init", "echo", cwd=tmp_path)
    source = example_source("minimal_host")

    def files(directory: Path) -> dict[Path, tuple[bytes, int]]:
        return {
            path.relative_to(directory): (
                path.read_bytes(),
                path.stat().st_mode & 0o111,
            )
            for path in directory.rglob("*")
            if path.is_file()
        }

    for directory in ("echo", "echo-schemas"):
        assert files(source / directory) == files(tmp_path / directory)


def test_minimal_host_passes_component_check_at_grade_one(tmp_path: Path) -> None:
    report = check_example("minimal_host", "echo", work=tmp_path)
    assert report["ok"], report
    assert report["grades"]["subject"]["number"] == 1


def played(result: ExampleRun) -> list[str]:
    return [record["move"] for record in evidence(result, "world")]


@pytest.mark.parametrize("spec", ["run-spec.json", "run-spec-text.json"])
def test_chess_plays_legal_moves_to_mate_or_the_limit(
    spec: str, results: dict[str, ExampleRun]
) -> None:
    result = results[f"chess/{spec}"]
    moves = played(result)
    direct = spec == "run-spec.json"
    assert len(moves) == (7 if direct else 12)
    settings = json.loads(spec_path("chess", spec).read_text())["instances"]["world"][
        "config"
    ]
    board = chess.Board(settings.get("initial_fen", chess.STARTING_FEN))
    for move in moves:
        assert chess.Move.from_uci(move) in board.legal_moves
        board.push_uci(move)
    last = evidence(result, "world")[-1]
    assert board.is_checkmate() == direct
    assert last["result"] == ("1-0" if direct else "1/2-1/2")
    assert last["termination_reason"] == ("checkmate" if direct else "maximum_plies")
    assert result.end is not None
    (end,) = [e for e in result.end["ends"] if e["component"] == "world"]
    assert (end["outcome"], end["reason"]) == ("game_over", last["result"])
    assert result.condition == "end"


def test_the_text_policy_plays_through_the_converter(
    results: dict[str, ExampleRun],
) -> None:
    result = results["chess/run-spec-text.json"]
    assert played(result)[0] == "h2h4"  # white chooses the last of its choices
    requests = outputs(result, "converter")
    assert {o["port"] for o in requests} == {"request", "action"}


def test_warehouse(results: dict[str, ExampleRun]) -> None:
    result = results["warehouse/run-spec.json"]
    final = evidence(result, "world")[-1]
    assert final["tick"] == 19 and final["deliveries"] == 6
    assert final["collisions"] == 0 and final["invalid_actions"] == 0
    statuses = {package["status"] for package in final["packages"].values()}
    assert statuses == {"delivered"}
    assert result.end is not None
    (end,) = [e for e in result.end["ends"] if e["component"] == "world"]
    assert end["outcome"] == "complete" and end["reason"] == "6 deliveries in 19 ticks"


def test_warehouse_views(results: dict[str, ExampleRun]) -> None:
    result = results["warehouse/run-spec.json"]
    target = ("--path", result.document["path"])
    frames = jsonl(awere("read", "views", *target, "--jsonl"))
    assert len(frames) == 19
    for frame, tick in zip(frames, evidence(result, "world"), strict=True):
        assert frame["instance"] == "world"
        assert frame["format_name"] == "warehouse.floor"
        assert frame["format_version"] == 1 and frame["sync"] and frame["gap"] == 0
        data = frame["data"]
        for key in ("tick", "width", "height", "blocked", "deliveries", "packages"):
            assert data[key] == tick[key]
        assert {name: robot["position"] for name, robot in data["robots"].items()} == {
            name: robot["position"] for name, robot in tick["robots"].items()
        }

    command = [sys.executable, "-m", "examples.viewer", *target]
    finished = subprocess.check_output(
        command, cwd=SOURCE.parent, text=True, timeout=60
    )
    followed = subprocess.check_output(
        [*command, "--follow"], cwd=SOURCE.parent, text=True, timeout=60
    )
    assert finished.count("world/warehouse.floor:") == 19
    assert finished.startswith(
        "[   1.00 s] world/warehouse.floor: tick 1, 0/6 delivered\n"
        "........\n.##.###.\nA*B.....\n.##.###.\n......*C\n"
    )
    assert finished.endswith(
        "[  19.00 s] world/warehouse.floor: tick 19, 6/6 delivered\n"
        "B.......\n.##.###.\nA.......\n.##.###.\n.......C\n"
    )
    assert followed == finished + "ended: succeeded\n"


def test_meeting(results: dict[str, ExampleRun]) -> None:
    result = results["meeting/drafts/meeting-setup.json"]
    assert result.condition == "quiescence"
    conversation = evidence(result, "room")
    assert len(conversation) == 8
    assert conversation[4] == {
        "speaker": "ben",
        "text": "I can't do Wednesday. How about Friday?",
    }
    assert conversation[-1] == {"day": "Friday", "messages": 7}
    replies = evidence(results["memory-bot/drafts/memory-bot-setup.json"], "user")
    assert replies[-1] == {"prompt": "What is my name?", "reply": "Ana"}


def test_the_tutorial_changes_only_bens_memory(tmp_path: Path) -> None:
    spec = spec_path("meeting")
    study = tmp_path / "study"
    source = run_spec(spec, study)
    derived = awere(
        "derive",
        source.run_id,
        "cp-1-1",
        "-c",
        spec.parent / "ben-forgets.json",
        "-e",
        study,
        "--json",
    )
    assert '"succeeded"' in derived
    records = jsonl(awere("read", "evidence", "ben-forgets", "-e", study, "--jsonl"))
    assert len(records) == 9
    assert records[1]["record"] == {
        "speaker": "ben",
        "text": "I can't do Wednesday. How about Monday?",
    }
    assert records[-1]["record"] == {"day": "Friday", "messages": 11}
    # The derive recorded the whole configuration; the lineage names what changed.
    lineage = awere("read", "lineage", "ben-forgets", "-e", study)
    assert lineage.splitlines()[-1] == "    ben: memory 10 -> 1"


@pytest.mark.parametrize(
    ("example", "change", "instance", "field", "original_action", "derived_action"),
    [
        ("chess", "first-move", "white", "move", "d5g8", "a1b1"),
        ("warehouse", "robot-waits", "courier_b", "kind", "move", "wait"),
    ],
)
def test_explorer_derives_with_the_changed_config(
    example: str,
    change: str,
    instance: str,
    field: str,
    original_action: str,
    derived_action: str,
    tmp_path: Path,
) -> None:
    """The agent's first action after the checkpoint uses the config from restore()."""
    spec = spec_path(example, f"drafts/{example}-setup.json")
    study = tmp_path / "study"
    source = run_spec(spec, study)
    assert source.state == "succeeded", summary(source)
    derived = json.loads(awere(
        "derive", source.run_id, "cp-1-1", "-c", spec.parent / f"{change}.json",
        "-e", study, "--name", change, "--json",
    ))  # fmt: skip
    assert derived["state"] == "succeeded", derived
    records = jsonl(awere("read", "trajectory", change, "-e", study, "--jsonl"))
    actions = [
        line["record"]
        for line in records
        if line["part"] == "outputs" and line["record"]["sender"] == instance
    ]
    first = actions[0]
    (original,) = [
        action
        for action in outputs(source, instance)
        if action["position"] == first["position"]
    ]
    assert first["port"] == original["port"] == "action"
    assert original["value"][field] == original_action
    assert first["value"][field] == derived_action


def test_the_tutorial_project_passes_its_tests_and_checks(tmp_path: Path) -> None:
    """The finished project, as the tutorial leaves it: its unit tests and `awere-sdk
    check` of both components pass (in a copy, so the checkout stays clean)."""
    project = shutil.copytree(
        example_source("meeting"),
        tmp_path / "meeting",
        ignore=shutil.ignore_patterns("build"),
    )
    environment = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1"}
    report = tmp_path / "meeting-tests.xml"
    tests = subprocess.run(
        (sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "--basetemp", str(tmp_path / "base"), "-o", "junit_family=xunit1",
         "--junitxml", str(report), "tests"),
        cwd=project, env=environment, capture_output=True, text=True, timeout=300,
    )  # fmt: skip
    assert tests.returncode == 0, tests.stdout + tests.stderr
    passed = {
        (case.get("file"), case.get("name"))
        for case in ElementTree.parse(report).iter("testcase")
        if all(
            case.find(outcome) is None for outcome in ("failure", "error", "skipped")
        )
    }
    assert {
        ("tests/test_meeting.py", "test_message_limit"),
        ("tests/test_meeting.py", "test_attendee_remembers"),
    } <= passed
    for component in ("meeting.room:Room", "meeting.attendee:Attendee"):
        assert awere_sdk("check", component, cwd=project).rstrip().endswith("ok")


@pytest.mark.parametrize(
    ("name", "spec"), [case for case in SDK_SPECS if case[1].startswith("run-spec")]
)
def test_the_components_pass_the_component_conformance_suite(
    name: str, spec: str, tmp_path: Path
) -> None:
    # The example's scenario names its run spec: conformance.json beside run-spec.json.
    scenario = "conformance" + spec.removeprefix("run-spec")
    report = check_example(name, scenario, work=tmp_path)
    assert report["ok"], report
    assert set(report["runs"].values()) == {"succeeded"}
    # Nothing is skipped for a reason that an example could remove, except a lookahead of 0.
    skipped = [r for r in report["results"] if r["status"] == "skip"]
    assert all(r["check"] == "lookahead" for r in skipped), report
