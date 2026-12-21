# Start from a template

Move an existing loop into a World, moderator or environment adapter. The SDK
supplies a project skeleton, test and conformance scenario, and the interactive
templates can also save a run spec in an experiment.

<details class="awere-output" markdown="1">
<summary><code>awere-sdk init --list-templates</code> and invalid-template output</summary>

```console
--8<-- "docs/_sessions/migrate/templates.txt:kinds"
```

</details>

Choose `turn-based` for discrete choices, `dialogue` for scripted messages,
`tool-use` for tool calls or `gym` for an environment adapter. Start with
`blank` for a single component. See [template files and grade targets](../../reference/cli/awere-sdk.md#project-templates).

The `gym` World snapshots the seed and action history. Restore reconstructs the
environment by applying the actions again. This requires a deterministic environment
for the same seed and actions. Restore takes O(N) steps for an N-action prefix.
Applying them again at many checkpoints can cost O(N²) steps in total. If your environment
can serialize its state, store that state in `self.state` instead.

## Scaffold a project in an experiment

```console
--8<-- "docs/_sessions/migrate/templates.txt:scaffold"
```

Start in `src/game/world.py` and `src/game/schemas.py`. The World has places to
edit the game logic. The config demonstrates `sdk.Min`, a ratio and
`check_config`. Adapt `tests/test_world.py` to test your World with
`Driver(check_restore=True)`, and update `conformance.py` so SDK checks exercise
your component. See [Test a component](../testing/test-a-component.md).

`pyproject.toml` declares the release name and its Python component entries.
The template saves `study-setup` and any `swap-agent` change set in `game-study/`.
Edit the JSON in `game-study/drafts/` and use `awere add` to update the saved copies.

Pack the release in `game/` and install it from `game-study/`. Pack uses kebab case
for component names, so `World` becomes `world` and `Agent` becomes `agent`.

<details class="awere-output" markdown="1">
<summary><code>awere-sdk pack</code> and <code>awere install game/build</code> output</summary>

```console
--8<-- "docs/_sessions/migrate/templates.txt:pack"
```

</details>

Plan `study-setup` from `game-study/`. The spec’s
component keys already give the installed names and versions.

```console
--8<-- "docs/_sessions/migrate/templates.txt:plan"
```

Use the same named spec to [run the experiment](../runs/plan-and-run.md). The
`swap-agent` change set lets you [derive an arm](../runs/restore-derive-rerun.md)
with different settings for the project’s agent. Debug is useful while editing the World. For claims
of re-execution and continuation, see [Component grades](../components/grades.md) and [Containment levels and checks](../sandbox/containment.md).

Outside an experiment, SDK init writes the component project and tells you
that the template's run spec needs an experiment. Calling it with no template
gives you a blank project.

<details class="awere-output" markdown="1">
<summary><code>awere-sdk init</code> outside an experiment</summary>

```console
--8<-- "docs/_sessions/migrate/templates.txt:outside"
```

</details>

## Use an agent from another project

Each template declares its messages in `schemas.py`. A component from
another project can take part when its ports use compatible schemas.
For an example, install [model-bot](https://github.com/awere-ai/awere/tree/main/packages/awere-sdk/src/awere_sdk/_authoring/examples/model-bot)
and the sandbox release of `memory-bot.user@0.2.0`. From the
experiment generated for model-bot, import the source run and start the
recorded conversation.

```bash
awere import model-bot/model-live.awere-run
awere run drafts/model-recorded.json
```

Keep the inputs, model and route settings used in the recording.
See [Record and reuse replies](../sandbox/recorded-replies.md).

[Specification · SDK projects](../../spec/S12-sdk-projects.md)
