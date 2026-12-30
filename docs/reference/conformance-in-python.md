---
description: Write a Python scenario and run it with the AWERE SDK.
---

# Write and run an SDK scenario

A scenario is a short test that tells AWERE what to send your program. Write one in Python and run it with the SDK.

## Scenarios in Python

In an SDK project, the scenarios are Python, in `conformance.py` at the project's root. Each
module-level `sdk.Scenario` exercises one component class:

<!-- file: conformance.py -->
```{.python title="conformance.py"}
"""How `awere-sdk check` exercises each component alone."""

import awere_sdk as sdk
from chess.agent import Agent
from chess.oracle import Oracle
from chess.schemas import AgentConfig, Ask, Board, Move, WorldConfig
from chess.world import World

world = sdk.Scenario(
    World,
    config=WorldConfig(max_turns=2),
    end=3,
    injections=[
        sdk.inject(World.move, Move(source="e2", target="e4"), at=1),
        sdk.inject(World.move, Move(source="e7", target="e5"), at=2),
    ],
    deterministic=True,
)

agent = sdk.Scenario(
    Agent,
    config=AgentConfig(),
    end=2,
    injections=[sdk.inject(Agent.observation, Board(turn=0), at=0)],
)

oracle = sdk.Scenario(
    Oracle,
    config=AgentConfig(),
    end=2,
    requests=[sdk.send_request(Oracle.ask, Ask(prompt="turn 0"), at=0)],
    deterministic=True,
)
```

`sdk.Scenario(Class, *, config, end, injections=(), requests=(), deterministic=False,
run_ending=False, dynamic_group="member", max_instances=3, receivers=())` holds the
members of a package scenario (the dynamic instances' are [here](conformance-scenarios.md#dynamic-instances),
`receivers` [here](conformance-requests.md#a-component-that-directs-its-outputs)): `sdk.inject(Class.port, value,
at=)` is an injection, and `sdk.send_request(Class.serve, value, at=)` a request. Pack writes
it as the package's `conformance.json`, in the development form, and validates its values with
`awere schema validate`. An `sdk.Object` in a request's value becomes a file below
`conformance-objects/`, which `awere component pack` converts as described
[request with an object](conformance-requests.md#a-request-with-an-object); an injection carries no objects
(`scenario_injection_object`). Two scenarios for one class are refused (`scenario_ambiguous`). A
class without a scenario is packed without one. `conformance.py` is never bundled.

The `config` of a scenario is the configuration in the form the class takes. For a class whose
configuration is `sdk.JsonValue` ([the JSON form](schema-values.md#the-json-form)) it is
plain JSON, a `dict` or a `list`, as in `config={"period": 1}`: an instance of the schema class,
`config=WorldConfig(...)`, is refused with `sdk.SchemaError` ("is not a JSON value"). Write the
members out, or use `WorldConfig(...).to_json()`.

SDK scenarios have no `network` argument. For offline network exchanges, pack
the component and write a standalone package scenario with a `network` list
for each route. A run-spec scenario is also a JSON file, which can check several
components wired together. See the [scenario formats](conformance-scenarios.md).

## Checking an SDK component

```bash
awere-sdk check chess.world:World
awere-sdk check chess.agent:Agent --check snapshot_round_trip
awere-sdk check chess.agent:Agent --isolation L2     # in the sandbox of its image
```

The SDK stages package scenarios, which default to `debug`. At that level a
component declaring an `sdk.Image` fails the `run` check with
`image_without_sandbox` unless you pass `--allow-environment-mismatch`.
With `--isolation L2` the component runs in the sandbox. The framework,
requester and stub instance stay outside.
See [conformance checks](conformance-checks.md) for what the report covers.

`awere-sdk check MODULE:CLASS` stages the class as pack does, in a directory of its own below
`build/` (`.stage-` and a random suffix, removed at the end, so two checks of one project at once
do not collide), with the project’s own and needed cached schemas in a staged release. It runs `awere component check` with that release as `--schemas`. It passes
`--check`, `--credential NEED=ENV`, `--seed`, `--timeout`, `--restore-points`, `--thorough`,
`--verbose`, `--work`, `--isolation`, `--backend` and `--allow-environment-mismatch` on unchanged, and prints the failed and the skipped checks with their
reasons (`--verbose`: every check), the suite's summary (how many checks of which instances,
whether the run was checked as deterministic, and how many passed, failed and were skipped),
the package digest, the schema sources, and `ok` or `failed`. It prints each
reported grade summary and any next step. The SDK may phrase the next step
in terms of the Python class declarations.
For example, check the bot from the tutorial.

```bash
--8<-- "docs/tutorial/sessions/7.sh:check"
```

```text
--8<-- "docs/_snippets/out/7-check.txt"
```

[Recorded Tutorial check](https://github.com/awere-ai/awere/blob/main/docs/_snippets/out/7-check.txt)

For example, a zero-lookahead subject gets a skipped lookahead check. The reason tells you why the result is skipped.
Exit 0 means no check failed. Checks may have been skipped. Exit 1 means a
check failed, and exit 2 means the project or component was refused.
Command-line usage errors exit 64.

Specification — [S2 §2.13](../spec/S2-component-model.md#213-sdks-and-conformance), [S3 Ports and compatibility](../spec/S3-ports-and-compatibility.md), [S5 §5.16](../spec/S5-host-protocol.md)
