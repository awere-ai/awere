# Turn-based

A world and an agent take turns. The world's first observation comes from a timer at 0;
the agent thinks for a quarter of a second and acts; the world answers with the next
observation. The run ends at 2 s.

* `TurnBasedWorld`: a timer handler and the `action` handler; its state is the turn.
* `TurnBasedAgent`: writes an evidence record for every observation (specification S2 §2.8); its `restore`
  takes the agent's name from the run's configuration, so a derive's `set_config` applies.
* `TurnBasedTaskAgent`: the same agent in the coroutine style. Its handler is `async def`, so
  each observation starts a task that thinks with `await ctx.sleep("1/4")` and then acts
  (see the [tasks guide](https://awere.dev/latest/guide/time/tasks/)). `run-spec-tasks.json` runs it in
  place of `TurnBasedAgent`, with the same outputs and evidence.
* The run spec sets the end time with `options.end.logical_end`.

`awere-sdk example turn-based DIR` saves the run specs `turn-based-setup` and `turn-based-tasks`
in the experiment `DIR`. From there, pack and install the components,
then run the study and read its evidence.

```sh
awere-sdk pack turn-based
awere install turn-based/build/
awere run turn-based-setup
awere read evidence turn-based-setup
```

## The project

From the experiment, enter `turn-based/` to check the components.
The example is an SDK project (`pyproject.toml` with `[tool.awere-sdk]`):

| File | What it is |
|---|---|
| `src/turn_based/schemas.py` | the example's own schemas, Python classes; `awere-sdk pack` includes them in the release in `build/` |
| `src/turn_based/world.py` | `TurnBasedWorld`, packed as `build/components/turn-based-world` |
| `src/turn_based/agent.py` | `TurnBasedAgent`, packed as `build/components/turn-based-agent` |
| `src/turn_based/task_agent.py` | `TurnBasedTaskAgent`, the coroutine variant, packed as `build/components/turn-based-task-agent` |
| `conformance.py` | a scenario per component, which `awere-sdk check` runs |
| `conformance.json`, `run-spec.json`, `conformance-tasks.json`, `run-spec-tasks.json` | the run specs and the scenarios that use them in the component conformance suite |

```console
awere-sdk check turn_based.world:TurnBasedWorld   # one component alone, with its scenario
awere-sdk pack
awere component check conformance.json --schemas build
awere component check conformance-tasks.json --schemas build
```
