# Format table

<!-- Generated from the format registry of the reference implementation; do not edit. -->

This index links formats and protocols to their specifications, schemas and
vectors. **Version** gives the writer version, **Released** the release baseline
(`none` before the first release), and **Reads** the supported reader versions.
**Encoding** gives the representation. The owning chapter specifies when
canonical bytes are required and which bytes a digest covers.
[S0](S0-versioning.md) defines the format classes and reader policy.
**Encoding** selects the encoding for the format version under [S1 §1.6](S1-data-model.md#16-decoding-and-encodings-per-format).

## Formats and protocols

| Format | Identifier | Version | Released | Class | Encoding | Reads | Chapter | Schema | Vectors |
|---|---|---|---|---|---|---|---|---|---|
| Run lock (contract 1.0) | `awere.lock` | 1 | none | operational | awere-json-1 | 1 | [S6B](S6B-lock-format.md) | [1.0](schema/awere/schemas/lock-1.0.json) | [lock-1-resolution](vectors/lock-1-resolution.json) |
| Component manifest (contract 1.0) | `awere.manifest` | 1 | none | operational | awere-json-1 | 1 | [S2 2.3](S2-component-model.md) | [1.0](schema/awere/schemas/manifest-1.0.json) | [package-1](vectors/package-1.json), [lock-1-resolution](vectors/lock-1-resolution.json) |
| Run spec (contract 1.0) | `awere.run-spec` | 1 | none | operational | awere-json-1 | 1 | [S6A](S6A-run-spec-format.md) | [1.0](schema/awere/schemas/run-spec-1.0.json) | [lock-1-resolution](vectors/lock-1-resolution.json), [run-spec-1](vectors/run-spec-1.json) |
| Change set (contract 1.0) | `awere.change-set` | 1 | none | operational | awere-json-1 | 1 | [S10 10.8.1](S10-run-control.md) | [1.0](schema/awere/schemas/change-set-1.0.json) | [change-set-1](vectors/change-set-1.json) |
| Experiment descriptor | `awere.experiment` | 1 | none | operational | awere-json-1 | 1 | [S7 7.4.1](S7-persistence.md) | [1.0](schema/awere/schemas/experiment-1.0.json) | [experiment-1](vectors/experiment-1.json) |
| Experiment index | `awere.experiment-index` | 1 | none | operational | awere-json-1 | 1 | [S7 7.4.1](S7-persistence.md) | [1.0](schema/awere/schemas/experiment-index-1.0.json) | [experiment-index-1](vectors/experiment-index-1.json) |
| Install journal | `awere.install-journal` | 1 | none | operational | awere-json-1 | 1 | [S7 7.4.1](S7-persistence.md) | [1.0](schema/awere/schemas/install-journal-1.0.json) | [install-journal-1](vectors/install-journal-1.json) |
| Command-line documents | ``awere.cli.<document>`` | 1 | none | operational | JSON (not canonical) | 1 (client) | [S11 11.4](S11-command-line.md) | [1.0](schema/awere/schemas/cli-1.0.json) | [named-inputs](vectors/named-inputs.json) |
| Host bootstrap file (contract 1.0) | `awere.bootstrap` | 1.0 | none | operational | awere-json-1 | 1.x | [S5 5.2.2](S5-host-protocol.md) | — | — |
| Conformance scenario | `awere.conformance-scenario` | 1 | none | operational | awere-json-1 | 1 | [S2 2.13](S2-component-model.md) | — | [package-1](vectors/package-1.json) |
| SQLite store layout | `awere.store-layout` | 1 | none | operational | n/a | 1 | [Architecture §9](https://github.com/awere-ai/awere/blob/main/notes/ARCHITECTURE.md#9-reference-persistence-implementation) | — | — |
| Run export | `awere.run-export` | 1 | none | evidence | awere-json-1 | 1 | [S7A 7A.2](S7A-export-formats.md#7a2-run-export-awererun-export-1) | [1.0](schema/awere/schemas/run-export-1.0.json) | [exports/](vectors/README.md#export-fixtures) |
| Experiment export | `awere.experiment-export` | 1 | none | evidence | awere-json-1 | 1 | [S7A 7A.4](S7A-export-formats.md#7a4-experiment-export-awereexperiment-export) | [1.0](schema/awere/schemas/experiment-export-1.0.json) | [exports/](vectors/README.md#export-fixtures) |
| Verification report | `awere.verification-report` | 1 | none | evidence | JSON (not canonical) | 1 (consumer) | [S7A 7A.4](S7A-export-formats.md#independent-verification-and-report) | [1.0](schema/awere/schemas/verification-report-1.0.json) | [a3-reader-refusals](vectors/a3-reader-refusals.json) |
| Sealed export (envelope encryption) | `awere.sealed-export` | 1 | none | evidence | awere-json-1 | 1 | [S7A 7A.5](S7A-export-formats.md#7a5-sealed-export-aweresealed-export-1) | [1.0](schema/awere/schemas/sealed-export-1.0.json) | [sealed-export-1](vectors/sealed-export-1.json), [exports/](vectors/README.md#export-fixtures) |
| Directory tree | `awere.directory-tree` | 1 | none | evidence | awere-json-1 | 1 | [S7 7.11.1](S7-persistence.md) | [1.0](schema/awere/schemas/directory-tree-1.0.json) | — |
| Replay list | `awere.replay-list` | 1 | none | evidence | awere-json-1 | 1 | [S7 7.12.5](S7-persistence.md) | [1.0](schema/awere/schemas/replay-list-1.0.json) | — |
| Network package | `awere.network-package` | 1 | none | operational | awere-json-1 | 1 | [S9 9.6.9](S9-containment.md) | [1.0](schema/awere/schemas/network-package-1.0.json) | — |
| Containment report | `awere.containment-report` | 1 | none | evidence | awere-json-1 | 1 | [S9 9.16.1](S9-containment.md) | [1.0](schema/awere/schemas/containment-report-1.0.json) | — |
| Checkpoint file (contract 1.0) | `awere.checkpoint-file` | 1 | none | evidence | awere-json-1 | 1 | [S7A 7A.3](S7A-export-formats.md#7a3-checkpoint-file-awerecheckpoint-file-1) | [1.0](schema/awere/schemas/checkpoint-file-1.0.json) | [exports/](vectors/README.md#export-fixtures) |
| Host protocol (contract 1.0) | `awere.host-protocol` | 1.0 | none | operational | awere-json-1 | 1.0 | [S5](S5-host-protocol.md) | [1.0](schema/awere/schemas/host-protocol-1.0.json) | [host-protocol-1-*.json](vectors/README.md) |
| Schema document (schema language) | `awere.schema` | 1 | none | operational | awere-json-1 | 1 | [schema/README.md](schema/README.md) | — | [schema-1](vectors/schema-1.json) |
| Release manifest | `awere.release` | 1 | none | operational | awere-json-1 | 1 | [S2 2.3.1](S2-component-model.md) | [1.0](schema/awere/schemas/release-1.0.json) | [release-1](vectors/release-1.json) |
| Schema vectors | `awere.schema-vectors` | 1 | none | operational | awere-json-1 | 1 | [schema/README.md](schema/README.md) | — | — |
| Trajectory | `awere.trajectory` | 1 | none | evidence | awere-json-1 | 1 | [S4 4.19](S4-time-and-scheduling.md) | [1.0](schema/awere/schemas/trajectory-1.0.json) | [trajectory-1](vectors/trajectory-1.json) |
| Component conformance report | `awere.component-conformance-report` | 1 | none | operational | awere-json-1 | 1 | [S2 2.13](S2-component-model.md) | — | — |
| Protocol conformance report | `awere.protocol-conformance-report` | 1 | none | operational | awere-json-1 | 1 | [S5 5.16](S5-host-protocol.md) | — | — |

## Records inside stores, checkpoints and exports

| Format | Identifier | Version | Released | Class | Encoding | Reads | Chapter | Schema | Vectors |
|---|---|---|---|---|---|---|---|---|---|
| Run metadata record | `awere.run-metadata` | 1 | none | evidence | awere-json-1 | 1 | [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document) | — | — |
| Journal record | journal record, field `record_type` | 1 | none | evidence | awere-json-1 | 1 | [S7B 7B.1](S7B-record-formats.md#7b1-common-forms-and-registry) | [1.0](schema/awere/schemas/journal-record-1.0.json) | [records-1](vectors/records-1.json) |
| Journal integrity chain | `awere.journal-chain` | 1 | none | evidence | awere-json-1 | 1 | [S7B 7B.2](S7B-record-formats.md#7b2-the-chain-awerejournal-chain-1) | — | [records-1](vectors/records-1.json), [exports/](vectors/README.md#export-fixtures) |
| Scheduling spec (contract 1.0) | `awere.schedule-spec` | 1 | none | evidence | awere-json-1 | 1 | [S7B 7B.8](S7B-record-formats.md#7b8-the-scheduling-spec-awereschedule-spec-1) | [1.0](schema/awere/schemas/schedule-spec-1.0.json) | [lock-1-resolution](vectors/lock-1-resolution.json) |
| Checkpoint (contract 1.0) | `awere.checkpoint` | 1 | none | evidence | awere-json-1 | 1 | [S7 7.11](S7-persistence.md) | — | [exports/](vectors/README.md#export-fixtures) |
| Component snapshot (contract 1.0) | `awere.snapshot` | 1 | none | evidence | awere-json-1 | 1 | [S7 7.11.1](S7-persistence.md) | — | — |
| Origin (contract 1.0) | `awere.origin` | 1 | none | evidence | awere-json-1 | 1 | [S7B 7B.7](S7B-record-formats.md#7b7-origin-awereorigin-1) | — | [derive-1](vectors/derive-1.json), [exports/](vectors/README.md#export-fixtures) |
| Framework state | `awere.framework-state` | 1 | none | evidence | awere-json-1 | 1 | [S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1) | [1.0](schema/awere/schemas/framework-state-1.0.json) | [fold-1-*.json](vectors/README.md), [derive-1](vectors/derive-1.json) |

## Journal payloads

The header selects the payload by `record_type` and `record_version`. See [S7B 7B.1](S7B-record-formats.md#7b1-common-forms-and-registry) for dispatch and identifier spelling, the [journal schema](schema/awere/schemas/journal-record-1.0.json), [payload vectors](vectors/records-1.json), [fold vectors](S7B-record-formats.md#7b6-vectors) and [network vectors](vectors/network-1-records.json).

| Kind | Version | Record types |
|---|---|---|
| causal | 1 | `run.attempt_started`, `run.called`, `run.committed`, `run.framework_event`, `run.initialized`, `run.instance_initialized`, `run.rejected`, `run.stopped`, `run.violation` |
| consequence | 1 | `run.dropped`, `run.dynamic_instance`, `run.ended`, `run.pending_end` |
| evidence | 1 | `run.evidence`, `run.network` |
| control | 1 | `run.attempt_ended`, `run.caught_up`, `run.checkpoint_published`, `run.failed`, `run.held`, `run.hold_expired`, `run.host_started`, `run.outputs_captured`, `run.paused`, `run.recording_selected`, `run.resumed`, `run.retried` |

## Tags

[S9 9.16.3](S9-containment.md#9163-run-tags) defines tag conditions. Parameters are sibling members, except that `ID` in the probe-failure text is replaced by the exact probe id.

| Tag | Parameters | Defined in |
|---|---|---|
| `mediator_unconfined` | none | S9 9.6.3 |
| `containment not as claimed: probe ID failed` | `probe` | S9 9.16.1 |
| `outside_help_possible` | `instance` | S9 9.7.3 |
| `inter_component_covert_channel_possible` | `instance` | S9 9.7.3, 9.12 |
| `wildcard_with_credential` | `instance` | S9 9.7.3 |
| `loopback_network_route` | `instance`, `route`, `address`, `port` | S9 9.6.2 |
| `private_network_route` | `instance`, `address` | S9 9.6.2 |
| `network_outside_execution` | `instance`, `count` | S9 9.6.8, S7 7.7.1 |
| `non_restorable_external_state` | none | S9 9.10.5 |
| `uncertain_calls_unacknowledged` | `count` | S9 9.10.7 |
| `live_external_calls_in_rerun` | `count` | S9 9.14 |
| `restore_duplicates_overlapped` | `count` | S7 7.12.5 |
| `package_requests_lost` | `count` | S9 9.6.9 |
| `package_requests_unconsumed` | `count` | S9 9.6.9 |
| `package_lost` | `package` | S9 9.6.9 |

## Scope

Journal payloads carry their version in `record_version`. Schema documents
version the described schema independently of the schema language.
