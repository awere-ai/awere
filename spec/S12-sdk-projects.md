# S12 — SDK projects

## 12.1 Component projects and experiments

A component project holds source, tests and build configuration. An experiment
holds installed components and named inputs in `.awere/` and can keep editable
inputs in `drafts/`. A project can supply several experiments, and an experiment
can use releases from several projects. A project may sit inside the experiment,
share its directory or live elsewhere.

A project may also hold JSON run specs and draft inputs.
Installing the packed release makes its components available to
the experiment by name and version ([S2 §2.3.1](S2-component-model.md#231-releases)).
SDK run and change-set helpers can use an installed reference
`{component, version}` wherever [S6A](S6A-run-spec-format.md) and
[S10 §10.8.1](S10-run-control.md#1081-document-form) accept it.
Planning resolves the reference. Scratch experiments can install the whole
release for the same planner to resolve.

See the [Python runs client](../reference/api/runs.md#experiment-commands)
and the [planning contract](S11-command-line.md#113-commands-and-options).
The [generated SDK command reference](../reference/cli/awere-sdk.md) covers
project creation, examples and schema sync. Use `--component` to select a
class for [packing](../reference/cli/awere-sdk.md#awere-sdk-pack). Components access their
attempt's data through the [Python data declarations](../reference/api/declarations.md#data-entries-and-mounts).
For bindings and when data appears, see [S2 §2.3 item 8](S2-component-model.md#23-declarations).

## 12.2 Checking a component

[S2 §2.13](S2-component-model.md#213-sdks-and-conformance) defines the
conformance report and grades. See the [Python conformance reference](../reference/conformance-in-python.md)
for the SDK workflow.
