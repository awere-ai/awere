---
description: Find the specifications for AWERE file formats and command-line documents.
---

# Formats

## File formats

| Format | Described in | Schema | Class | Writes | Reads |
| --- | --- | --- | --- | --- | --- |
| `awere.run-spec` | [S6A](../spec/S6A-run-spec-format.md) | [JSON](../spec/schema/awere/schemas/run-spec-1.0.json) | Operational | 1 | 1 |
| `awere.change-set` | [S10 §10.8.1](../spec/S10-run-control.md#1081-document-form) | [JSON](../spec/schema/awere/schemas/change-set-1.0.json) | Operational | 1 | 1 |
| `awere.lock` | [S6B](../spec/S6B-lock-format.md) | [JSON](../spec/schema/awere/schemas/lock-1.0.json) | Operational | 1 | 1 |
| `awere.manifest` | [S2 §2.3](../spec/S2-component-model.md#23-declarations) | [JSON](../spec/schema/awere/schemas/manifest-1.0.json) | Operational | 1 | 1 |
| `awere.release` (`awere-release.json`) | [S2 §2.3.1](../spec/S2-component-model.md#231-releases) | [JSON](../spec/schema/awere/schemas/release-1.0.json) | Operational | 1 | 1 |
| `awere.schema` | [Schema language](../spec/schema/README.md#document) |  | Operational | 1 | 1 |
| `awere.schema-vectors` | [Schema language](../spec/schema/README.md#releases) |  | Operational | 1 | 1 |
| `awere.experiment` (`.awere/experiment.json`) | [S7 §7.4.1](../spec/S7-persistence.md#741-working-store) | [JSON](../spec/schema/awere/schemas/experiment-1.0.json) | Operational | 1 | 1 |
| `awere.experiment-index` (`.awere/index.json`) | [S7 §7.4.1](../spec/S7-persistence.md#741-working-store) | [JSON](../spec/schema/awere/schemas/experiment-index-1.0.json) | Operational | 1 | 1 |
| `awere.install-journal` (`.awere/journal.json`) | [S7 §7.4.1](../spec/S7-persistence.md#741-working-store) | [JSON](../spec/schema/awere/schemas/install-journal-1.0.json) | Operational | 1 | 1 |
| `awere.run-export` | [S7A §7A.2](../spec/S7A-export-formats.md#7a2-run-export-awererun-export-1) | [JSON](../spec/schema/awere/schemas/run-export-1.0.json) | Evidence | 1 | 1 |
| `awere.checkpoint-file` | [S7A §7A.3](../spec/S7A-export-formats.md#7a3-checkpoint-file-awerecheckpoint-file-1) | [JSON](../spec/schema/awere/schemas/checkpoint-file-1.0.json) | Evidence | 1 | 1 |
| `awere.experiment-export` | [S7A §7A.4](../spec/S7A-export-formats.md#7a4-experiment-export-awereexperiment-export) | [JSON](../spec/schema/awere/schemas/experiment-export-1.0.json) | Evidence | 1 | 1 |
| `awere.sealed-export` | [S7A §7A.5](../spec/S7A-export-formats.md#7a5-sealed-export-aweresealed-export-1) | [JSON](../spec/schema/awere/schemas/sealed-export-1.0.json) | Evidence | 1 | 1 |
| `awere.verification-report` | [S7A](../spec/S7A-export-formats.md#independent-verification-and-report) | [JSON](../spec/schema/awere/schemas/verification-report-1.0.json) | Evidence | 1 | 1 |

To learn what a format holds, follow **Described in**. The **Schema** files are
machine-readable definitions for programs that validate documents.

See the [format registry](../spec/formats.md) for embedded records, protocols, schemas, and vectors.

## Reader policy

AWERE 0.9.0 is the first public release. Each format starts at version 1, or 1.0 for
formats using major.minor versions. A reader refuses an unsupported version with `version_unsupported` and names the version it accepts. Read data
written by an earlier release with the pinned release that wrote it.
[Reader policy](../spec/S0-versioning.md#04-reader-policy)

Run metadata uses `record_version` 1 and records `protect_data`. Attempt records use
`record_version` 1. The descriptive `input` member, when present, holds the original
authored bytes and digest. [Attempt records](../spec/S7B-record-formats.md)

For a GPU grant, `run.attempt_started` records `devices` in grant order
and `gpu_mounts_digest` on the instance or group. The digest covers the
canonical JSON bytes of the check's sorted `gpu_mounts` list. Device entries
give the resource kind and driver, plus model, driver version and PCI vendor
and device IDs when known. See [S9 §9.16.2](../spec/S9-containment.md#9162-effective-containment-record).

## Command-line documents

The CLI contract starts at major 1. The `awere.cli.*` documents carry
version 1 and use the types of
[`awere.cli` 1.0](../spec/schema/awere/schemas/cli-1.0.json).
`awere containment check --json` writes an unwrapped
[`awere.containment-report`](../spec/schema/awere/schemas/containment-report-1.0.json).
Its `gpu_mounts` list gives the sorted paths that Apptainer added with
`--nv`, including any that failed the check. It excludes the frame's covers
and mounts shared by both starts. It is empty without a GPU comparison. See the [example report](../spec/vectors/containment-report-1.json).

Experiment discovery uses `.awere/`, and schema documents come from releases. The CLI distinguishes saved copy names from paths by argument form. `add` and `show` manage saved copies of run specs and change sets, `read spec` inspects the spec used by a run, and `run --save` saves a copy by name. Experiment-export options control which dependencies the export carries. See [S11](../spec/S11-command-line.md) and the [generated command reference](cli/awere.md).

`awere.cli.remove` reports the selected items, their sizes and whether removal was
confirmed. Dependency refusals include the complete `dependants` list.
See the [removal commands](cli/awere.md#awere-remove).

### Verifier reports

Verifier reports use version 1. Read `input.kind`. The value `experiment`
selects the experiment report. The values `run-export` and `sealed-run-export`
select the run report.

The verifier's run summary prints the verdict, failed or unchecked checks, and
support for replay, re-execution and continuation, in that order. Each unsupported
layer lists its reasons. Use `--json` for all hypotheses and their evidence.
See the [verifier reference](cli/awere-verify.md).

## Experiment files in version control

`awere init` writes this `.awere/.gitignore` so you can track the experiment
descriptor, index, run specs and change sets.

```gitignore
/*
!/.gitignore
!/experiment.json
!/index.json
!/specs/
!/changes/
```
