# S2. Component model

This chapter defines component declarations, lifecycle and conformance.

## 2.1 Terminology

| Term | Definition |
|---|---|
| **Component** | A packaged unit of behaviour with a manifest, run as instances. |
| **Instance** | One running occurrence of a component in a run, identified by an instance id. Exactly one instance runs in one host process in one sandbox ([S5 5.1](S5-host-protocol.md#51-roles-and-trust)). |
| **Manifest** | The component's declarations (2.3), shipped with its package and fixed in the lock by digest. |
| **Author** | Whoever writes a component. An author may use an SDK or write a host that speaks the wire protocol directly (2.13 item 1, S5). |
| **World, Agent** | What a component does in a study: the environment, and the actor under study. These are not framework concepts: no declaration names them, and the framework treats every causal component alike. |

## 2.2 Categories

Each component has one category.

| Category | Treatment |
|---|---|
| `causal` | Receives and sends messages that can change the trajectory. The framework schedules it, includes it in safe-time computation and handles its failures under [S10](S10-run-control.md). |
| `evaluator` | Reads outputs and evidence from run exports and checkpoints ([S8](S8-observation.md)). It runs outside the host protocol and the causal schedule, sends nothing to causal components and can be run again. Its failure leaves the run's outcome unchanged. |

## 2.3 Declarations

The manifest declares:

| Field | Values | Default | Effect |
|---|---|---|---|
| `category` | `causal` \| `evaluator` | `causal` | 2.2 |
| `entry` | string | required | the entry name, interpreted by the host program ([S5 5.2.2](S5-host-protocol.md#522-bootstrap-contract)) |
| `ports` | list of port declarations (S3) | required | inputs and outputs, each with a schema id and version |
| `config_schema` | schema `{id, version}` ([S3 3.2](S3-ports-and-compatibility.md#32-schemas)) | required | the schema that the instance's `config` must conform to (S6) |
| `driving` | `advance` \| `real` | `advance` | 2.11; [S4 4.3](S4-time-and-scheduling.md#43-clock-modes) |
| `duration_source` | `declared` \| `measured` | `declared` | [S4 4.4.2](S4-time-and-scheduling.md#442-duration-source) |
| `image` | `{digest, reference?}`: an OCI image by the digest of one platform's manifest | none | the component's environment; sets its floor to L2 (item 9; [S9 9.4.9](S9-containment.md#949-component-environments-at-l2)) |
| `min_isolation` | `L3` \| `L4` | none | raises the floor of the component's level (item 9) |
| `snapshot_directories` | list of directories | none | directories that the framework captures and restores (item 10; needs `snapshot`) |
| `output_directories` | list of directories | none | directories whose files are results, read when the instance ends (item 12) |
| `network` | list of needs `{name, bound?, optional?, credentials?}` | none | the names the component reaches over the network, and for a credential its position and where the program reads the placeholder (item 11) |
| `views` | list of `{format, version}` | none | the view formats the component may emit (item 11) |
| `lookahead` | duration ≥ 0 | 0 | [S4 4.4.1](S4-time-and-scheduling.md#441-lookahead-and-floors) |
| `snapshot` | bool | false | the component supports capture and restore (2.7) |
| `deterministic` | bool | false | behaviour depends only on configuration, state, inputs and timers (item 1) |
| `retry` | `none` \| `single_step` | `single_step` for a `deterministic` component, else `none`; resolved at planning (S6) | whether a failed call may be retried automatically ([S10 10.5](S10-run-control.md#105-retries)) |
| `credentials` | list of needs `{name, use, destination \| scope}` | none | every need requires a grant in the run spec ([S5 5.9](S5-host-protocol.md#59-credentials)). |
| `host` | `{command: [program, argument, ...]}`: the program is a path relative to the bundle root, the arguments are fixed | required (no default host) | the host program of the component ([S5 5.2.1](S5-host-protocol.md#521-launch) item 7) |
| `protocol` | supported S5 version range and required features | required | [S5 5.6](S5-host-protocol.md#56-handshake) |
| `data` | `{name: {mount, mode?, bound?, optional?}}` | none | item 8; [S5 5.2.1](S5-host-protocol.md#521-launch) |

1. **Claims.** `snapshot` is the capability to capture and restore state. The
    `deterministic` claim applies at every configuration and isolation level,
    including debug. Routed replies count as inputs; any path around the routes
    makes the component nondeterministic. Other unmediated effects also make
    a component nondeterministic. A component that makes concurrent
    untagged requests and declares determinism claims its behaviour is independent
    of reply order ([S5 §5.7.5](S5-host-protocol.md#575-network-in-an-execution)).
    The run computes whether it has [recorded inputs](S7-persistence.md#79-reproducibility-layers).

2. **Restatement.** The host restates its declarations during the handshake
    ([S5 §5.6](S5-host-protocol.md#56-handshake)). The author is responsible for
    agreement between the declarations and the code. See §2.13 for conformance
    and [S5 §5.14](S5-host-protocol.md#514-validation-duties-of-the-framework)
    for runtime validation.

3. **Lock settings.** Per-instance settings such as `input_acceptance` and
    `run_ending` are fixed in the lock ([S6](S6-declarations-and-locks.md)).

4. **Host program.** The manifest is `awere.manifest` version 1. Its
    `host.command` is a nonempty list of strings. The first names a regular,
    executable file relative to the bundle root, without `.`, `..` or empty path
    segments or backslashes. The remaining strings are fixed arguments and may
    be empty. Every element MUST be NUL-free. Locate a NUL refusal at its array
    index. The host interprets `entry`. See [S5 §5.2](S5-host-protocol.md#52-launch-and-bootstrap) for
    launch and bootstrap and the [Python packing reference](../reference/api/declarations.md#python-packing)
    for the SDK launcher.

5. **Two forms of a component.** A component is authored as a **development directory** and travels as a **package**:

    | Development directory | Package | Required | Content |
    |---|---|---|---|
    | `manifest.json` | `manifest.json` | yes | the manifest, `awere.manifest` version 1 |
    | `bundle/` | `bundle.tar` or `bundle.tar.gz` | yes (exactly one) | the **bundle**: every file of the component, its code, resources, readme and host program |
    | `data/<name>/` | `data/<name>.tar` or `data/<name>.tar.gz` | as declared in item 8 | the **data part** of the entry |
    | `conformance.json` | `conformance.json` | no | the component's conformance scenario (2.13 item 4, package form) |
    | `conformance-objects/` | `conformance-objects.tar` | optional, requires a scenario | request objects or network bodies |

    Install, planning, pack and check refuse other entries with
    `package_entry_unknown`. In a development directory ignore entries beginning
    with `.` at every level. Each data part contains at least one file
    (`data_part_empty`), and the manifest determines which parts are required
    (item 8). Planning by path and component check accept either form. The
    component pool, installation and experiment export use the packed form.

    Packing copies the exact manifest bytes, even if they are noncanonical,
    packs the bundle and data, and writes the scenario in the package form
    (§2.13 item 4). Refuse a non-development input with `package_invalid`.
    Refuse a host path outside the packable bundle with `host_program_outside`,
    a missing regular host file with `host_program_missing`, and a host file
    without its owner-execute bit with `host_program_not_executable`.
    Refuse links with `source_link_present`, special files, and schema documents
    in the bundle (`component_schema_present`,
    [S6 §6.2](S6-declarations-and-locks.md#62-resolution)).

    | Applies to | Tar requirements |
    |---|---|
    | Package members | Relative UTF-8 paths, without `.`, `..` or empty segments. Regular files and directories only. Modes are 0755 for executable files and directories and 0644 for other files. Paths are unique, a file cannot have descendants and a directory must contain a file. The bundle and data parts may use gzip. Each object member is named `sha256-<hex>`. |
    | Writers | Write pax with explicit directory entries, sort entries by path, and use mtime 0, uid and gid 0 and no user or group names. Pack writes uncompressed parts by default. |
    | Readers | Accept pax, ustar and GNU tar with valid effective members, including implicit parent directories. The writer's order, times and owners are immaterial. Refuse invalid members with `bundle_entry_invalid` and an unreadable tar with `bundle_unreadable`. See [S7A reader checks](S7A-export-formats.md#reader-checks) for limits. |

6. **Package digest.** Hash the following byte sequence with SHA-256. All
    lengths are unsigned 8-byte big-endian integers. First write the length
    and exact bytes of `manifest.json`. Then frame each file as the length and
    UTF-8 bytes of its path, one byte (1 if executable, 0 otherwise), and the
    length and bytes of its content. Frame the files in this order:

    - every bundle file in path order;
    - each data part in name order, its files in path order under `/data/<name>/`;
    - when present, `/conformance.json` with executable flag 0;
    - every member of `conformance-objects.tar` in path order under
      `/conformance-objects/`, including unreferenced members.

    Only the executable bit contributes file metadata. Tar order, compression
    and writer have no effect on identity. A development directory has the same
    digest as its packed form. Dependencies from the environment are outside
    the bundle digest. See the [package vectors](vectors/package-1.json).

7. **Entry resolution.** The host resolves the entry inside its bundle.
    Planning leaves the entry opaque
    ([S5 §5.2.1](S5-host-protocol.md#521-launch)). The
    [SDK packing reference](../reference/api/declarations.md#python-packing)
    describes Python import checks and its launcher.

8. **Data entries and mounts.** Names match `[a-z][a-z0-9-]*`. Each entry
    requires `mount`. The default `mode` is `rw`; the other mode is `ro`.
    `bound` and `optional` default to false and writers omit false flags. A
    bound entry MUST explicitly declare `mode: ro`. An unbound entry cannot
    be optional (`manifest_invalid`).

    Ordinary entries and optional bound entries require a package part
    (`data_part_missing`); a required bound entry takes only an experimenter's
    binding. Refuse a part with no eligible entry (`data_part_undeclared`).
    An optional bound entry without a binding uses its package part.

    Mounts are absolute or relative to the working directory. Paths have no
    empty, `.` or `..` segments. Equal or nested mounts and any overlap of a
    snapshot or output directory with a read-only entry are refused
    (`manifest_invalid`). At manifest read, refuse an absolute mount touching
    a [reserved path](S9-containment.md#949-component-environments-at-l2)
    at every isolation level (`manifest_invalid`). At debug, an absolute
    unbound entry is `data_mount_unsupported`. Bound entries stay outside the working directory
    at debug. At L2 a bound source or the optional default takes precedence
    over image files at the mount. A binding overrides the optional part.

    Data is prepared before the host starts. Writable parts start fresh
    before each restore, and a binding is resolved again. Bound directories
    stay outside file state that restore can capture, overwrite or clear.
    The framework records no data changes. See
    [S5 §5.2.1](S5-host-protocol.md#521-launch) for the handles and
    [S9 §9.4.9](S9-containment.md#949-component-environments-at-l2) for
    mount placement, read-only enforcement and restore order.

9. **Image and floor.** The `image.digest` identifies one platform's OCI
    image manifest. Refuse an index digest. The optional `reference` locates
    the image. A run spec cannot override the image. An image sets the floor
    to L2. `min_isolation` can set it to L3 or L4. See
    [S9 §9.4.1](S9-containment.md#941-sandbox-everywhere-debug-mode)
    for refusal below the floor.

10. **Snapshot directories.** Require `snapshot: true`. Paths are relative to
    the working directory or at or below absolute `rw` mounts, with no repeats.
    Capture and restore are the framework's responsibility. The framework
    restores them before the host starts. See
    [S7 §7.11.1](S7-persistence.md#7111-composition) for tree names, node types
    and modes, [S5 §5.7.4](S5-host-protocol.md#574-snapshot) for size limits
    and refusals, and [S9 §9.4.9](S9-containment.md#949-component-environments-at-l2)
    for the walk and restore order.

11. **Network names and views.** A bound name matches
    `[A-Za-z][A-Za-z0-9_-]*`. `bound` defaults to false and is omitted when
    false. A manifest can declare a bound name without credentials. A
    credential specifies its request position and where its placeholder is
    supplied. Network names are unique across bound and host declarations.
    Refuse a repeated need name across manifest `credentials` and all network
    credentials. The declaration grants nothing. See [S9 §9.6.2](S9-containment.md#962-routes)
    for route binding and refusals, [S5 §5.2.1](S5-host-protocol.md#521-launch)
    for the handle supplied on each attempt and [S6 §6.6](S6-declarations-and-locks.md#66-planning-checks)
    for features that are unavailable.

    A view declares a format name the author owns, unique within the
    manifest, and a version. The component can emit it during `advance`
    ([S8 §8.2](S8-observation.md#82-views)).

12. **Output directories.** Use the same path rules as item 10. Output paths
    cannot repeat or nest, and must be disjoint from snapshot directories.
    A declaration selects an existing location for capture and creates no
    separate mount at any isolation level. It is allowed with `snapshot: false`.
    Capture them when the instance ends, including removal and host
    termination or failure, as far as they can be read. The capture is
    recorded in `run.outputs_captured` ([S7 §7.5.1](S7-persistence.md#751-journal)).
    An unreadable or refused directory yields its refusal code and an
    `output_directory_refused` notice, with no tree and no change to run
    state. With `snapshot: true`, these trees are also captured at every
    checkpoint and restored with the snapshot directories. The framework
    makes no guarantee about host-side visibility while a run is in progress.
    Export is a separate experimenter action after the run. The framework exports a tar
    and never writes the result files in place. [S11 §11.3](S11-command-line.md#113-commands-and-options)
    defines the export.

### 2.3.1 Releases

A release groups component packages and schemas under a name and version. Its manifest is
`awere-release.json`, an `awere.release` document of version 1
([schema](schema/awere/schemas/release-1.0.json)). Its `name` consists of lowercase kebab
segments (`[a-z0-9]+(-[a-z0-9]+)*`) joined by dots. A one-segment name is private. In a registry, the first segment of
a published name identifies its publisher. The first segment `awere` is reserved, so
readers and writers refuse these release names with `release_name_reserved`.
The `release_version` is SemVer 2.0 without build
metadata and is compared for equality. Optional `metadata` and `annotations` follow the
manifest rules (S0 0.6).

A packed manifest has both indexes:

- `components` maps names matching `[a-z][a-z0-9-]*` to `{digest}`. Each digest is
    the package digest of `components/<name>/` (2.3 item 6). The manifest inside each
    package identifies a component or a network package (S9 9.6.9).
- `schemas` lists `{id, version, digest, vectors?}` by id and then by numeric schema
    version, with no repeated pair. The digest identifies the schema document at
    `schemas/<id>/<major>.<minor>.json`. When present, `vectors` is the SHA-256 digest
    of the exact bytes of `vectors/<id>/<major>.<minor>.json`.

Both indexes can be empty. A release with no components has no `components/` directory.
A source release omits both indexes. Each component directory in a source can be a development
directory or a package. At every level entries starting with `.` are ignored. Any other
entry outside the defined layout is refused with `release_entry_unknown`.

The release digest is the SHA-256 digest of the manifest's canonical `awere-json-1` bytes.
Bundle compression has no effect on package or release identity.

An installed component has the release name, a dot, and the short name from the
release, for example `alice.guess-game.guesser`. The last segment is the short
name. Its version is the release version. Network packages use the same rule.
Run specs, change sets and the experiment index refuse an installed name whose
first segment is `awere` with `component_name_reserved`.
The installed name and version are outside the component manifest and package
digest. Two installed versions can have the same digest.

A release may contain any schema below `<name>.`. It may carry a foreign schema only if a
component's `config_schema` or a port references the exact id and version
(`schema_id_outside_release`). A required foreign schema can be supplied by another release
at install time (S6 6.2). Built-in schema ids are refused with `schema_id_builtin`.
Schema layout, minor evolution and vectors are checked as specified in
[the schema language](schema/README.md#releases).

Verify a packed release by recomputing its indexes. A valid index that differs
from the computed contents gives `release_index_mismatch` (validity). An invalid
header or index shape is an engineering refusal.

Install all components and schemas by default. When selecting components,
install those components and only their required schemas from the release.
Every required schema MUST be built in, in the pool or supplied by the release.
Refuse an unknown selection with `release_component_unknown`. If an installed
name and version already identifies a different package digest, refuse with
`component_version_conflict`, name both digests and direct the caller to use a
new version. See [S7 §7.4.1](S7-persistence.md#741-working-store) for publication.

See [SDK project packing](../reference/api/declarations.md#python-packing)
for the reference SDK's release authoring workflow.

## 2.4 Lifecycle

```
launch → hello/welcome → credentials → initialize | restore → { advance | capture }* → close
```

1. **`initialize(config, timebase, t0, environment)`** returns zero or more
    initial timers and produces no outputs. [S4 §4.5](S4-time-and-scheduling.md#45-the-advance-call-scheduler-side)
    governs the first call.

2. **`restore(config, timebase, t, environment, snapshot)`** starts from a
    component snapshot. See [S5 §5.7.1](S5-host-protocol.md#571-lifecycle-calls-framework-host-the-host-answers-with-re)
    for the exchange and [S10 §10.3](S10-run-control.md#103-holds) for refusal.

3. **`config`** is causal, locked and digest-bound. Launch-spec environment
    variables are causal configuration ([S6](S6-declarations-and-locks.md)).

4. **`environment`** provides the scratch and workspace paths. They and the
    bound paths in `AWERE_DATA_MOUNTS` are non-causal handles. Read bound paths
    at each start and keep them out of state. Components MUST NOT branch on
    isolation level or on non-causal handles ([S4 §4.14](S4-time-and-scheduling.md#414-bound-invariance)).

5. **Scratch.** The working directory is private and fresh each attempt.
    Components MUST put state they need after restore in the snapshot.
    [S9 §9.4.9](S9-containment.md#949-component-environments-at-l2) defines
    scratch lifetime and data placement.

6. **Instance name.** The bootstrap's instance id is the fixed instance's name
    or the dynamic instance's in-run name, `<group>-N` ([S3 §3.8](S3-ports-and-compatibility.md#38-dynamic-instances)).
    It is causal and remains the same across attempts and derivations. The
    SDK exposes it from initialization or restore. See
    [S4 §4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch) for the effect
    of renaming and [S7 §7.3.2](S7-persistence.md#732-run) for run identity.

## 2.5 Obligations during `advance`

During `advance(t, bound, timers, inputs)` a component MUST:

1. **R1, report future activity as timers.** Act inside calls and report future
    activity of its own accord as timers.

2. **R2, respect lookahead.** Follow the output floors of
    [S4 §4.4.1](S4-time-and-scheduling.md#441-lookahead-and-floors).

3. **R3, return on output or end.** Return at the time of the output or end.
    To continue after an output, return a timer at that time.

4. **Stay within the bound.** Do work before the bound. Work that reaches the
    bound becomes a timer.

5. **Consume the batch.** Consume every delivered timer and input. For later
    action on an input, keep it in component state.

[S4 §4.5](S4-time-and-scheduling.md#45-the-advance-call-scheduler-side) defines
scheduling, consumption and `wake_on`. [S3 §3.4](S3-ports-and-compatibility.md#34-requests-and-replies)
owns request and reply routing. [S4 §4.14](S4-time-and-scheduling.md#414-bound-invariance)
defines which changes must preserve results. Use the environment supplied by
the framework for effects ([S9](S9-containment.md)).

## 2.6 End of a component

A component returns `end` as soon as it decides to end. Only instances marked
`run_ending` can end the run. [S4 §4.12](S4-time-and-scheduling.md#412-end-of-a-run)
defines when the end takes effect and how inputs and outputs are recorded.
Components signal a need for attention through ordinary messages and report
failures through [S5 §5.12](S5-host-protocol.md#512-failures).

## 2.7 Capture and restore

1. A component that declares `snapshot` MUST answer `capture` at every call
    boundary with a complete snapshot.
2. The host owns the names and contents of its snapshot entries. The framework
    stores and returns their JSON or binary contents unchanged. The entry and
    identity exchange is defined in [S5 §5.7.4](S5-host-protocol.md#574-snapshot).
3. Timers and pending inputs are framework state and stay outside the
    component's snapshot.
4. Without a snapshot, see the catch-up rules in [S10 §10.6](S10-run-control.md#106-catch-up-after-a-failure).
5. [S7 §7.11.3](S7-persistence.md#7113-author-snapshots-and-system-captures)
    defines the recorded capture kinds. Real components have no capture (§2.11).

## 2.8 Evidence

1. **What evidence is.** Evidence is a separate output stream for observation, analysis and audit. A component writes it during an execution (S5 5.7.3).

2. **Never delivered to causal components.** Evidence is never delivered to a causal component, including monitors. Recording settings therefore cannot change behaviour. Evaluators read it from run exports and checkpoints (2.2).

3. **Failed executions.** Evidence written during an execution that fails is kept and marked as coming from a failed execution.

4. **Data protection.** Evidence follows the export protection of its run (S7 7.4.4 and S9 9.9).

## 2.9 Control inputs

1. **No control calls.** A component that accepts runtime control declares an input port for it, with role `control` in S3. Control messages are ordinary inputs on that port.

2. **Where control messages come from:**

    - planned injections in the lock;
    - a control component that is part of the experiment;
    - an injection made by derive (S10).

3. **Users do not change a component mid-run.** Changes to content go through derive (S10).

## 2.10 Monitors

A monitor is an ordinary causal component.

| Placement | How it is wired | What it can do |
|---|---|---|
| **Inline gate** | between an Agent and the World | stops an action before it takes effect |
| **Parallel tap** | receives copies of messages ([S3 3.3](S3-ports-and-compatibility.md#33-connections)) | stops the run after it notices something |

A monitor that can stop the run is declared `run_ending`. Its halt is a
valid outcome. A tap follows [directed delivery](S3-ports-and-compatibility.md#33-connections)
and cannot prevent an action already sent. An inline gate can withhold the
action. Monitors receive port messages. Evaluators can read all outputs and
evidence from the export. Hard limits belong to [containment](S9-containment.md).

## 2.11 Real components

A component with `driving: real` has its own clock. See the
[deferred real-time design](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s4-time-and-scheduling)
and the wire messages in [S5 §5.11](S5-host-protocol.md#511-real-components-feature-real_component).

## 2.12 Failures

A component reports a failure at the protocol boundary and MAY add a stable
`code`, its `component_diagnosis` and opaque `detail`
([S5 §5.12](S5-host-protocol.md#512-failures)). The framework classifies by
boundary. A protocol violation is a validity failure, with its reporting and
outcome defined in [S10 §10.7](S10-run-control.md#107-run-end-and-monitors).
[S10 §10.5](S10-run-control.md#105-retries) defines retry eligibility and budgets.

## 2.13 SDKs and conformance

1. **SDK freedom.** A host can implement protocol 1 directly or use an SDK.
    [S5](S5-host-protocol.md) defines the protocol. SDKs can map declarations
    and protocol to the idioms of their language and run in the component's
    environment.

2. **Python SDK.** See the [declaration and packing reference](../reference/api/declarations.md),
    [pack command reference](../reference/cli/awere-sdk.md#awere-sdk-pack)
    for syntax and class selection with `--component`, the
    [handler reference](../reference/api/components.md) and
    [SDK state format](../reference/sdk-state.md). The state vectors
    [pin payload positions](vectors/sdk-state-1-positions.json) and
    [exercise additive field restore](vectors/sdk-state-1-fields.json).

3. **Component conformance suite.** Every component SHOULD pass the suite,
    which uses the protocol. Here, a determinism claim means either the
    manifest or scenario declares determinism. The report gives a reason
    with each skip or failure.

    | Check | Passes when | Fails when | Skips when |
    |---|---|---|---|
    | `run` | the scenario completes and every request is sent and answered | the scenario fails or ends with a request unsent or unanswered | |
    | `snapshot_round_trip` | capture → restore → capture gives an identical second capture, and with a determinism claim the restored host continues identically | a required capture or restore fails, or a required comparison differs | snapshots are disabled or there is no call to check |
    | `capture_every_boundary` | every capture succeeds, and with a determinism claim the results with captures equal the results without captures | a capture fails or changes the results being compared | snapshots are disabled |
    | `bound_invariance` | results agree under two different legal bound partitions | the partitions give different results | measured or routed instances fix the bound partition |
    | `policy_invariance` | results agree under `never` and `threshold` eager advance | the policies give different results | the run has measured instances |
    | `non_causal_handles` | with manifest `deterministic: true`, varied paths, credentials and execution and input ids leave results unchanged. With `snapshot: true`, captures contain none of those handles, including in file contents, names and link targets | the handles affect results, a capture fails, or a capture contains a handle | the component was never called, declares neither snapshots nor determinism, or capture side effects prevent the comparison |
    | `obligations` | results obey the component obligations in §2.5 | a bound, stamp or timer violates those rules | |
    | `lookahead` | no output is early | an output precedes its floor | the lookahead is zero |
    | `determinism` | re-executing journaled inputs reproduces the outputs | re-execution differs from the journal | the component was never called or there is no determinism claim |
    | `declarations` | the `hello` restatement matches the manifest | the restatement differs from the manifest | |

    Compare portable values by [S1 equality](S1-data-model.md#13-equality) and
    compare object positions and content separately. Report capture side
    effects in the capture-at-every-boundary check.

    Use a temporary work directory by default and remove it on exit. An explicit
    `--work` keeps runs and components and preserves an existing experiment schema
    pool. Use a separate schema pool for the suite. The default seed is 1 and the
    timeout is 900 seconds per run. A package scenario defaults to `debug`. A run-spec
    scenario keeps its own levels. `--isolation` overrides every instance's level.
    Check containment once for the suite and report a refusal as failure of the
    `run` check. Omitted checks remain untested.

    Apply `--restore-points` independently per instance (default 5, minimum 2).
    For n boundaries and a limit k below n, sample zero-based indices
    round(i × (n − 1) / (k − 1)) for i from 0 to k − 1, rounding ties to even.
    `--thorough` tests a middle partition as well as the smallest and largest.

4. **Scenario file.** The suite reads `awere.conformance-scenario` version 1.
    Check the format before the version, including the run-spec refusal in
    [S0 §0.4](S0-versioning.md#04-reader-policy).

    - **Package scenario.** A scenario beside the component bundle uses that
      package. A standalone file can name a package with `package`, a path
      relative to the file. With no path use the file's directory. Verify
      the optional `digest` and any package directory name of the form
      `sha256-<hex>` against the package digest before checking the component.
      Resolve the package by path. Scenario members include `config`,
      `injections`, `end`, `run_ending`, `deterministic`, `requests`,
      `dynamic_instances`, `receivers` and `network` as described below.
      A required bound entry needs a run-spec scenario with `data_bindings`.
    - **Run-spec scenario.** `{run_spec, deterministic}` names a run spec by
      path relative to the scenario. Resolve the spec's component paths
      relative to the run spec ([S6 §6.2](S6-declarations-and-locks.md#62-resolution)).
      Check its components or the selected subjects.
    - **Determinism.** In either form, the author can set `deterministic: true`
      to apply the checks in item 3 that use a determinism claim. The default is
      false. The manifest claim is independent. A flag or API argument cannot
      supply the scenario claim. The report records the scenario claim.
    - **Injections and requests.** Injections have `{at, port, value}`
      and obey [S10 §10.9](S10-run-control.md#109-injections).
      Refuse an injection on a request input. Each `requests` entry has
      `{at, port, value}`, with optional object fields defined below.
      Its `at` is a whole number of nanoseconds before `end` and its
      `port` is a request input. The suite wires one requester instance
      to the named request inputs and wires every reply output back to it.
      It emits each request with an id. Validate and journal replies
      normally. An unsent or unanswered request fails the `run` check.
    - **Dynamic instances.** If the subject has a dynamic-instance
      request port, the package scenario's run has one dynamic group
      managed by `subject`. Its component is a stub with inputs matching
      the subject's plain outputs, no timers and no outputs. Connect those
      subject ports to the group and route manager replies under
      [S3 §3.8](S3-ports-and-compatibility.md#38-dynamic-instances).
      In `dynamic_instances`, `group` defaults to `member` and is a Name,
      and `max_instances` defaults to 3 and must be an integer of at least 1.
      Refuse this member for a component without a dynamic request port
      (`scenario_invalid`, pointer `/dynamic_instances`). The stub has
      no checks of its own.
    - **Receivers.** Each name in `receivers` adds a stub connected from
      every plain subject output. Without a receiver or group connection,
      a directed output fails with `output_receiver_unknown`. A run-spec
      scenario uses its own connections.
    - **Network.** `network` maps declared unbound names to lists of
      exchanges in the [S7 §7.11.1 settlement form](S7-persistence.md#7111-composition).
      Read request and reply bodies by digest from `conformance-objects.tar`.
      Serve each list in order without contacting a destination. A miss
      stops the run with `recording_miss` ([S7 §7.12.3](S7-persistence.md#7123-matching-replies)).
      Re-execution uses the scenario run's own records. Use a run-spec
      scenario for route bindings or simulated services.
    - **Credentials.** Refuse a `credentials` member with `scenario_invalid`
      and a fix naming `--credential`. A package scenario gives each
      declared need a different id `credential-<n>`, where n is the
      need's place in manifest order. The grant's use and scope come from
      the need. In either scenario form, generate a fresh random synthetic value
      with prefix `awere-synthetic-` per granted id without an explicit binding.
      The suite reads the environment
      only for an explicit `--credential NEED=ENV` binding (the API's `credentials`).
      Check the need name against the declarations before reading `ENV`.
      Refuse an undeclared need with `credential_need_not_declared` without
      repeating the binding. For a package scenario, set
      `allow_insecure_credentials: true` on the subject when it declares
      an `insecure_plaintext` need. A run-spec scenario keeps its own
      allowance ([S5 §5.9](S5-host-protocol.md#59-credentials)).
    - **Request objects.** Use the [S5 §5.7.2 message form](S5-host-protocol.md#572-advance-and-advanced).
      The references go in `value` with their sorted, nonoverlapping JSON
      pointers in `object_pointers`. Read the member named `sha256-<hex>` in
      `conformance-objects.tar` next to the scenario. Open the tar without
      following links and require a regular file with link count 1. Bound
      each referenced member to 8 MiB and the scenario's objects to 32 MiB,
      verify size and digest, and validate each request against its port
      schema with references in place before running the scenario. The generated
      requester serves the verified bytes from its own package, whose digest
      binds those bytes.
    - **Development objects.** Outside a package, requests can instead use
      `objects` entries of `{pointer, file, media_type}`, with `null` at
      each pointer and `file` below the scenario's directory. In a
      development directory the files are under `conformance-objects/`.
      Apply the same reading rules. Ignore hidden entries there and refuse
      references to them (`scenario_invalid`). Refuse any link or special
      file in that tree even if unreferenced (`source_link_present`).
      A package refuses the development object form
      (`scenario_needs_development`). Pack replaces each file with a
      member named by digest, inserts the reference and pointer, and
      writes canonical JSON. Copy a scenario without development objects
      unchanged. See `convert-development-scenario` in the
      [package vectors](vectors/package-1.json).
    - **Component scenarios and refusals.** An embedded `conformance.json`
      cannot name `package` or `run_spec` (`scenario_invalid`). Use a
      standalone file for that. Refuse an invalid scenario before starting
      any component, with code, JSON pointer when available, reason and fix
      ([S11 §11.3](S11-command-line.md#113-commands-and-options)).
      Use `scenario_unreadable` for unreadable or malformed source text,
      `scenario_package_invalid` for an invalid selected package or digest
      mismatch, `scenario_object_unavailable` for an unavailable request object or network body,
      and `scenario_request_value_invalid` for a request value that fails its
      schema or object-pointer check. A missing check target, a subject selection
      for a package scenario, or two explicit credential bindings for one id
      give `conformance_unusable`.

5. **Report.** The report is `awere.component-conformance-report` version 1,
    the [CLI schema's](schema/awere/schemas/cli-1.0.json) `ComponentReport`,
    in the `awere.cli.conformance` envelope with suite `component`
    ([S11 §11.4](S11-command-line.md#114-documents)). A completed check of a package
    or development directory includes its `package_digest` in the envelope.
    The suite plans a package
    scenario with the checked instance named `subject`. Its requester and
    stubs implement the wiring in item 4. For identical generation inputs, their
    package digests are independent of the checker machine. A check can apply to
    the whole run or to a subject.

    <a id="214-reserved-for-future-versions"></a>

    Decisions MUST NOT depend on credentials. The suite varies them in the
    non-causal-handle check. To replay a component that uses randomness for
    decisions, keep its seed in its locked configuration or component state.

### Component grades

The component conformance suite MUST report the highest grade whose requirements
each subject meets, using the subject's manifest and its check results, including
results that apply to the whole scenario.

| Grade | Requirements |
|---|---|
| none | The conformance report has `ok: false`. |
| 1 Recorded | The manifest and schemas are valid and the conformance report has `ok: true`. |
| 2 Continuable | Grade 1, manifest `snapshot: true`, and passing `snapshot_round_trip` and `capture_every_boundary`. |
| 3 Deterministic | Grade 2, manifest `deterministic: true` and `duration_source: "declared"`, and passing `determinism` and `non_causal_handles` (including result comparison). |

A skipped or omitted required check cannot raise a grade. When snapshot checks are
incomplete, the report lists them and also lists the incomplete grade 3 checks if
the manifest declares determinism and declared durations.

With `snapshot: false` and `deterministic: true`, grade 1 also reports
`deterministic, no snapshots` and any incomplete determinism or non-causal
handle checks. The conditions for reproducibility and recovery are defined
in [S7 §7.9](S7-persistence.md#79-reproducibility-layers) and
[S10 §10.8](S10-run-control.md#108-change-sets).

The report's `grades` map has one entry for each subject. An entry gives the
grade's `name` and, when awarded, its `number`. The `untested` list groups incomplete
checks by reason. The `summary` and `next_step` fields give the text for display.
The `next_step_code` field identifies the advice in `next_step`.

| Code | When it is reported |
|---|---|
| `fix_failed_checks` | Conformance failed. |
| `snapshot_off` | The manifest disables snapshots. |
| `snapshot_untested` | Required snapshot checks are incomplete. |
| `duration_not_declared` | Grade 2 was awarded and the manifest uses measured durations. |
| `not_deterministic` | Grade 2 was awarded with declared durations and the manifest leaves determinism off. |
| `determinism_untested` | Required determinism or non-causal handle checks are incomplete for a subject that otherwise qualifies for grade 3. |
| `rerun_after_changes` | Grade 3 was awarded. |

When there is no advice, `next_step_code` is absent and `next_step` is empty.
Grades belong to the conformance report alone. Package writers and run starts MUST
operate without them. The layers of a run depend on its records and the
hypotheses of [S7 7.9](S7-persistence.md#79-reproducibility-layers).

### SDK command results

See the [SDK command reference](../reference/cli/awere-sdk.md#command-selection-and-exit-status).
