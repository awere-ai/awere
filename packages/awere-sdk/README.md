<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/awere-ai/awere/main/docs/_theme/brand/awere-horizontal-reverse.svg">
  <img src="https://raw.githubusercontent.com/awere-ai/awere/main/docs/_theme/brand/awere-horizontal-color.svg" width="220" alt="AWERE">
</picture>

# awere-sdk

The Python SDK helps you write AWERE components. A component is a packaged
program that takes part in a run. It can be an agent, an environment, a tool
or a service. The SDK provides schema classes, a typed `Component` base class
and an in-process test driver. Use `awere-sdk` to create, check and pack
component projects.

The SDK has no runtime dependencies and needs Python 3.12.3 or newer. To run
components, install the framework, `awere`, at the same release version.
The commands below also use pytest.

```sh
python -m pip install awere awere-sdk pytest
```

## Start a project

```sh
awere init study                       # Create the experiment directory
cd study
awere-sdk init chess --publisher bob   # Create a component project with schemas and tests
cd chess
pytest                                 # Test the component in the test process
awere-sdk check chess.chess:Chess      # Run the conformance checks
awere-sdk pack                         # Write the release to build/
cd ..
awere install chess/build/
```

This installs `bob.chess.chess` at the project's version. Name it in your run
spec with `"components": {"bob.chess.chess": "0.1.0"}`.

To start from a finished project, run `awere-sdk example --list` and choose a
name. Run `awere-sdk example NAME DIR` to write the project to `DIR/NAME/` and
the editable run specs and any change sets to `DIR/drafts/`.

## For host implementers

Run these commands from `study/chess/` to check the SDK's protocol probe.

```sh
awere-sdk probe probe/
awere protocol check --command ./probe/awere-host --bundle probe/
```

## Python API and bundles

Use `awere-sdk schema sync ID@VERSION --from DIR` to generate Python classes
from another release's schemas. Supply the schema ID, version and release
directory.

| Import | Role |
|---|---|
| `awere_sdk` | the component API: schema classes (`Struct`, `Union`, `schema`, `alias`, `library`, `field`, `Min`, `Pattern`, ...), `Component[Config, State]`, the declarations `In`, `Out`, `Request`, `Serve`, `Timer`, `Credential`, `Data`, `Context`, `Input`, `Reply`, `Requested`, `Pending`, `TimerEvent`, `Object`, `FileState`, `DirectoryState`, `Fail`, `Refuse`, `Scenario` |
| `awere_sdk.canonical` | canonical JSON (S1): `JsonValue`, `canonical_json_bytes` |
| `awere_sdk.testing` | `Driver`: one component in the test's process; `pack`, `scratch_experiment` and `assert_succeeded` for tests that run the real `awere` |
| `awere_sdk.runs` | the run layer: `awere` driven from Python with typed documents (`Experiment`, `RunPath`, `LiveAttempt`); not part of a bundle |
| `awere_sdk.dynamic_instances` | the classes of the built-in schema `awere.dynamic-instances` (dynamic instances, S3 3.8) |
| `awere_sdk.probe` | the SDK's protocol probe component |

The table lists the public Python modules. Modules whose names start with an
underscore are private. They include the host protocol implementation, the
engine, the [SDK state format](https://awere.dev/latest/reference/sdk-state/),
the schema language and the authoring tools.

Use `Experiment.plan`, `plan_derive`, `plan_restore` and `plan_rerun` to
check the inputs to a start and get its complete lock before running it.

`awere-sdk pack` copies the SDK runtime into each bundle. The package digest
pins that copy of the SDK. The bundle's launcher, `awere-host`, starts
`awere_sdk.host` with the `python3` on `PATH`. The default `PATH` comes from
the caller at debug and from the image in a sandbox.
The launcher puts the bundle first on `PYTHONPATH` and sets
`PYTHONHASHSEED=0`, `PYTHONUNBUFFERED=1` and `PYTHONSAFEPATH=1`. A component's
environment needs only that interpreter and the component's own dependencies.

Include the SDK's Apache 2.0 licence and notice when redistributing a bundle
that carries the SDK runtime.

See the [component authoring guide](https://awere.dev/latest/guide/components/component/),
[command reference](https://awere.dev/latest/reference/cli/awere-sdk/),
[API stability policy](https://awere.dev/latest/reference/api-stability/) and
[changelog](https://github.com/awere-ai/awere/blob/main/CHANGELOG.md).
