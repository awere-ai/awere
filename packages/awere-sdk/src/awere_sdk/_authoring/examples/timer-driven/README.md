# Timer-driven

The world ticks once a second on its own timer. A converter
re-tags each tick and takes a tenth of a second. The agent handles each
message as it arrives and reports a batch after every two messages.

The world has no input port: a component driven by timers alone is complete.

`awere-sdk example timer-driven DIR` saves the run spec `timer-driven-setup`
in the experiment `DIR`. From there, pack and install the components,
then run the study and read the batch reports in the trajectory.

```sh
awere-sdk pack timer-driven
awere install timer-driven/build/
awere run timer-driven-setup
awere read trajectory timer-driven-setup
```

## The project

From the experiment, enter `timer-driven/` to check the components.
The example is an SDK project (`pyproject.toml` with `[tool.awere-sdk]`):

| File | What it is |
|---|---|
| `src/timer_driven/schemas.py` | the example's own schemas, Python classes; `awere-sdk pack` includes them in the release in `build/` |
| `src/timer_driven/world.py` | `TimerDrivenWorld`, packed as `build/components/timer-driven-world` |
| `src/timer_driven/converter.py` | `TimerDrivenConverter`, packed as `build/components/timer-driven-converter` |
| `src/timer_driven/agent.py` | `TimerDrivenBatchAgent`, packed as `build/components/timer-driven-batch-agent` |
| `conformance.py` | a scenario per component, which `awere-sdk check` runs |
| `conformance.json`, `run-spec.json` | the run spec and the scenario that uses it in the component conformance suite |

```console
awere-sdk check timer_driven.world:TimerDrivenWorld   # one component alone, with its scenario
awere-sdk pack --component timer_driven.world:TimerDrivenWorld --component timer_driven.converter:TimerDrivenConverter --component timer_driven.agent:TimerDrivenBatchAgent
awere component check conformance.json --schemas build
```
