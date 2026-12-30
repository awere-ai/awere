---
description: Use the Python runs client to launch experiments and inspect results.
---

# Runs client

## Experiment commands

::: awere_sdk.runs
    options:
      heading_level: 3
      inherited_members: [awere]
      members:
        - Experiment
        - RunPath

::: awere_sdk.runs.LiveAttempt
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3

`Experiment.plan`, `plan_derive`, `plan_restore` and `plan_rerun` use the
inputs and planning options of the corresponding start command with `--plan`.
They return the `awere.cli.plan` document with the full lock. See
[S11 §11.3](../../spec/S11-command-line.md#113-commands-and-options).

## Invocation credentials

For run operations that start or continue an attempt, pass credential
values through the `credentials` mapping from identity id to value. Supply
them on each invocation that needs them. A component explicitly granted
`insecure_plaintext` can read its value with `ctx.insecure_credential(name)`,
where `name` is the declared need. See [the delivery contract](../../spec/S5-host-protocol.md#59-credentials).

## Inputs, errors and notices

::: awere_sdk.runs
    options:
      heading_level: 3
      inherited_members: [refusal]
      members:
        - Spec
        - Changes
        - RunRef
        - component_reference
        - AwereError
        - AwereNotice
        - Refused
        - Refusal
        - RefusalClass

## Response types

These types are generated from the [CLI response schemas](../../spec/S11-command-line.md).

::: awere_sdk.runs
    options:
      heading_level: 3
      members:
        - Attempt
        - CheckpointComponent
        - CheckpointDirectory
        - CheckpointDirectoryNode
        - CheckpointDirectoryNodeDirectory
        - CheckpointDirectoryNodeFifo
        - CheckpointDirectoryNodeFile
        - CheckpointDirectoryNodeLink
        - CheckpointDirectoryObject
        - CheckpointEntry
        - CheckpointInfo
        - CheckpointView
        - Checkpoints
        - CitedObject
        - Completeness
        - ComponentCheck
        - ComponentCheckName
        - ComponentCheckResult
        - ComponentChecks
        - ComponentGrade
        - ComponentInit
        - ComponentPack
        - ComponentReport
        - Conformance
        - ConformanceComponent
        - ConformanceProtocol
        - Cut
        - CutComponent
        - CutCoverage
        - DOCUMENTS
        - Digest
        - EndedLine
        - Engineering
        - Event
        - EventCheckpointPublished
        - EventCommandApplied
        - EventConsoleClosed
        - EventEnded
        - EventHeld
        - EventResumed
        - EventStarted
        - EvidenceLine
        - ExportCounts
        - ExportWarning
        - Exported
        - ExportedCheckpointFile
        - ExportedExperimentExport
        - ExportedOutputDirectory
        - ExportedRunExport
        - ExportedSource
        - FailedCall
        - Failure
        - FailureCall
        - Garbage
        - GarbageRun
        - Hold
        - HostLogTail
        - ImageEntry
        - Images
        - Imported
        - ImportedCheckpointFile
        - ImportedRunExport
        - OutputDirectories
        - OutputOmitted
        - OutputRefusal
        - OutputTree
        - Initialized
        - InitializedCreated
        - InitializedLoaded
        - InitializedRepaired
        - Input
        - Installed
        - InstalledComponent
        - InstalledRelease
        - InstalledReleaseComponent
        - Lineage
        - LineageLevel
        - Listing
        - ListingOrigin
        - ListingRun
        - NamedDocument
        - NamedDocumentPortability
        - NetworkCondition
        - NetworkLine
        - Notice
        - Notices
        - ObjectWritten
        - PayloadCoverage
        - Plan
        - ProgressLine
        - ProgressRoute
        - ProgressInstance
        - PlanEngineering
        - PlanInstance
        - PlanNetworkName
        - PlanNetworkNeed
        - PlanReference
        - PlanSource
        - PortableReference
        - ProtocolCase
        - ProtocolCaseResult
        - ProtocolCases
        - ProtocolReport
        - ProtocolReportCounts
        - RecordLine
        - RefusalDocument
        - RefusalItem
        - RenamedDirectory
        - RunCounts
        - RunNotice
        - RunResult
        - SchemaCheck
        - SchemaCheckDocument
        - SchemaCheckProblem
        - SchemaEntry
        - SchemaSource
        - SchemaValidate
        - SchemaDocument
        - Schemas
        - Specs
        - Summary
        - TrajectoryDigest
        - TrajectoryLine
        - ViewLine
        - ViewPosition
        - UnrestorableStream
        - UntestedComponentChecks
        - Version

## Command and argument mapping

One rule serves `runs` and the `awere-sdk` command: the command you name (`awere=` takes an argument
vector such as `[sys.executable, "-m", "awere"]`; `awere-sdk` takes `--awere CMD`), else the `awere`
executable beside `sys.executable`, else `awere` on `PATH`. The first rule that applies wins, so
an environment's own `awere` is found without setting `PATH`.

`awere --version` must print the version of the SDK (the two are released in lockstep). The check
runs once per process and command. Another version is refused as `awere_version_unsupported`, a
missing command as `awere_not_found`.

`Experiment` has one method per command:

| Method | Command |
|---|---|
| `Experiment.init(path, name=, description=, from_export=, key=, expect_root=)` | `awere init` |
| `install(package)`, `import_file(file)`, `list_runs()`, `list_schemas()`, `gc(confirm=)` | `install`, `import`, `list runs`, `list schemas`, `gc` |
| `show_schema(selector)` | `show schema ID[@VERSION]` |
| `plan(spec, ...)`, `run(spec, ...)` | `plan`, `run` |
| `rerun(run)`, `restore(run, checkpoint, changes=)`, `derive(run, checkpoint, changes=)` | `rerun`, `restore`, `derive` |
| `export_run`, `export_checkpoint`, `export_experiment` | `export run`, `export checkpoint`, `export experiment` |
| `read_summary`, `read_checkpoints`, `read_checkpoint`, `read_trajectory`, `read_records`, `read_evidence`, `read_object`, `read_lineage` | `read ...` |
| `read_trajectory_digest(run, lineage=, key=, expect_root=)` | `read trajectory RUN --digest` |

`object_bytes(run, digest)` is `read_object` into a temporary file, read and removed.
`RunPath(path)` reads one run directory, run export or checkpoint file (`--path`) with the same
`read_*` methods, without the run argument.

`exp.read_trajectory_digest(run, *, lineage=False, key=None, expect_root=None)` returns
one generated `runs.TrajectoryDigest` document with `format`, `version`, `run_id`,
`lineage`, `ended` and `digest`. The digest is computed from the recorded trajectory on
each call; an unfinished history can return `ended=False`.
`runs.RunPath(path).read_trajectory_digest(*, key=None, expect_root=None)` reads a run
directory or run export. A checkpoint-only file refuses history access. Joining source
prefixes with `lineage=True` requires an `Experiment` containing the source histories;
`RunPath` has no lineage option. Both readers pass keys and root pins to the command
and raise the same refusals and protocol errors as the other readers.

A **run** argument is a selector or the `RunResult` of a run. A **spec** (and a **change set**) is a path
or the document itself. A mapping is written in a fresh temporary directory, removed when
the command ends. `base=` is the directory for resolving component paths in a spec and
rebind paths in a change set; those paths are made absolute in the temporary document.
Without `base`, use absolute paths. Nothing is written into `base`.

## Command results

A run's outcome is `result.state` (`succeeded`, `failed`, `stopped`), never an exception. A
`failed` run holds `result.failures`, a map from instance to a `Failure` (`class_`, `finder`,
`message`, `code`, `call`, `component_diagnosis`, `detail`), and `result.logs`.

| The command | Python |
|---|---|
| exit 0, or 1 with a result | the document |
| exit 2, `awere.cli.refusal` | `runs.Refused`: `.refusals` (each a `runs.Refusal` with `code`, `refusal_class`, `stopped`, `why`, `fix`, `pointer`), `.exit_status`, `.command` |
| exit 64, 70, 130, no document, a document of another format or version | `runs.AwereError`: `.command`, `.exit_status`, `.stderr` (the last 2,000 characters), `.code` |

`Refused` is an `AwereError` and the `Refused` of the authoring tools, so one handler covers both.

Notices (`run_name_shadows_id_prefix`, `weaker_setting_applied`, `bundle_modified`,
`lineage_source_needed` from `export_run` of a derived run) are issued as
`warnings.warn(runs.AwereNotice(...))`. A test can make them errors with
`warnings.simplefilter("error", runs.AwereNotice)`.

The SDK issues each `credential_destination` notice as an `AwereNotice` before
hosts start, including when driving a live attempt. The notice identifies the
live route's credential identity and destination.
