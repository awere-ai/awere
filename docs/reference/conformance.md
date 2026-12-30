---
description: Compare the checks available for components and host implementations.
seo_title: Conformance reference
---

# Conformance

Background: [Testing](../guide/testing/index.md)

Use component conformance to check the subject's declared behavior against a repeatable scenario. Use protocol conformance to check a host's wire implementation.

## Component templates

`awere component init DIR` writes `manifest.json`, a Python standard-library
host at `bundle/host`, the sample data file `data/example/README.md` and the
scenario `conformance.json`. The host's first line, `#!/usr/bin/env python3`, uses the
`python3` on `PATH`. The declared data entry mounts at `data/example`. To omit the
entry, remove that directory and the manifest's `data` member.

The template's schemas go in a sibling `DIR-schemas` release source at version
`0.1.0`. The release name comes from `--release-name` or the kebab form of
the directory name. With `--schemas RELEASE_DIR`, the templates use that
source's namespace and leave its manifest alone. Check the template with
`awere component check DIR --schemas RELEASE_DIR`, using the source that holds
the schemas.

## Scenario documents

`awere component check` accepts a scenario path or a package with an embedded scenario. A scenario has `format: "awere.conformance-scenario"` and an integer version. It selects a package or run spec and supplies inputs for the checks.

| Form | Members |
| --- | --- |
| Package | Config, end time, injections and serving-port requests. A packaged scenario fixes its subject through its enclosing package. Optional receivers and a dynamic group let the suite provide stub peers. |
| Run spec | `run_spec` points to the experiment setup. Use it for real connections, required data, and test network routes. Select the subject with `--subject` when needed. |
| Both | A deterministic scenario can request repeatability checks. The report distinguishes pass, fail and skip. |

`awere component check` reports a [grade](conformance-checks.md#grades) and next
step for each subject. In `--json` output, `report` is an
`awere.component-conformance-report` version 1 document. Its `grades` map is
keyed by instance name. Each entry gives the grade name, the number if awarded,
and any incomplete checks with their reasons. The `next_step` field gives the
advice as text, and `next_step_code` identifies that advice, for example
`snapshot_off` when the component has snapshots turned off. With no advice,
the code is absent and the text is empty. `awere-sdk check` uses known codes
to give Python class advice and displays the report's text for other codes.
See the [full list of codes](../spec/S2-component-model.md#component-grades).

For authoring see [Conformance scenarios](conformance-scenarios.md) and the [S2 scenario contract](../spec/S2-component-model.md#213-sdks-and-conformance).

## When the scenario is refused

A scenario that cannot be run is refused before any component starts, with exit status 2.
When the refusal identifies a location in a document, its `pointer` member gives
the JSON pointer. For example, `/requests/1/port` identifies the port of the second request.

| Code | The fault |
|---|---|
| `conformance_unusable` | the target does not exist; `--subject` with a package scenario |
| `scenario_unreadable` | the scenario file cannot be read, or is not a JSON object |
| `scenario_is_run_spec` | the file is a run spec: write a scenario with `"run_spec"` that names it |
| `version_unsupported` | the scenario version is outside the [supported versions](#scenario-versions) |
| `scenario_invalid` | a member is wrong or missing: `format` or `version` absent, unknown, of the wrong type, a run spec without `instances`, a request that cannot be sent, an object entry, a pointer, a reference, a `dynamic_instances` that the component cannot use or that is malformed |
| `scenario_needs_development` | a request object of a package's scenario names a `file`: name it in the development directory and pack it with `awere component pack`, which converts it |
| `scenario_object_unavailable` | the [scenario object](conformance-requests.md#a-request-with-an-object) cannot be read or its bytes do not match the reference |
| `scenario_package_invalid` | the package is not found or its manifest cannot be read, its digest is not the `digest` of the scenario, or a pool directory is not its name's digest |
| `scenario_request_value_invalid` | the value of a request, with its references in place, does not conform to the schema of its port, or its `object_pointers` are not exactly the references that the schema finds in it |
| `component_schema_present` | a component package of the check holds `schemas/` or a schema document (found by content, whatever the file is called): move it into a release |
| `schema_conflict` (validity) | two schema sources (`--schemas` releases and the experiment's pool) give different documents for one `(id, version)` |
| `release_invalid`, `release_name_reserved`, `release_version_invalid`, `release_entry_unknown`, `release_index_mismatch`, `manifest_invalid`, `schema_invalid`, `schema_file_name_invalid`, `schema_id_outside_release`, `schema_duplicate`, `schema_minor_invalid`, `schema_vector_failed`, `schema_id_builtin` | a `--schemas` release has an invalid manifest, index or schema. Run `awere schema check DIR` for details |

`schema_conflict` and `release_index_mismatch` are validity refusals. The other codes are engineering refusals.

### Scenario versions

Scenario documents use version 1. Other versions are refused with `version_unsupported`.

## Hosts

The same command line checks a host implementation, for example an SDK in another
language. The suite plays the framework against the host, has it serve the probe
component and sends the inputs that a host must refuse. Every host implementation provides the
[probe](../spec/conformance/probe.md) in a bundle of its own; there is no default host or probe:

```bash
awere protocol check --command "/path/to/your/host" --bundle /path/to/your/probe
```

The Python SDK ships its probe, `awere_sdk.probe`. `awere-sdk probe DIR` writes its code
directory, with the launcher, the SDK's runtime and `awere_probe.py`, and prints the command
line (a relative launcher path is read from the directory you run `awere` in):

```bash
awere-sdk probe probe/
awere protocol check --command ./probe/awere-host --bundle probe/
```

The suite advertises protocol 1.0 in the bootstrap file and negotiates the
highest common minor. A host with no common version is refused with `version_unsupported`.

`--case ID` runs only the cases whose id contains `ID`. The vectors ship with the package.
An explicit `--vectors DIR` must contain the protocol message, frame and snapshot vector files. A
program reads the result with `--json` (the document `awere.cli.conformance`; `--list` writes
`awere.cli.protocol-cases`). Exit 0 means no case failed. SHOULD warnings and
skips permit exit 0. Exit 1 means a case failed. Input refusals use exit 2,
and command-line usage errors use exit 64.
The other options are `--entry`, `--environment NAME=VALUE`, `--vectors`, `--jobs`,
`--patience` and `--verbose`. The suite passes the caller's `PATH` to the host.
Use `--environment PATH=...` to select another environment for the host.
