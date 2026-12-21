# AWERE vocabulary

Use these names in the specification, documentation, public APIs and formats.
The [specification](../spec/README.md) defines the contracts. Get a decision
before adding a public name that this guide does not cover. Record it here and
in its owning clause, and use the same spelling in names derived from it.

## 1. Conventions

- **Case.** Use `snake_case` for JSON members, enum values, journal record type
  suffixes and refusal and notice codes. Use `kebab-case` for CLI commands and
  options, file and directory names, and format name segments. In Python, use
  `PascalCase` for classes and `snake_case` for functions and modules.
- **Format identifiers.** Use `awere.<kebab-name>` with more dot-separated
  segments as needed. Put the version in the format's version member.
- **Refusal and notice codes.** Give each cause one `<subject>_<problem>` code,
  such as `run_id_invalid` or `component_not_found`. Apply the same convention
  to host-protocol violations. The [refusal reference](../docs/reference/refusal-codes.md)
  lists the codes.
- **Tagged unions.** Use `kind`. The current exceptions are `suite` for CLI
  `Conformance`, `pool` for install journal `Entry`, `phase` for journal
  `Network`, `from` for journal `Resumed` and `use` for credential
  identities. Journal headers identify the payload with `record_type`.
  The schema language uses `type` in type positions. The run spec's
  `eager_advance` is a struct with a `policy` member.
- **Full words.** Write `schedule`, `sequence`, `checkpoint` and `directory`.
  The accepted abbreviations are `id`, `cli`, `sdk`, `json`, `url`, `http`,
  `gc`, `ttl` and protocol names.
- **Events and journal records.** Name transitions with a past participle,
  such as `started`, `committed` or `held`. Use a noun for a thing, such as
  `evidence` or `pending_end`. Journal record types begin with `run.`.
- **Digests.** Write `sha256:<hex>` in JSON values and `sha256-<hex>` in
  path segments, including ZIP members.
- **Versions.** AWERE formats start at integer 1. The host protocol and
  bootstrap start at `1.0`. Schema documents carry the language version in
  `format_version` and their independent `major.minor` identity in `version`.
  See the [format registry](../spec/formats.md).
- **Unsupported versions.** Use `version_unsupported` when the expected
  format declares a version the reader cannot read. A missing version member
  gives a missing-member error. A missing or different format gives a format
  error. See [S0 §0.4](../spec/S0-versioning.md#04-reader-policy).
- **Singular and plural.** Use singular names for individual JSONL documents
  and enum values, such as `awere.cli.record` and `journal_record`. Use
  plurals for collections and list members. The per-view document is
  `awere.cli.views`.
- **Members.** Use `size` for byte counts, `object_pointers` for lists of
  JSON pointers into values, and `objects` for lists of object references or
  descriptions. Use `pointer` for a JSON pointer, `path` for a filesystem
  path, and `at` for a logical time.
- **Direction.** Use `sender` on inputs and `receiver` on directed outputs.
  Connections use `from` and `to` for their endpoints. Python uses `to`
  for a directed output. See [S3 §3.3](../spec/S3-ports-and-compatibility.md#33-connections)
  and the [SDK API](../docs/reference/api/components.md#directed-outputs).

## 2. Terms

| Term | Meaning | Not |
|---|---|---|
| **framework** | The process that schedules instances and records their runs. [S5 §5.1](../spec/S5-host-protocol.md#51-roles-and-trust) | orchestrator |
| **component** | A packaged unit of behaviour described by a manifest. [S2 §2.1](../spec/S2-component-model.md#21-terminology) | |
| **instance** | One running occurrence of a component. [S2 §2.1](../spec/S2-component-model.md#21-terminology) | |
| **role** | The part a port plays in message exchange. [S3 §3.1](../spec/S3-ports-and-compatibility.md#31-ports) | label |
| **category** | The declaration that a component is causal or an evaluator. [S2 §2.2](../spec/S2-component-model.md#22-categories) | role |
| **component label** | An author-chosen local key for a component reference in a run spec. [S6A](../spec/S6A-run-spec-format.md#component-reference) | |
| **name** | A caller-chosen run name or the optional name of a dynamic instance. [S11 §11.2](../spec/S11-command-line.md#112-conventions), [S3 §3.8](../spec/S3-ports-and-compatibility.md#38-dynamic-instances) | label |
| **tag** | A marker of a condition that applies to a run or its evidence. [S9 §9.16.3](../spec/S9-containment.md#9163-run-tags) | label |
| **dynamic group** | A group whose manager can add and remove instances during a run. [S3 §3.8](../spec/S3-ports-and-compatibility.md#38-dynamic-instances) | |
| **dynamic instance** | An instance created by a dynamic group's manager. [S3 §3.8](../spec/S3-ports-and-compatibility.md#38-dynamic-instances) | |
| **manager** | The static instance that controls a dynamic group's membership. [S3 §3.8](../spec/S3-ports-and-compatibility.md#38-dynamic-instances) | |
| **directed delivery** | Delivery of a plain output to its named receiver. [S3 §3.3](../spec/S3-ports-and-compatibility.md#33-connections) | |
| **project** | A directory for source or editable inputs, which can contain an experiment. [S12 §12.1](../spec/S12-sdk-projects.md#121-component-projects-and-experiments) | |
| **experiment directory** | The project's `.awere/` directory, which holds experiment state. [S7 §7.4.1](../spec/S7-persistence.md#741-working-store) | experiment folder |
| **run directory** | The directory under `runs/` for one run. [S7 §7.4.1](../spec/S7-persistence.md#741-working-store) | store |
| **working store** | The mutable store for a run's records and objects. [S7 §7.4.1](../spec/S7-persistence.md#741-working-store) | |
| **store layout** | The format of the working store. [Format registry](../spec/formats.md#formats-and-protocols) | |
| **record version** | The version of a journal or metadata payload. [S7B §7B.1](../spec/S7B-record-formats.md#7b1-common-forms-and-registry) | |
| **run spec** | The authored description of the components and conditions of a run. [S6A](../spec/S6A-run-spec-format.md#run-spec-root) | |
| **lock** | The resolved run spec, including exact package and schema identities. [S6B](../spec/S6B-lock-format.md#b2-members) | lockfile |
| **scheduling spec** | The attempt's scheduling declarations used with its journal to reconstruct state. [S7B §7B.8](../spec/S7B-record-formats.md#7b8-the-scheduling-spec-awereschedule-spec-1) | |
| **change set** | The authored changes to apply when restoring or deriving from a checkpoint. [S10 §10.8](../spec/S10-run-control.md#108-change-sets) | |
| **rerun** | A new run starting afresh from a source run's lock. [S10 §10.2](../spec/S10-run-control.md#102-commands) | re-run, run again |
| **run export** | The portable file holding a run's evidence. [S7 §7.4.4](../spec/S7-persistence.md#744-run-export) | archive |
| **checkpoint file** | The portable file holding one checkpoint. [S7 §7.4.5](../spec/S7-persistence.md#745-checkpoint-file) | |
| **experiment export** | The portable file holding an experiment and its dependency inventory. [S7 §7.4.9](../spec/S7-persistence.md#749-experiment-export) | archive |
| **carrier** | A plaintext package file, named input or attachment carried in an experiment export. [S7A §7A.4](../spec/S7A-export-formats.md#7a4-experiment-export-awereexperiment-export) | |
| **object** | Content-addressed bytes in a store or an export. [S7 §7.1](../spec/S7-persistence.md#71-terminology) | artifact, blob |
| **format class** | A format's designation as operational or evidence. [S0 §0.3](../spec/S0-versioning.md#03-format-classes) | artifact class |
| **development directory** | The unpacked form of a component used for authoring. [Own host](../docs/reference/own-host.md#development-directory-layout) | |
| **package** | The packed form of a component used for installation and export. [Own host](../docs/reference/own-host.md#package-contents-and-digests) | artifact |
| **package digest** | The content identity shared by both forms of a component. [Own host](../docs/reference/own-host.md#package-contents-and-digests) | artifact digest |
| **bundle** | The tar containing a component's code and other bundle files. [Own host](../docs/reference/own-host.md#package-contents-and-digests) | archive, package (for the code) |
| **bundle root** | The root directory of an unpacked bundle. [S5 §5.2.2](../spec/S5-host-protocol.md#522-bootstrap-contract) | |
| **code directory** | The unpacked bundle made available to a run's instances. [S5 §5.2.1](../spec/S5-host-protocol.md#521-launch) | |
| **release** | A versioned, installable collection of component packages, schemas or both. [S2 §2.3.1](../spec/S2-component-model.md#231-releases) | |
| **data entry** | A manifest declaration of data available at a mount. [S2 §2.3](../spec/S2-component-model.md#23-declarations) | |
| **data part** | The files supplied with a component for one data entry. [Own host](../docs/reference/own-host.md#package-contents-and-digests) | |
| **bound data entry** | A data entry whose content the experimenter can supply. [S2 §2.3](../spec/S2-component-model.md#23-declarations) | |
| **data source** | A pool or host directory selected to supply a bound data entry. [S6A](../spec/S6A-run-spec-format.md#authored-data-source) | |
| **mount** | The location declared for a data entry in the component's environment. [S2 §2.3](../spec/S2-component-model.md#23-declarations) | |
| **working directory** | The private scratch directory of one host. [S2 §2.4](../spec/S2-component-model.md#24-lifecycle) | |
| **node document** | The canonical list that identifies a data tree. [S7 §7.11.1](../spec/S7-persistence.md#7111-composition) | |
| **schema** | A document in the AWERE schema language identified by id and version. [S3 §3.2](../spec/S3-ports-and-compatibility.md#32-schemas) | |
| **schema language** | The language for describing AWERE values and documents. [Schema reference](../spec/schema/README.md) | |
| **message schema** | The schema of a port's values. [S3 §3.1](../spec/S3-ports-and-compatibility.md#31-ports) | |
| **config schema** | The schema of a component's configuration. [S2 §2.3](../spec/S2-component-model.md#23-declarations) | configuration schema |
| **protocol schema** | The schema of the host protocol's messages. [S5 §5.5.2](../spec/S5-host-protocol.md#552-schema) | |
| **CLI schema** | The schema of the command line's versioned output documents. [S11 §11.4](../spec/S11-command-line.md#114-documents) | |
| **built-in schema** | A schema that the framework ships and resolves without import. [Schema reference](../spec/schema/README.md#built-in-schemas) | |
| **schema pool** | The experiment's collection of installed schemas. [Schema reference](../spec/schema/README.md#the-schema-pool) | |
| **schema class** | A Python class used to describe a schema's struct or union. [Python schemas](../docs/reference/api/schemas.md#schema-declarations) | |
| **generated module** | Python bindings generated from a published schema. [Python schemas](../docs/reference/api/schemas.md#generated-names) | |
| **declaration** | A descriptor on an SDK component class for a port, timer, credential need or data entry. [Python declarations](../docs/reference/api/declarations.md#component-declarations) | |
| **bound declaration** | A declaration accessed through a component instance. [Python declarations](../docs/reference/api/declarations.md#bound-declarations) | |
| **component grade** | The conformance report's level for a subject. [S2 §2.13](../spec/S2-component-model.md#component-grades) | |
| **credential** | A value supplied from outside the experiment to grant access to an external resource. [S9 §9.8](../spec/S9-containment.md#98-credentials) | secret |
| **experiment data** | Data used or produced inside a run, including any keys or passwords that belong to the task. [S9 §9.8](../spec/S9-containment.md#98-credentials) | credential (for task data) |
| **key** | The framework's key for sealing or opening an export. [S11 §11.2](../spec/S11-command-line.md#112-conventions) | credential (for an export key) |
| **data protection** | The experiment's policy for sharing its data in exports. [S9 §9.9](../spec/S9-containment.md#99-data-protection) | |
| **egress preset** | A named policy that controls network egress. [S9 §9.7.3](../spec/S9-containment.md#973-presets) | preset without a qualifier |
| **failure preset** | A named policy for handling failures during a run. [S10 §10.4](../spec/S10-run-control.md#104-failure-presets) | preset without a qualifier |
| **real-time run** | A run whose clock is paced against wall time. [S4 §4.10](../spec/S4-time-and-scheduling.md#410-real-time-runs) | wall-clock run |
| **wall time** | Elapsed host time. [S4 §4.1](../spec/S4-time-and-scheduling.md#41-terminology) | |
| **logical time** | Time on the study's clock. [S4 §4.1](../spec/S4-time-and-scheduling.md#41-terminology) | model time |
| **logical clock** | The clock that advances by the study's times and durations. [S4 §4.3](../spec/S4-time-and-scheduling.md#43-clock-modes) | model clock |
| **item** | A pending input or timer in scheduling. [S4 §4.5.3](../spec/S4-time-and-scheduling.md#453-what-a-call-carries) | |
| **entry kind** | The form of a snapshot entry. [S5 §5.7.4](../spec/S5-host-protocol.md#574-snapshot) | entry type |
| **digest recording** | The message recording level that keeps digests in place of payloads. [S7 §7.6.1](../spec/S7-persistence.md#761-recording-levels) | digest-only (as the level name) |
| **deterministic** | The component property that the same configuration, state, inputs and timers give the same outputs. [S2 §2.3](../spec/S2-component-model.md#23-declarations) | replayable |
| **determinism** | The name of that property and of the conformance check for it. [S2 §2.13](../spec/S2-component-model.md#213-sdks-and-conformance) | replayability |
| **replay** | Reconstruction of state by reading journal records. [S7 §7.8](../spec/S7-persistence.md#78-the-transition-function-and-replay) | re-execution |
| **re-execution** | Running code again with the same inputs to reproduce its behavior. [S7 §7.9](../spec/S7-persistence.md#79-reproducibility-layers), [SDK task recovery](../docs/reference/sdk-state.md#task-recovery-checks) | replay (for running code again) |
| **recorded replies** | Replies supplied to a run from a recording. [S7 §7.12.3](../spec/S7-persistence.md#7123-matching-replies) | replay (for provider calls) |
| **coroutine handler** | An asynchronous SDK handler that runs as a task. [Python task context](../docs/reference/api/components.md#task-context) | |
| **task** | One invocation of a coroutine handler or a method declared with `@sdk.task`, from trigger to return, including its awaits. [Python task scheduling](../docs/reference/api/components.md#task-scheduling) | |
| **task mode** | The component's choice of serial or concurrent task scheduling. [Python task scheduling](../docs/reference/api/components.md#task-scheduling) | |
| **task log** | The saved history used to re-execute an open task on restore. [SDK state](../docs/reference/sdk-state.md#tasks) | |
| **isolation level** | The set of containment guarantees required of an instance. [S9 §9.4.2](../spec/S9-containment.md#942-levels) | backend |
| **backend** | An implementation of an isolation level on a machine. [S9 §9.4.4](../spec/S9-containment.md#944-backends) | isolation level |
| **floor** | The lowest isolation level allowed for a component. [S9 §9.4.9](../spec/S9-containment.md#949-component-environments-at-l2) | |
| **image** | The OCI image that defines a component's environment. [S9 §9.4.9](../spec/S9-containment.md#949-component-environments-at-l2) | |
| **profile** | The backend settings recorded for an attempt. [S9 §9.16.2](../spec/S9-containment.md#9162-effective-containment-record) | |
| **snapshot directory** | A directory declared for capture and restore by the framework. [S7 §7.11.1](../spec/S7-persistence.md#7111-composition) | |
| **bound name** | A symbolic network need mapped to a route by the run spec. [S9 §9.6.2](../spec/S9-containment.md#962-routes) | |
| **pin** | A route's explicit loopback destination. [S9 §9.6.2](../spec/S9-containment.md#962-routes) | |
| **view** | A projection of component state for display and live progress. [S8 §8.2](../spec/S8-observation.md#82-views) | frame (for the stored thing), visualization |
| **view format** | The author's name and version for a declared view encoding. [S8 §8.2.1](../spec/S8-observation.md#821-declaration-and-emission) | |
| **sync view** | A full view from which a reader can start. [S8 §8.2.2](../spec/S8-observation.md#821-declaration-and-emission) | key frame |
| **patch** | A view that updates existing display state. [S8 §8.2.2](../spec/S8-observation.md#821-declaration-and-emission) | |
| **stream** | The views of one instance in one format. [S8 §8.2.3](../spec/S8-observation.md#823-storage) | channel |
| **loss** | A dropped view or a queue of views lost before writing. [S8 §8.2.6](../spec/S8-observation.md#826-loss-and-gaps) | |
| **gap** | The state of a stream from a loss to the next sync view. [S8 §8.2.6](../spec/S8-observation.md#826-loss-and-gaps) | |
| **views setting** | An invocation's choice of view retention or sampling. [S8 §8.2.7](../spec/S8-observation.md#827-the-setting) | views mode |
| **follower** | A separate reader that follows a live run. [S8 §8.3.3](../spec/S8-observation.md#833-follow) | watcher, subscriber |
| **viewer** | An external display program that reads views. [S8 §8.5](../spec/S8-observation.md#85-viewers-and-evaluators) | |
| **hypothesis** | A named condition the verifier evaluates for a reproducibility layer. [S7 §7.9](../spec/S7-persistence.md#79-reproducibility-layers) | tag |

Use **ZIP archive** for the generic container.

## 3. Command line

- **Commands.** Use a verb for an action and a noun for its target, such as
  `export run`. Name collection and reader subcommands for what they list or
  read, such as `list schemas` and `read records`. Tool families put the
  subject first, as in `component pack` and `schema check`.
- **Options.** Spell long options out in kebab-case. The output path uses
  `-o/--out`. Reuse `-e/--experiment`, `-n/--name`, `-s/--seed` and
  `-c/--changes` for their established meanings.
- **Documents.** Use `awere.cli.<kebab-name>` for CLI output formats. Name
  a document for what it carries, such as `awere.cli.plan`, or for the
  command that produced it, such as `awere.cli.component-pack`.
- **Kinds and events.** Use `snake_case` for machine-readable kinds, such as
  `run_directory`, `run_export` and `checkpoint_file`. Event variants use
  `kind` and name the transition, such as `command_applied` or `ended`.

See the [command references](../docs/reference/cli/awere.md) for accepted
spellings and [S11 §11.4](../spec/S11-command-line.md#114-documents) for documents.
