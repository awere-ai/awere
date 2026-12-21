"""Components with the newer authoring forms, run for real through `awere_sdk.runs`: a
component with `json=True` ports and a JSON configuration, and the coroutine
`TurnBasedTaskAgent` (the driver tests do the same in process; these use the real host)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from release_support import scratch_with_release

from awere_sdk import runs, testing

pytestmark = pytest.mark.integration

EXAMPLE = (
    Path(__file__).resolve().parents[1] / "src/awere_sdk/_authoring/examples/turn-based"
)
WORLD = "turn_based.world:TurnBasedWorld"

JSON_AGENT = '''\
"""The turn-based agent with JSON ports and a JSON configuration."""

import awere_sdk as sdk

from turn_based.agent import AgentState
from turn_based.schemas import Action, Config, Observation


class JsonAgent(sdk.Component[sdk.JsonValue, AgentState]):
    lookahead = "1/4"
    deterministic = True
    retry = "none"
    config_schema = Config

    observation = sdk.In(Observation, json=True)
    action = sdk.Out(Action, json=True)

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> AgentState:
        assert isinstance(config, dict)  # a JSON configuration, not a Config
        return AgentState(agent_id=str(config["agent_id"]))

    def restore(
        self,
        ctx: sdk.Context,
        config: sdk.JsonValue,
        state: AgentState,
        *,
        previous: sdk.JsonValue,
    ) -> AgentState:
        assert isinstance(config, dict)
        state.agent_id = str(config["agent_id"])
        return state

    @observation.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[sdk.JsonValue]) -> None:
        assert isinstance(input.value, dict)
        self.state.count += 1
        ctx.evidence({"thought": self.state.count, "seen": input.value["turn"]})
        ctx.emit(
            self.action,
            {
                "agent": self.state.agent_id,
                "action": self.state.count,
                "observed": input.value["turn"],
            },
            after="1/4",
        )
'''


def spec_with(agent: str, agent_id: str, *checkpoints: str) -> dict:
    spec = json.loads((EXAMPLE / "run-spec.json").read_text())
    spec["components"]["agent"]["path"] = f"build/components/{agent}"
    spec["instances"]["agent"]["config"] = {"agent_id": agent_id}
    if checkpoints:
        spec["options"]["checkpoints"] = list(checkpoints)
    return spec


def outputs(
    experiment: runs.Experiment, result: runs.RunResult, *, lineage: bool = False
) -> list[object]:
    return [
        line.record
        for line in experiment.read_trajectory(result, lineage=lineage)
        if line.part == "outputs"
    ]


def evidence(experiment: runs.Experiment, result: runs.RunResult) -> list[object]:
    return [e.record for e in experiment.read_evidence(result)]


def test_a_component_with_json_ports_and_a_json_configuration_runs(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    shutil.copytree(
        EXAMPLE, project, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    (project / "src" / "turn_based" / "json_agent.py").write_text(JSON_AGENT)
    packed = testing.pack(
        project,
        WORLD,
        "turn_based.agent:TurnBasedAgent",
        "turn_based.json_agent:JsonAgent",
        out=project / "build",
    )
    experiment = scratch_with_release(tmp_path, packed)

    plain = experiment.run(
        spec_with("turn-based-agent", "ada", "1"), base=project, name="plain"
    )
    through_json = experiment.run(
        spec_with("json-agent", "ada", "1"), base=project, name="json"
    )
    testing.assert_succeeded(plain)
    testing.assert_succeeded(through_json)

    # The JSON form changes how the component holds its values, not what it sends:
    # the world (class-typed ports) accepts the JSON agent's actions, and the run's
    # outputs are those of the class-typed agent.
    assert through_json.counts.outputs == plain.counts.outputs > 0
    sent = outputs(experiment, through_json)
    assert sent == outputs(experiment, plain)
    assert any(
        isinstance(o, dict) and "ada" in json.dumps(o) for o in sent
    )  # the JSON configuration reached the component
    records = evidence(experiment, through_json)
    assert records and records == evidence(experiment, plain)

    # A restore from a checkpoint and a derive that sets the JSON configuration.
    name = experiment.read_checkpoints(through_json).checkpoints[0].name
    restored = experiment.restore(through_json, name)
    assert restored.state == "succeeded"
    change = {
        "kind": "set_config",
        "instance": "agent",
        "config": {"agent_id": "bob"},
    }
    derived = experiment.derive(
        through_json, name, changes=[change], base=project, name="bob"
    )
    testing.assert_succeeded(derived)
    assert any("bob" in json.dumps(o) for o in outputs(experiment, derived))


def test_the_coroutine_agent_runs_and_restores_through_the_run_layer(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    shutil.copytree(
        EXAMPLE, project, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    packed = testing.pack(
        project,
        WORLD,
        "turn_based.agent:TurnBasedAgent",
        "turn_based.task_agent:TurnBasedTaskAgent",
        out=project / "build",
    )
    experiment = scratch_with_release(tmp_path, packed)
    # The agent thinks for a quarter of a second inside its task: a checkpoint inside
    # that quarter second holds an open task, which a restore re-executes.
    marks = ("1", "9/8", "2")
    plain = experiment.run(
        spec_with("turn-based-agent", "ada", *marks), base=project, name="plain"
    )
    tasks = experiment.run(
        spec_with("turn-based-task-agent", "ada", *marks), base=project, name="tasks"
    )
    testing.assert_succeeded(plain)
    testing.assert_succeeded(tasks)
    assert outputs(experiment, tasks) == outputs(experiment, plain)
    assert evidence(experiment, tasks) == evidence(experiment, plain)

    again = experiment.rerun(tasks, name="again")
    assert outputs(experiment, again) == outputs(experiment, tasks)

    names = [c.name for c in experiment.read_checkpoints(tasks).checkpoints]
    assert len(names) == len(marks)
    for name in names:
        restored = experiment.restore(tasks, name)
        testing.assert_succeeded(restored)
        assert restored.run_id == tasks.run_id
        derived = experiment.derive(tasks, name, name=f"from-{len(name)}-{name[-4:]}")
        testing.assert_succeeded(derived)
        # A derive without changes continues the same trajectory.
        assert outputs(experiment, derived, lineage=True) == outputs(experiment, tasks)


CONFIG_TASK_AGENT = '''\
"""The coroutine agent reading its configuration in the task, before and after the
await: a derive's set_config with a task open takes effect after the await."""

import awere_sdk as sdk

from turn_based.agent import AgentState
from turn_based.schemas import Action, Config, Observation


class ConfigTaskAgent(sdk.Component[Config, AgentState]):
    lookahead = "1/4"
    deterministic = True
    retry = "none"

    observation = sdk.In(Observation)
    action = sdk.Out(Action)

    def initialize(self, ctx: sdk.Context, config: Config) -> AgentState:
        return AgentState(agent_id=config.agent_id)

    def restore(
        self, ctx: sdk.Context, config: Config, state: AgentState, *, previous: Config
    ) -> AgentState:
        return state

    @observation.handler
    async def observe(
        self, ctx: sdk.TaskContext, input: sdk.Input[Observation]
    ) -> None:
        count = self.state.count + 1
        thinker = self.config.agent_id  # read before the await: kept by the task
        ctx.evidence({"thinker": thinker, "seen": input.value.turn})
        await ctx.sleep("1/4")
        ctx.emit(
            self.action,
            Action(agent=self.config.agent_id, action=count, observed=input.value.turn),
        )
        self.state.count = count
'''


def test_a_derive_sets_the_configuration_of_an_open_task_through_awere(
    tmp_path: Path,
) -> None:
    project = tmp_path / "project"
    shutil.copytree(
        EXAMPLE, project, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    (project / "src" / "turn_based" / "config_task_agent.py").write_text(
        CONFIG_TASK_AGENT
    )
    packed = testing.pack(
        project,
        WORLD,
        "turn_based.config_task_agent:ConfigTaskAgent",
        out=project / "build",
    )
    experiment = scratch_with_release(tmp_path, packed)
    # The checkpoint at 1 lies inside the agent's quarter second of thought on turn 2
    # (from 0.8 to 1.05): its task is open, and its evidence, in the executed part,
    # names ada.
    first = experiment.run(
        spec_with("config-task-agent", "ada", "1"), base=project, name="ada"
    )
    testing.assert_succeeded(first)
    [checkpoint] = experiment.read_checkpoints(first).checkpoints
    change = {"kind": "set_config", "instance": "agent", "config": {"agent_id": "bob"}}
    derived = experiment.derive(
        first, checkpoint.name, changes=[change], base=project, name="bob"
    )
    testing.assert_succeeded(derived)

    def actions(result: runs.RunResult) -> list[tuple[str, int]]:
        return [
            (o["value"]["agent"], o["value"]["observed"])
            for o in outputs(experiment, result)
            if isinstance(o, dict) and o["port"] == "action"
        ]

    assert actions(first)[:3] == [("ada", 0), ("ada", 1), ("ada", 2)]
    # The open task's action on turn 2 is the derived run's first output: the derive
    # was accepted, and the name read after the await is the new one.
    assert actions(derived) == [("bob", 2), ("bob", 3), ("bob", 4)]
    # The executed part (the evidence of turn 2, under ada) is not sent again; the
    # tasks after the derive think as bob.
    assert {"seen": 2, "thinker": "ada"} in evidence(experiment, first)
    assert evidence(experiment, derived) == [
        {"seen": turn, "thinker": "bob"} for turn in (3, 4, 5)
    ]
