---
description: Define the inputs and expected results of a repeatable component check.
---

# Conformance scenarios {#conformance}

A conformance test checks whether a program follows AWERE's rules. Give it a repeatable set of inputs.

Run the conformance suite on a component before you rely on it. It starts real
hosts and drives them through the run controller, so it checks what a run does.

```bash
awere-sdk check chess.world:World                        # a class of an SDK project
awere component check path/to/host                       # a development directory: its conformance.json
awere component check path/to/package                    # a package: its conformance.json
awere component check scenario.json                     # a standalone scenario file
```

The suite takes a component in either form. A development directory
([hand-written hosts](own-host.md)) is
checked as the package that packing it writes, with the same package digest; `awere component
pack` carries its `conformance.json` into the package. A class of an SDK project is checked
with [`awere-sdk check`](conformance-in-python.md#checking-an-sdk-component), which stages the development
directory that pack would write and runs `awere component check` on it. Each component runs
its own declared host program.

For offline tests of a credentialed HTTPS route, pack the component and use a run-spec
scenario with `awere component check --pin ROUTE=ADDRESS:PORT --test-ca FILE`.
`awere-sdk check` does not forward these options; its package scenarios use recordings.

A component alone has no inputs, so every check is driven by a **scenario**, the author's own
test, in a file of the format `awere.conformance-scenario` ([version 1](conformance.md#scenario-versions)). It has two forms.

A **package scenario** exercises one component. It is the file `conformance.json` of the
package (or development directory), or a scenario file elsewhere that names the component:

```jsonc
{"format": "awere.conformance-scenario", "version": 1, "deterministic": false,
 "package": "../pool/sha256-4f1c...",     // optional: a path relative to this file
 "digest": "sha256:4f1c...",              // optional: the package digest, verified first
 "config": {}, "injections": [{"at": "0", "port": "in", "value": {"n": 1}}], "end": "10"}
```

Without `package` the scenario's own directory is the package. The `digest` is the package
digest that `awere component check` reports; the suite verifies it before it checks anything. A package
directory named `sha256-<hex>`, as a component pool names it, is checked against its name as
well. There is no lookup by digest: the package is found by its path. A scenario file outside
the package lets you test a package you do not want to change, and its
[`conformance-objects.tar`](conformance-requests.md#a-request-with-an-object) is beside the scenario file.

To declare a package scenario in an SDK project, including
`sdk.Scenario(receivers=...)` for directed outputs, see
[Scenarios in Python](conformance-in-python.md#scenarios-in-python).

A package scenario can give a `network` object keyed by declared network name.
Each value is a list of exchanges in the [exchange form](../spec/S7-persistence.md#7111-composition).
Keep request and reply bodies in `conformance-objects.tar` under their digest names.
The suite serves the exchanges in the listed order. A miss stops the scenario run.

A **run-spec scenario** checks the components of a run spec, wired together:

```json
{
  "format": "awere.conformance-scenario",
  "version": 1,
  "deterministic": false,
  "run_spec": "run-spec.json"
}
```

`run_spec` is a path relative to the scenario file. The paths inside the run spec, its
component paths included, resolve relative to the run spec's own directory, as in a run: never
relative to the scenario file or to the directory you run the command in, and no option sets
another base. A scenario in another directory than its run spec therefore needs no change of
the run spec. A run spec file itself is not accepted by the
command: the scenario is where you declare whether the components are deterministic.
`--subject NAME` limits the check to some instances of a run-spec scenario.

Each check runs in a temporary experiment directory of its own, which the command removes
afterwards: the packages are copied into that directory's pool, so the check sees them as a run
would. A package carries no schemas. The check takes them from the releases that
`--schemas DIR` names (repeatable) and from `.awere/schemas` in the experiment selected
by discovery or `-e`. A schema that both give must be the same document
(`schema_conflict`). A package that carries a schema is refused (`component_schema_present`). `--json` writes the report as JSON. Exit 0 means no check failed. Checks may have been skipped. Exit 1 means a
check failed, and exit 2 means the scenario or target was
[refused](conformance.md#when-the-scenario-is-refused). Command-line usage errors exit 64.

- [Choose and interpret conformance checks](conformance-checks.md)

Specification — [S2 §2.13](../spec/S2-component-model.md#213-sdks-and-conformance), [S3 Ports and compatibility](../spec/S3-ports-and-compatibility.md), [S5 §5.16](../spec/S5-host-protocol.md)

## Dynamic instances

A component with a dynamic-instance request port (an output of the schema `awere.dynamic-instances`, see
[built-in schemas in Python](built-in-schemas.md#built-in-schemas-in-python)) is a manager: its
`add` and `remove` are answered by the framework from a group of the run. A package scenario
declares none, so the suite declares one for it. The group has the component as its one
manager and a stub instance, a component of the suite with no ports that never sends anything.
The framework answers as in a run: `added` for an `add` of the group, `refused` with the reason
`max_instances` when the group is full, `unknown_group` for another group, and `removed`, or
`refused` with `unknown_instance`, for a `remove`. Your handling of every reply therefore runs in
the checks, and they capture and restore between the requests like any others.

By default the group is named `member` and holds 3 dynamic instances at once.
When the component puts another name in its `DynamicInstanceAdd`, or the default `max_instances`
does not suit it, set `dynamic_instances` in the scenario.

`group` is a name (letters, digits, `_` and `-`, starting with a letter) and `max_instances` an
integer of at least 1; a member left out keeps its default. A `dynamic_instances`
for a component without a dynamic-instance request port is refused (`scenario_invalid`, pointer
`/dynamic_instances`). In an SDK project, `sdk.Scenario(World, ..., dynamic_group="agents",
max_instances=2)` writes it. A run-spec scenario declares its own `dynamic_instances`, as a run
spec does.

## Offline route options

`--pin` is repeatable, one per route; IPv6 uses `secure.test=[::1]:8443`. Only loopback
addresses are accepted, excluding mapped IPv4 and scoped IPv6, and ports 18080 and
all routes' base ports are reserved. The route must allow live calls. The loopback
is that of the namespace where `awere` runs, including when it runs in a container.
`--test-ca` reads a PEM file once and adds its certificates to the machine's upstream
trust. The invoker's `SSL_CERT_FILE` and `SSL_CERT_DIR` also widen upstream trust.
Both test options belong only to this check invocation: they appear in its text report,
are absent from its JSON report and lock, and are ignored when using recorded replies. Neither can be
set in a run spec or passed to `awere run`.
