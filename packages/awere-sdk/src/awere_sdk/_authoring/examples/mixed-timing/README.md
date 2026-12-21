# Mixed timing

One world, one slow timer (every 10 s), two receivers with different ways of taking inputs:

* the `sink` gets the ticks through a converter with a latency of one second (its
  declared lookahead) and sees them at 11 s, 21 s and 31 s;
* the `observer` takes the raw ticks `sampled` every 4 s (`input_acceptance` in the
  run spec), so it sees them at the next sampling instant: 12 s, 20 s and 32 s.

The latency is the converter's lookahead and delay. The sampling is a setting of the instance.

`awere-sdk example mixed-timing DIR` saves the run spec `mixed-timing-setup`
in the experiment `DIR`. From there, pack and install the components,
then run the study and read its evidence.

```sh
awere-sdk pack mixed-timing
awere install mixed-timing/build/
awere run mixed-timing-setup
awere read evidence mixed-timing-setup
```

## The project

From the experiment, enter `mixed-timing/` to check the components.
The example is an SDK project (`pyproject.toml` with `[tool.awere-sdk]`):

| File | What it is |
|---|---|
| `src/mixed_timing/schemas.py` | the example's own schemas, Python classes; `awere-sdk pack` includes them in the release in `build/` |
| `src/mixed_timing/world.py` | `MixedTimingWorld`, packed as `build/components/mixed-timing-world` |
| `src/mixed_timing/converter.py` | `MixedTimingConverter`, packed as `build/components/mixed-timing-converter` |
| `src/mixed_timing/observer.py` | `MixedTimingObserver`, packed as `build/components/mixed-timing-observer` |
| `src/mixed_timing/sink.py` | `MixedTimingSink`, packed as `build/components/mixed-timing-sink` |
| `conformance.py` | a scenario per component, which `awere-sdk check` runs |
| `conformance.json`, `run-spec.json` | the run spec and the scenario that uses it in the component conformance suite |

```console
awere-sdk check mixed_timing.world:MixedTimingWorld   # one component alone, with its scenario
awere-sdk pack --component mixed_timing.world:MixedTimingWorld --component mixed_timing.converter:MixedTimingConverter --component mixed_timing.observer:MixedTimingObserver --component mixed_timing.sink:MixedTimingSink
awere component check conformance.json --schemas build
```
