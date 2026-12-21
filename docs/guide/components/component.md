# A component in full

Create an SDK project and write a World and an agent with typed ports.

## The project

`awere-sdk init PROJECT` writes a project that passes `awere-sdk check` and `pytest` as it is:

```text title="Project layout"
chess/                          the project; its name is the Python package's name
  pyproject.toml                dependencies = ["awere-sdk==X.Y.Z"], and [tool.awere-sdk]
  src/chess/__init__.py
  src/chess/schemas.py          the project's own schemas: observation, action, config
  src/chess/chess.py            the first component, class Chess
  conformance.py                a scenario per component, for awere-sdk check
  tests/test_chess.py           a unit test with the driver
  .gitignore                    build/, __pycache__/, .venv/, *.egg-info/
```

Keep your own schemas in `src/<package>/schemas.py` or the `schemas/` package.
Commit the generated bindings in `external/`. Use `awere-sdk add NAME` to add
a component, its configuration, test and scenario. See [project layout](../../reference/cli/awere-sdk.md#project-layout).

## A minimal agent

In a project created with `awere-sdk init chess`, append the settings class
to `src/chess/schemas.py` and write the component in `src/chess/agent.py`.
The agent sets one timer and records that it fired.

```python title="src/chess/schemas.py"
@sdk.schema(id="chess.settings")
class Settings(sdk.Struct):
    pass
```

```python title="src/chess/agent.py"
import awere_sdk as sdk
from chess.schemas import Settings


class Agent(sdk.Component[Settings, None]):
    wake = sdk.Timer()

    def initialize(self, ctx, config):
        ctx.set_timer(self.wake, at=1)

    @wake.handler
    def report(self, ctx, event):
        ctx.evidence({"ready": True})
```

From the project directory, pack it with `awere-sdk pack --component chess.agent:Agent`.

## A World and an agent

This is the World of the `turn-based` example, complete:

<!-- blacken-docs:off -->
```python
--8<-- "packages/awere-sdk/src/awere_sdk/_authoring/examples/turn-based/src/turn_based/world.py"
```
<!-- blacken-docs:on -->

[Full World source](https://github.com/awere-ai/awere/blob/main/packages/awere-sdk/src/awere_sdk/_authoring/examples/turn-based/src/turn_based/world.py)

The first agent block has the declarations, `initialize` and `restore`. The second continues the class with its handler.

<!-- blacken-docs:off -->
```{.python title="src/turn_based/agent.py"}
--8<-- "docs/_snippets/guides/turn_agent.py:setup"
```

```{.python title="src/turn_based/agent.py"}
--8<-- "docs/_snippets/guides/turn_agent.py:handler"
```

[Full agent source](https://github.com/awere-ai/awere/blob/main/packages/awere-sdk/src/awere_sdk/_authoring/examples/turn-based/src/turn_based/agent.py)
<!-- blacken-docs:on -->

Their schemas are classes in `src/turn_based/schemas.py` (see [schemas](schemas-and-config.md)).
A component class names two types: `sdk.Component[Config, State]`. `Config` is the schema
class of its configuration. `State` is the type of `self.state`, which a snapshot captures
(see [state](../state/index.md)). The other declarations are attributes of the class.

## Converting between representations

A separate captioning component makes the cost and errors of image-to-text
conversion part of the study. For an exact text rendering, the World can supply
both representations. When perception is part of the Agent's design, the Agent
can perform the conversion itself. See [S3 §3.7](../../spec/S3-ports-and-compatibility.md#37-converters) for scheduling a separate converter.

## Declarations

Declare each input with `sdk.In(T)` and output with
`sdk.Out(T)`, using a schema root for `T`. Reserve `config` and `state` for the
SDK. To use one of those names on the wire, give the attribute another name
and pass `name=` to the declaration.

Leave `retry` unset to use the planning default. It is `none` for any
component that omits `deterministic` or sets it to `False`, and `single_step`
otherwise. See [Retries](../runs/failures.md#retries).

Pack reads the [declarations and class defaults](../../reference/api/declarations.md#component-declarations)
to build the manifest. Register a handler for each incoming event.

- [Implement component handlers](component-handlers.md)
- [Send requests and reply to them](requests-and-replies.md)

## Other languages

To run a component without the SDK, [implement the host protocol](../../reference/own-host.md)
and [prepare a development directory](development-directories.md).

Specification — [S2 Component model](../../spec/S2-component-model.md), [S3 Ports and compatibility](../../spec/S3-ports-and-compatibility.md)
