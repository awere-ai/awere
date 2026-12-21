# Simultaneous actions behind a barrier

Two agents, `fast` (thinks 0.1 s) and `slow` (0.5 s), act in every round. The world commits
a round only when both actions have arrived, then starts the next round.

The world tracks arrivals in its `arrived` state. The result is independent
of wall time. The component conformance suite checks that the trajectory
stays the same with different bounds and with eager advance (specification
S4 §4.14).

`awere-sdk example simultaneous DIR` saves the run spec `simultaneous-setup`
in the experiment `DIR`. From there, pack and install the components,
then run the study and read its evidence.

```sh
awere-sdk pack simultaneous
awere install simultaneous/build/
awere run simultaneous-setup
awere read evidence simultaneous-setup
```

## The project

From the experiment, enter `simultaneous/` to check the components.
The example is an SDK project (`pyproject.toml` with `[tool.awere-sdk]`):

| File | What it is |
|---|---|
| `src/simultaneous/schemas.py` | the example's own schemas, Python classes; `awere-sdk pack` includes them in the release in `build/` |
| `src/simultaneous/world.py` | `SimultaneousWorld`, packed as `build/components/simultaneous-world` |
| `src/simultaneous/agent.py` | `SimultaneousAgent`, packed as `build/components/simultaneous-agent` |
| `conformance.py` | a scenario per component, which `awere-sdk check` runs |
| `conformance.json`, `run-spec.json` | the run spec and the scenario that uses it in the component conformance suite |

```console
awere-sdk check simultaneous.world:SimultaneousWorld   # one component alone, with its scenario
awere-sdk pack --component simultaneous.world:SimultaneousWorld --component simultaneous.agent:SimultaneousAgent
awere component check conformance.json --schemas build
```
