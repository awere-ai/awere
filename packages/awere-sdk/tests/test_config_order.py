"""A configuration is a canonical JSON value: its maps are unordered, so every entry
point of the engine holds it with the map keys in canonical order, as a host delivers
it. A task that reads the order of a map after an await sees one order whether or not
the run was restored in between."""

from __future__ import annotations

import json
import shutil
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest
from engine_support import AnyValue
from release_support import scratch_with_release

import awere_sdk as sdk
from awere_sdk import testing
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.testing import Driver

LEVELS = sdk.alias("order.levels", "1.0", dict[str, int])


@sdk.schema(id="order.text", version="1.0")
class Text(sdk.Struct):
    text: str


class Orderly(sdk.Component[sdk.JsonValue, list[str]]):
    """Keeps the order of its configuration's keys at the start of a task, and emits
    it after an await."""

    deterministic = True
    config_schema = LEVELS
    question = sdk.In(Text)
    ask = sdk.Request(Text, Text)
    answer = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> list[str]:
        return list(cast(dict[str, int], config))

    @question.handler
    async def on_question(self, ctx: sdk.TaskContext, input: sdk.Input[Text]) -> None:
        kept = tuple(cast(dict[str, int], self.config))
        await ctx.call(self.ask, Text(text="q"), after=1)
        ctx.emit(
            self.answer,
            Text(
                text=f"{','.join(kept)}/{','.join(cast(dict[str, int], self.config))}"
            ),
        )


def _answer(d: Driver[Any, Any]) -> list[tuple[str, Fraction]]:
    return [(o.value.text, o.time) for o in d.outputs(Orderly.answer)]


def _finish(d: Driver[Any, Any]) -> None:
    [sent] = d.requests(Orderly.ask)
    d.reply(sent, Text(text="r"), at=5)
    d.run()


def _configs(d: Driver[Any, Any]) -> dict[str, Any]:
    entry = d.capture().entries["sdk"]
    assert isinstance(entry, wire.SnapshotEntryJson)
    return cast(dict[str, Any], entry.value)["tasks"]["configs"]


def test_the_driver_holds_a_configuration_in_canonical_order() -> None:
    with Driver(Orderly, config={"b": 2, "a": 1}) as d:
        assert d.state == ["a", "b"]
        assert list(d._engine.component.config) == ["a", "b"]
        assert list(d._engine.state.config) == ["a", "b"]
        # The held configurations of the log are canonical too.
        d.inject(Orderly.question, Text(text="x"), at=1)
        d.run()
        [held] = _configs(d).values()
        assert list(held) == ["a", "b"]


def test_a_restore_with_an_equal_configuration_in_another_order() -> None:
    """Across two restores, the task keeps the order before the await, and the
    restored runs agree with the uninterrupted one."""
    with (
        Driver(Orderly, config={"b": 2, "a": 1}) as d,
        Driver(Orderly, config={"b": 2, "a": 1}) as reference,
    ):
        for driver in (d, reference):
            driver.inject(Orderly.question, Text(text="x"), at=1)
            driver.run()
        first = d.restored(d.capture(), config={"a": 1, "b": 2})
        second = first.restored(first.capture())
        assert list(next(iter(_configs(second).values()))) == ["a", "b"]
        for driver in (second, reference):
            _finish(driver)
        assert _answer(reference) == [("a,b/a,b", Fraction(5))]
        assert _answer(second) == _answer(reference)


def test_a_restore_keeps_the_recorded_configuration_of_an_open_task() -> None:
    with Driver(Orderly, config={"a": 1, "b": 2}) as d:
        d.inject(Orderly.question, Text(text="x"), at=1)
        d.run()
        derived = d.restored(d.capture(), config={"b": 2, "a": 1})
        [task] = _tasks(derived)["open"]
        assert task["switches"] == []  # an equal configuration is no switch
        assert [list(held) for held in _configs(derived).values()] == [["a", "b"]]


def _tasks(d: Driver[Any, Any]) -> dict[str, Any]:
    entry = d.capture().entries["sdk"]
    assert isinstance(entry, wire.SnapshotEntryJson)
    return cast(dict[str, Any], entry.value)["tasks"]


# The real host ------------------------------------------------------------------------

EXAMPLE = (
    Path(__file__).resolve().parents[1] / "src/awere_sdk/_authoring/examples/turn-based"
)
WORLD = "turn_based.world:TurnBasedWorld"

ORDER_AGENT = '''\
"""The turn-based agent with a JSON configuration whose map order it reports."""

import awere_sdk as sdk

from turn_based.agent import AgentState
from turn_based.schemas import Action, LEVELS, Observation


class OrderAgent(sdk.Component[sdk.JsonValue, AgentState]):
    lookahead = "1/4"
    deterministic = True
    retry = "none"
    config_schema = LEVELS

    observation = sdk.In(Observation, json=True)
    action = sdk.Out(Action, json=True)

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> AgentState:
        return AgentState(agent_id="ada")

    @observation.handler
    def observe(self, ctx: sdk.Context, input: sdk.Input[sdk.JsonValue]) -> None:
        assert isinstance(input.value, dict)
        self.state.count += 1
        ctx.evidence({"order": list(self.config)})
        ctx.emit(
            self.action,
            {"agent": "ada", "action": self.state.count, "observed": input.value["turn"]},
            after="1/4",
        )
'''


@pytest.mark.integration
def test_a_component_sees_canonical_key_order_through_a_real_run(
    tmp_path: Path,
) -> None:

    project = tmp_path / "project"
    shutil.copytree(
        EXAMPLE, project, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    schemas = project / "src" / "turn_based" / "schemas.py"
    schemas.write_text(
        schemas.read_text()
        + '\n\nLEVELS = sdk.alias("turn-based.levels", "1.0", dict[str, int])\n'
    )
    (project / "src" / "turn_based" / "order_agent.py").write_text(ORDER_AGENT)
    packed = testing.pack(
        project,
        WORLD,
        "turn_based.agent:TurnBasedAgent",
        "turn_based.order_agent:OrderAgent",
        out=project / "build",
    )
    experiment = scratch_with_release(tmp_path, packed)
    spec = json.loads((EXAMPLE / "run-spec.json").read_text())
    spec["components"]["agent"]["path"] = "build/components/order-agent"
    spec["instances"]["agent"]["config"] = {"zeta": 1, "alpha": 2, "mid": 3}
    result = experiment.run(spec, base=project, name="order")
    testing.assert_succeeded(result)
    records = [e.record for e in experiment.read_evidence(result)]
    assert records
    assert all(r == {"order": ["alpha", "mid", "zeta"]} for r in records), records


class Configured(sdk.Component[sdk.JsonValue, int]):
    config_schema = AnyValue

    def initialize(self, ctx: sdk.Context, config: sdk.JsonValue) -> int:
        return 10 if config is True else 20


@pytest.mark.parametrize(("before", "after"), [(True, 1), (1, 1.0)])
def test_default_restore_compares_canonical_config(
    before: sdk.JsonValue, after: sdk.JsonValue
) -> None:
    with (
        Driver(Configured, config=before) as driver,
        pytest.raises(sdk.AuthorError, match="configuration changed"),
    ):
        driver.restored(driver.capture(), config=after)


def test_default_restore_accepts_recorded_json_null() -> None:
    with Driver[sdk.JsonValue, int](Configured, config=None) as driver:
        driver.restored(driver.capture())


class Nullable(Configured):
    def restore(
        self,
        ctx: sdk.Context,
        config: sdk.JsonValue,
        state: int,
        *,
        previous: sdk.JsonValue,
    ) -> int:
        return 41 if config is None else 42


def test_driver_can_derive_to_explicit_null() -> None:
    with Driver[sdk.JsonValue, int](Nullable, config=True) as driver:
        restored = driver.restored(driver.capture(), config=None)
        assert restored.state == 41
