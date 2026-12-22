---
description: Drive a component in process and assert on the messages and state produced by your test inputs.
---

# Test a component

Test one program at a time in Python. Give it messages, check its replies and see what it remembers after a restart.

## The test driver

Install pytest in the project's environment with `uv add --dev pytest`.
In an activated pip environment, use `python -m pip install pytest`.
The AWERE packages leave pytest as a separate test dependency.

Put this test in `tests/` of a `chess` project using the [chess schemas](../components/schemas-and-config.md#schema-classes),
[agent and oracle](../components/requests-and-replies.md) and
[World with packaged data](../state/packaged-data.md#declare-the-entry).
For the openings fixture, put two lines, such as `e2e4` and `d2d4`, in
`data/openings/book.txt`. From the project root, run `pytest tests/test_chess.py`.

<!-- file: tests/test_chess.py -->
```{.python title="tests/test_chess.py"}
from awere_sdk.testing import Driver
from chess.agent import Agent
from chess.oracle import Oracle
from chess.schemas import AgentConfig, Answer, Ask, Board, Move, Over, WorldConfig
from chess.world import World

def test_world_answers_moves_and_ends() -> None:
    with Driver(World, config=WorldConfig(max_turns=2)) as d:
        d.inject(World.move, Move(source="e2", target="e4"), at=1)
        d.inject(World.move, Move(source="e7", target="e5"), at=2)
        d.run_until(3)
        assert [o.value.turn for o in d.outputs(World.observation)] == [0, 1, 2]
        assert isinstance(d.outputs(World.observation)[-1].value, Over)
        assert d.evidence == [{"openings": 2}]
        assert d.ended is not None and d.ended.outcome == "done"
        assert d.restored(d.capture()).snapshot() == d.snapshot()

def test_agent_asks_and_moves() -> None:
    with Driver(Agent, config=AgentConfig()) as d:
        d.inject(Agent.observation, Board(turn=0), at=0)
        d.run_until(1)
        (sent,) = d.requests(Agent.ask)
        assert sent.value == Ask(prompt="turn 0")
        d.reply(sent, Answer(text="e2e4"), at=1)
        d.run_until(2)
        assert [o.value for o in d.outputs(Agent.move)] == [
            Move(source="e2", target="e4")
        ]

def test_oracle_replies() -> None:
    with Driver(Oracle, config=AgentConfig()) as d:
        sent = d.request(Oracle.ask, Ask(prompt="turn 0"), at=0)
        d.run_until(1)
        assert [r.value.text for r in d.replies(sent)] == ["e2e4"]
```

A round trip compares what a capture keeps: `snapshot()`, which is `self.state` unless the
component overrides `snapshot()`.

Pass class-level declarations such as `World.move` to the driver.
See [driver arguments and methods](../../reference/api/testing.md#driver-arguments-and-methods).
To check real hosts and connections, [write a scenario](../../reference/conformance-in-python.md)
and [run conformance checks](../../reference/conformance-checks.md).

- [Test routes and tasks in process](test-routed-code.md)

Specification — [S2 §2.13](../../spec/S2-component-model.md#213-sdks-and-conformance), [S5 Host protocol](../../spec/S5-host-protocol.md), [S9 Containment](../../spec/S9-containment.md)
