# Data entries and mounts

Bundle data with a component and select a different unit for each run without repacking.

## Declare the entry

[`sdk.Data(mount=...)`](../../reference/api/declarations.md#component-declarations) declares a data entry. Its packaged content comes from the project's directory
`data/<name>/`, which any component of the project may declare:

<!-- file: src/chess/world.py -->
```{.python title="src/chess/world.py"}
--8<-- "docs/_snippets/guides/chess_world.py:declarations"
```

```{.python title="src/chess/world.py"}
--8<-- "docs/_snippets/guides/chess_world.py:handlers"
```

[Full example](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/chess_world.py)

Put the files in `data/openings/` before packing. At the start of each
attempt, `self.openings.path` points to a fresh writable copy. To
keep edits across a restore, [save the directory in the state](files-and-directories.md#files-and-directories-in-the-state).
See [mount modes, names and packing checks](../../reference/api/declarations.md#data-entries-and-mounts).

For data that the experimenter supplies, `script = sdk.Data(mount="script", mode="ro", bound=True)`
declares the directory. The run spec [binds the entry](../projects/install.md#experimenter-data),
and in a handler `self.script.path` is where it is in this run.
The path can change after a restore and between `debug` and L2. Read it where
you use it and keep it out of saved state and messages.

## Data for each unit or arm

A unit is one benchmark case. An arm is one study condition.

For data the component author owns and knows at pack time, bundle all units in one
`sdk.Data(..., mode="ro")` entry. In a sandbox, instances share one read-only unpack;
a configuration member selects the unit for each run. The same selection works at every
isolation level with a relative mount, and the package digest stays the same from unit to
unit. For example, with `data/units/unit-001.json`, `data/units/unit-002.json`, and so on:

```python
import awere_sdk as sdk


@sdk.schema(id="benchmark.config", version="1.0")
class BenchmarkConfig(sdk.Struct):
    unit: str = "unit-001"


class World(sdk.Component[BenchmarkConfig, None]):
    units = sdk.Data(mount="data/units", mode="ro")

    def read_unit(self) -> str:
        return (self.units.path / f"{self.config.unit}.json").read_text()
```

Set the instance's `config` to `{"unit": "unit-002"}` in the run spec. A derived arm
selects another unit with `set_config`; apply the selection in `restore` too if the
component caches it ([configuration at restore](restore-component-state.md#restore)). The lock records the chosen unit.

Whatever is bundled on the agent's side can be read by the agent's code. A configuration
selector does not hide the other units. Hidden answers and grading data belong in the
World or an evaluator, never in a package the agent can read.

## Credentials

Keep credentials out of data entries. For HTTP services declare a
[mediated need](../sandbox/routes-and-credentials.md). For other resources
follow the [plaintext credential precautions](../sandbox/plaintext-credentials.md).
Task keys, decoys and passwords that form part of the experiment travel as
recorded inputs.

Specification — [S2 Component model](../../spec/S2-component-model.md), [S6A Run spec](../../spec/S6A-run-spec-format.md), [S9 Containment](../../spec/S9-containment.md)
