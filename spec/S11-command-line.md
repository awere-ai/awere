# S11. Command line

## 11.1 Principles

`awere` is the language-neutral interface for experimenters. Programs drive its arguments,
standard input, standard output and exit status. The
[generated command reference](https://awere.dev/latest/reference/cli/awere/) defines the grammar.
The component and protocol suites run through this interface. The Python SDK authoring commands use
its versioned documents and check the framework version before calling it. See
[S12](S12-sdk-projects.md) for SDK authoring.

## 11.2 Conventions

1. **Discovery.** With `-e/--experiment DIR`, check only DIR. Otherwise walk from the current
   directory through its parents and stop at the first marker. Any `.awere` entry marks its
   directory. Use a real `.awere/` containing a valid regular version 1 descriptor at
   `.awere/experiment.json`. See [S7 7.4.1](S7-persistence.md#741-working-store) for the store.
   A missing, linked, unreadable or invalid descriptor, or a `.awere` entry that is not a real
   directory, gives `experiment_invalid`, with a JSON pointer where applicable. An expected
   descriptor format with an unsupported version gives `version_unsupported`.
   In the absence of `.awere`, a root `experiment.json` that is a regular file or a link to one
   and parses as an object with `format: "awere.experiment"` stops discovery as a misplaced
   descriptor. Apply the same header diagnostics and refuse a valid misplaced descriptor with
   `experiment_invalid`. Skip this root-marker check inside a directory named `.awere`.
   With no marker, refuse with `experiment_not_found`. Discovery creates nothing and reads no
   experiment environment variable. See the [discovery vectors](vectors/experiment-1.json).

2. **Run selectors.** Accept a full id, an exact name suffix or a unique full-id prefix.
   Look in both `runs/` and `sources/` by default, only in `runs/` for `remove run`
   and `remove views`, and only in `sources/` for `remove source`. In that scope,
   a full id wins, then a name that matches exactly one run. If that name is also an id
   prefix for other runs, use the named run and emit `run_name_shadows_id_prefix` with
   the other full ids as subjects. Otherwise combine and deduplicate matching full ids.
   Multiple matches give `run_ambiguous` with all candidates sorted. No match gives
   `run_unknown`. Path separators and `@latest` are usage errors.
   Machine output and records use full ids. See [S7 7.3.2](S7-persistence.md#732-run)
   for the id form. An optional run name matches `[a-z0-9][a-z0-9._-]{0,63}`.

3. **Read paths.** Readers other than `read lineage` accept `--path` as an alternative to
   RUN. Combining it with RUN or `-e` is a usage error. `read trajectory --lineage`
   requires RUN and an experiment. See 11.3.2 for target restrictions.

4. **Checkpoints.** Checkpoint selectors are names or digests. `derive` may omit the
   selector only when its source is a single checkpoint file. `read checkpoints` with a
   selector shows that checkpoint and without one lists the checkpoints. With `--path`,
   omit RUN and use the checkpoint selector in the same way.

5. **Paths and names.** `SPEC` of `run` and the value of `--changes` select a path if they
   contain `/` or end in `.json`. Otherwise they select a name in `.awere/specs/` or
   `.awere/changes/`, respectively. Decide by spelling before any filesystem lookup.
   An unknown name gives `spec_not_found`. Resolve document-relative paths against the
   file's directory. Named documents forbid path references. See the
   [named-input vectors](vectors/named-inputs.json).

6. **Options.** Options are never abbreviated. `awere --version` prints the framework
   version as text and takes no command. `list` alone selects `list runs`. Its group-level
   `-e` and `--json` may come before or after the subcommand.

7. **Keys and credentials.** `--key ENV` and `--source-key ENV` read export keys as 64
   hexadecimal digits from the named variables. Run starts bind credential ids explicitly
   through `--credential ID=ENV`. Planning checks grants and reads the explicitly bound
   values it needs and can read. A plan reports required values it could not check.
   Missing or empty required values refuse before hosts start, naming the binding for the
   missing id. Values are never printed or recorded. Duplicate overrides are usage errors.
   On plan and before hosts start, report each distinct live route identity and destination
   once on standard error (`credential_destination` in JSON modes). Recorded-only routes
   need no values or notices. See [S9 9.8](S9-containment.md#98-credentials) for credential
   handling and [S2 2.13](S2-component-model.md#213-sdks-and-conformance) for
   `component check` bindings by need name.

8. **Output.** `--json` writes one document and `--jsonl` writes one document per line.
   Command output and structured refusals go to standard output. Usage errors, internal
   errors and invocation notices go to standard error. JSON modes use no colour on either
   stream. Text may use ANSI SGR. A nonempty `FORCE_COLOR` enables colour when redirected
   and a nonempty `NO_COLOR` disables it on all streams. Text progress goes only to a
   terminal on standard error and is disabled by nonempty `NO_COLOR` or `TERM=dumb`.
   Invocation notices use `awere.cli.notice` in JSON modes. In text they start with
   `note:`, omit the code and indent continuation lines. Applying weaker export protection
   (`weaker_setting_applied`) uses a warning line. See 11.3.3 for the lineage notices.
   Refusals carry a code and include a JSON pointer when they identify a location in a
   document. Write object bytes to the specified output file. A closed output pipe exits quietly with 0.

## 11.3 Commands and options

**Planning.** `run`, `rerun`, `restore` and `derive` with `--plan` MUST perform the same
read-only preparation as a start, with the same refusals, and stop before beginning the attempt. Accept and check
the start's options where possible. Combining `--plan` and `--jsonl` is a usage error.
A plan MUST start no process, make no network connection and import or execute no study
code. Leave persistent AWERE data byte-identical, including records, databases and their
write-ahead logs, objects, pools, the experiment index and the image store.
Private temporary files outside the experiment are permitted and MUST be removed before
exit. A plan MUST let active attempts keep writing while it reads. Transient reader
shared memory for an active or killed attempt may change.

Report the resolved lock and its digest, seed, instances, connections, engineering
settings and notices. Report declared network names, route decisions and credential
placements for instances and dynamic groups in `network`, an empty list when there are
none. In `references`, include each authored reference, pointer, resolved text and digest.
Use `name@version` for component resolutions and names for named data. For a dotted
component entry the authored reference is its version string. For a component label it
is the installed-component reference object. Include the operation and full lock, the
source on a continuation, and the checkpoint and changes on derive and restore when
applicable. List deferred checks in `not_checked`, including applicable backend availability,
probes, unavailable credential values and component startup. Report images deferred
to start as downloads with their image-dependent checks. See
[S9 9.4.9](S9-containment.md#949-component-environments-at-l2) for image refusals.

**Starting attempts.** `--seed` supplies the run seed when `options.seed` is absent.
A new run defaults to the name saved by `run --save`, the named input, or the lowercased
file stem if it is a valid run name. Use the run spec for `run` and the change set for
`derive`. A rerun or derive without changes has no default name. `--name` overrides the
default. With `--in-memory-input`, omit the stored input's source name and use only an
explicitly supplied run name.

`run --save` requires a spec file (`spec_file_required`). Save its exact bytes under
the exclusive experiment hold after preparation and any image download and checks,
before launch. A refusal or failure after the save keeps the name and emits
`spec_saved_run_failed`. A refusal in preparation saves nothing, leaves pools unchanged
and mints no id. A start installs accepted packages, packing named development paths as
needed. See [S7 7.4.1](S7-persistence.md#741-working-store) for locking and publication.
A rerun starts afresh with the seed of the source lock selected by
[S7 7.3.2](S7-persistence.md#732-run), which also defines `rerun_of`.
Restore continues a local run and gives `run_imported`
for an imported source. Derive starts a new run from a checkpoint. Preserve every
isolation level when rerunning, restoring or deriving
([S10 10.2](S10-run-control.md#102-commands)). Verify source pool packages first
(`package_modified` on modification).

`--views` applies to the attempt, defaults to `all` and is never inherited.
[S8 8.2.7](S8-observation.md#827-the-setting) defines sampling and recording.
The containment options act on the invocation. See [S9 9.4.4](S9-containment.md#944-backends)
for backend selection, [S9 9.4.9](S9-containment.md#949-component-environments-at-l2) for
images and data mounts and [S9 9.16](S9-containment.md#916-probes-effective-containment-and-tags)
for probe acceptance, effects and tags. Accept failed probes by exact id, one per
`--accept-probe-failure`. A start writes `bundle_modified` to standard error if the attempt
reports changed code ([S5 5.2.1](S5-host-protocol.md#521-launch)).

<a id="118-reserved-for-future-versions"></a>

### 11.3.1 Live control and events

The four starts run in the foreground. Apply the console's lines in order from standard
input or, when specified, from `--commands FILE`. Read the file as UTF-8 before starting.
An unreadable file gives `commands_unreadable`. Trim each line and ignore blank lines and lines
beginning with `#`. The console takes `pause`, `resume`, `checkpoint`, `stop` and `stop --now`.
Control belongs to the foreground process. End of console input while paused stops the
attempt. See [S10 10.2–3](S10-run-control.md#102-commands) for command effects and hold
handling, including the failure-boundary checkpoint for an abandoned hold.

In `--jsonl`, write `started` before processing console commands, then events as they occur.

| `kind` | When |
|---|---|
| `started` | The attempt starts, before console processing. |
| `command_applied` | A pause or stop is applied, the command is unknown (`ok: false`, with an error) or it is refused (`ok: false`, one event per refusal). |
| `checkpoint_published` | An on-demand checkpoint is published. |
| `resumed` | A resume succeeds. |
| `held` | The attempt comes to rest in a hold. Report whether the console can resolve it. |
| `console_closed` | End of input stops a paused attempt. |
| `ended` | The attempt ends. Write its result as the last event. |

An invocation refused before starting writes `awere.cli.refusal` in place of the event stream.
With `--json`, report only the result as `awere.cli.run`.

### 11.3.2 Readers

Readers are read-only. RUN and `--path` can select a directory, run export or checkpoint
file, subject to the following rules. The result types are mapped in 11.4.

| Reader | Target or mode rule |
|---|---|
| `read summary` | On a run export include verified completeness, counts and warnings. Report the recorded notices, empty for a checkpoint file. In text, include granted devices with the instance's containment, giving model and driver version when available. |
| `read checkpoints`, `read object`, `read spec` | Select a checkpoint, object or stored input from the target. For stored inputs, see 11.3.4. |
| `read lineage` | Select RUN in an experiment. |
| `read trajectory` | Stream the trajectory and include batches with `--batches`. With `--digest` return one document in either JSON mode, computing the digest and end state by replay ([S4 4.19](S4-time-and-scheduling.md#419-the-trajectory)). `--json` requires `--digest`. `--batches` and `--follow` cannot be combined with `--digest`. |
| `read views` | Read a directory or a run export, with no lines when the run has no views. Use the restored-history cutoff of [S8 8.3.1](S8-observation.md#831-read-views). |
| `read records`, `read evidence` | Stream records or evidence in order. See [S8 8.3.3](S8-observation.md#833-follow) for evidence filtering. |
| `read network` | Stream every attempt's network records in journal order, including attempt and logical time (0 outside an execution). `--instance` filters by instance. |
| `read progress` | Use journal commits and retained view files in the selected history. See [S8 8.3.2](S8-observation.md#832-read-progress) for the maximum committed tick and gap counts. An ordinary progress read of a checkpoint file is a usage error. |

Every reader except `lineage` accepts `--expect-root`. A run export or checkpoint file
must match the requested content root. A run directory and a different root give
`export_root_mismatch`. With `--lineage`, verify the root of RUN before following its
sources. Join source trajectories at derivation checkpoints. Missing sources give
`source_not_found`, unreadable sources give `source_unreadable`, and a differing
`source_export_root` gives `source_export_root_mismatch` as in
[S7 7.3.5](S7-persistence.md#735-checkpoint-identity-and-origin).

`--follow` is for run directories and accepts `--jsonl` for machine output. With
`trajectory` it cannot be combined with `--lineage`. It waits for the attempt to end before
emitting trajectory lines. Followed reads observe the end before polling once more for all
earlier output. They write the `awere.cli.ended` line last in JSONL and exit 0 when they
reach it. See [S8 8.3.3–4](S8-observation.md#833-follow) for sampling, ordering and end
conditions, and 11.5 item 9 for target refusals.

### 11.3.3 Experiment setup and exchange

| Operation | Invocation effects |
|---|---|
| `awere init` | Default to the current directory. The destination may contain user files. Set descriptor text from `--name` and `--description` and protection from `--protect-data`. Publish a new store without replacement. Return `repaired` when initialization repairs a store under [S7 7.4.1](S7-persistence.md#741-working-store). |
| `init --from` | Load into a new or real empty directory with a writable parent on the same filesystem, following [S7 7.4.9](S7-persistence.md#749-experiment-export). Keep the exported name and description. A protected export enables project protection. |
| `awere import` | Copy a run export or checkpoint file into sources without adding its schemas to the pool. A directory gives `source_not_importable` with the fix to install it. See [S7 7.4.2](S7-persistence.md#742-immutability-and-loading). |
| `export run` | Select a local run in `runs/`. An imported target gives `run_imported`. |
| `export checkpoint` | Select a local run or imported run export. Use `--source-key` to open a sealed source. |
| `export experiment` | Apply the [inventory, attachment, data and protection rules of S7A 7A.4](S7A-export-formats.md#7a4-experiment-export-awereexperiment-export). Include each named document's authored references and pointers in the report. A reference is portable when its bytes are carried. `--complete` requests data and checks the full inventory. `--source-key` defaults to `--key`. |

For `import` and `init --from`, `--expect-root` pins the content root
(`export_root_mismatch`). For both and for package installation, `--max-size` sets the
decoded-byte allowance of [S7A 7A.4](S7A-export-formats.md#7a4-experiment-export-awereexperiment-export).
`--trusted` requires `init --from` and omits the imported marker. By default the load
writes `.awere/imported` outside tracking and exports. Starts and plans apply the
[imported-setup consent rules of S9 9.4.9](S9-containment.md#949-component-environments-at-l2).
Without `--allow-no-sandbox` for an imported setup requiring it, `sandbox_required`
warns that the code can read or change the user's files and access the network.

An invalid experiment container gives `experiment_export_unreadable` (validity).
Unsupported versions use the shared version refusal. Loading with a missing usable
key gives `export_key_missing`. Exceeding the byte allowance gives `export_too_large` or
`package_too_large` for the applicable limit (engineering), naming the limit and override.
Reading or verifying needs usable keys for the sealed members being checked.
Rerun requires the locked packages, schemas and data by digest, applicable credentials
and live routes or recordings, and a compatible platform. Restore and derive also need
a usable checkpoint. L2 needs a backend and the images by digest. Debug needs explicit
environment mismatch acceptance for image-declaring components. Network packages need
L2. Starting from a saved spec requires resolving its references and meeting the fresh
start requirements.

An existing export destination gives `output_exists`. Invalid experiment attachments
give `attachment_invalid`. With protection, plaintext packages, saved specs and
changes, attachments and plaintext sources require `--accept-carriers`. Otherwise
`export_carriers_unreviewed` lists the carriers by kind, count and size. If run exports
also require protection, report `protection_required` in the same response, with a
shared fix. The acceptance never permits protected tree bytes. `--complete` refuses
with `export_incomplete` and lists missing packages and schemas, non-carried trees,
external path sources, images without a pull reference, and unreadable evidence.
Registry access and named document portability are separate checks.

A plain `export run` of a derived run emits
`lineage_source_needed` with the source run as subject. With `--with-source`, export the
local ancestors beside the primary output, each as `<name>.awere-run` (full id when unnamed),
with the same key, protection and `--views`. Refuse existing files or collisions between
planned output paths with `output_exists` before writing. Emit `source_not_exported` with
each skipped ancestor outside `runs/` as subject, and list written ancestors in `sources`.
This mode emits no `lineage_source_needed`. See [S7A 7A.2](S7A-export-formats.md#7a2-run-export-awererun-export-1)
and [S8 8.4](S8-observation.md#84-exports).

Under protection, including plaintext package files, named specs, named changes,
attachments or plaintext sources without explicit carrier acceptance gives
`export_carriers_unreviewed`. Acceptance never authorizes tree bytes. When
run members also require protection, report `protection_required` as well.
A complete export request refuses with `export_incomplete`
and the full list of missing packages or schemas, non-carried trees, external
path sources, images without a pull reference, and unreadable evidence.
Completeness checks the inventory; registry access and named document portability
are separate.

| Recipient operation | Requirements |
|---|---|
| Read and verify | The container and usable keys for any sealed members being checked. |
| Rerun a lock | Its packages, schemas and data trees by digest, credentials, live routes or recordings, and a compatible platform. |
| Restore or derive | Rerun requirements plus a usable checkpoint. |
| Continue at L2 | Continuation requirements plus a backend and the images installed by digest. |
| Continue at debug | Explicit acceptance of an environment mismatch for an image-declaring component. Network packages require L2. |
| Start from a named spec | Resolve the references in the portability report and meet the requirements of a fresh run. |

`export directory` selects the latest recorded capture of the declared instance output
directory. Use the [output directory tar rules of S7A](S7A-export-formats.md#output-directory-tar).
Report omitted links, FIFOs and sockets by path and kind. In machine output,
use `\xHH` for invalid UTF-8 bytes in paths and the
[canonical tree byte escape](S7-persistence.md#7111-composition) in link targets.
The report includes the tree digest as `content_root`, the tar digest and counts.
An unknown instance or directory gives `output_directory_unknown`, a refused capture
`output_directory_refused`. Captured outputs also appear in `read summary` by attempt.

The standalone verifier selects the export kind from FILE. Its report and verdict rules
are in [S7A](S7A-export-formats.md#independent-verification-and-report).
See its [invocation and exit statuses](https://awere.dev/latest/reference/cli/awere-verify/#input-and-exit-status).

### 11.3.4 Named inputs, pools and removal

`add spec` and `add change` validate and save original bytes
([S7 7.4.1](S7-persistence.md#741-working-store)). A path reference gives
`spec_path_reference`, an invalid or reserved name `spec_name_invalid`, and an
inaccessible named document directory `spec_unavailable`. A replacement emits
`spec_replaced` with the old and new digests. `show spec` and `show change` return
the original text. With `--from-run`, use the first attempt for `add spec` and the latest
for `add change`, unless `add change --attempt` selects a specific attempt. A stored
input of the wrong kind gives `input_kind_mismatch`.
`read spec` uses the first attempt with a stored input by default. For either reader of
stored inputs, an unknown explicit attempt gives `attempt_unknown` and a missing input
gives `spec_not_recorded`. `read spec` refuses invalid stored bytes or a digest mismatch
with `input_invalid`. See [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document).

`list runs` reports local runs, sources, checkpoints, origins and renamed directories.
`list schemas` and `show schema` read the installed pool under a shared hold, including
in protected experiments. `show schema` uses an id and version or an id with exactly one
installed version (`schema_unknown` or `schema_ambiguous`).
`list components` and `list data` use the same held index and pool view as planning.
Data names are sorted. Component rows are ordered by name then SemVer precedence,
with unnamed packages last. Unnamed packages omit the name and version.

`install` accepts a packed release or component package. On the package path, refuse
a non-directory, a development directory or a directory with neither manifest nor
release marker with `package_not_installable`. An existing path takes precedence
over a link. Refuse a link with the same code, showing it as supplied without
fetching it. Ask the reader to download and unpack the release, compare its
digest with `awere release check DIR`, and install the directory. Use the same
code for a tar file with a release marker or component manifest at the
root or one directory below it. Read within the limits for image files, without
extracting members, and ask the reader to unpack the file before installing.
For a release, include the digest check. Recognized image layouts and
`docker save` files follow the image install rules below. Use the checks in
[S2 2.3](S2-component-model.md#23-declarations) and [S6 6.2](S6-declarations-and-locks.md#62-resolution).
Identical installations return `added: false`. A release reports `unchanged` if
neither the pool nor index needs updating, `completed` if an update is needed and a
selected component row already exists, or `installed` for any other update.

`install --data` copies a directory into the experiment data pool
for use by digest in `data_bindings`. See [S7 7.4.1](S7-persistence.md#741-working-store)
for tree identity and installation. An optional name selects the tree by digest and cannot be
assigned to a different digest (`data_name_conflict`). For `data_source_overlap`, select
a source directory that does not contain the staging directory. See the removal table
for installed trees.

Check every requested selection and dependency before removing anything. Experiment
removals hold the exclusive experiment lock, with a shared hold for run and source
previews. `--key` opens sealed sources for dependency checks. A dependency refusal
(`remove_in_use`) lists full dependants in JSON. Removing a local run removes all its
attempts. A live attempt gives `attempt_running`.
See [S7 7.4.8](S7-persistence.md#748-retention) for reachability.

| Removal | Selector and effect |
|---|---|
| `remove run`, `remove source` | Resolve within the pool of 11.2 item 2. Preview selected entries and sizes until `--confirm`. |
| `remove views` | Resolve local runs and delete view files only. Report file and byte counts per run in `awere.cli.remove` with kind `views`. |
| `remove spec`, `remove change` | Select saved names. Attempts retain their own inputs. |
| `remove component` | Use `NAME@VERSION`, an unambiguous name, or a unique digest prefix for an unnamed package. Remove pool bytes when removing the last name, subject to reachability. |
| `remove schema` | Use `ID@VERSION` or an id with a single installed version. |
| `remove data` | Use a name or a unique digest prefix. Removing the last name includes its pool bytes, subject to reachability. |
| `remove image` | Check the requested digests in the shared store under [S9 9.4.9](S9-containment.md#949-component-environments-at-l2). Use the selected or discovered experiment when available to report referencing full run ids in `used_by` and in text. Emit `image_use_unavailable` if usage inspection fails. |

`gc --confirm` can remove an unreferenced data tree. Preview without confirmation.
Sweep by the rules of [S7 7.4.8](S7-persistence.md#748-retention).
`gc --reconcile-journal` is a separate mode, under the exclusive lock, and reports journal,
prepared entries, pending index and abandoned staging actions in `recovery`. It can clean
abandoned staging even without a journal ([S7 7.4.1](S7-persistence.md#741-working-store)).

### 11.3.5 Images

Image commands use the shared store and need no experiment. Giving `-e`, `--component`
or `--name` to an image install, or `-e` to `list images`, is a usage error. An
existing path takes precedence over a registry reference. Use the image source
rules in [S9 §9.4.9](S9-containment.md#949-component-environments-at-l2).
Conflicting markers give a usage error. Use `--digest` to select
one local manifest when the source holds several (`image_index_digest` otherwise).
Registry references require a digest (`image_digest_invalid`) of one platform manifest
(`image_index_digest` for a registry index, with available platforms in the fix).
See [S9 9.4.9](S9-containment.md#949-component-environments-at-l2) for registry rules and
layer checks. The decompressed limit defaults to 8 GiB. Refuse unsafe, malformed and
oversized layers with `image_layer_unsafe`, `image_layer_malformed` and
`image_too_large`, respectively. Already installed images return `added: false`
without fetching or unpacking again.

For SIF conversion and environment processing, see
[S9 9.4.9](S9-containment.md#949-component-environments-at-l2). `--digest` with SIF, environment flags on other sources
and malformed environment assignments are usage errors.

### 11.3.6 Authoring and checks

| Check | Target and invocation rule |
|---|---|
| `component check` | Check a package, development directory or scenario, or list checks without a target. Run each subject's declared host. A development directory is checked as its packed form. See [S2 2.13](S2-component-model.md#213-sdks-and-conformance). |
| `protocol check` | Require an explicit host command and probe bundle except when listing cases. Resolve a relative command containing `/` from the invocation directory and refuse a missing file as a usage error. A bare name uses PATH. An unusable vector directory is a usage error. See [S5 5.16](S5-host-protocol.md#516-conformance-and-vectors). |
| `containment check` | Run general L2 probes or select the network package check. No experiment state is needed, even with `-e`. `debug` is a usage error. An unsupported level or backend gives `isolation_unavailable`. The reference profile requests no device by default. Repeat `--resource NAME=VALUE` once per requested resource. Apply the names, integer bounds and defaults of `launch.resources` (S6A). Require `cpu` and `memory_mib` of at least 1 and `gpu` of at least 0. Unknown or repeated names, invalid values and use with `--network-package` are usage errors. An unavailable grant gives `isolation_unavailable` with the backend reason. The report lists the mount paths added by `--nv` in `gpu_mounts`. The network package report includes readiness and package probes, without a profile or image. See [S9 9.6.9](S9-containment.md#969-network-packages) and [S9 9.16.1](S9-containment.md#9161-probes). |
| `release check` | Verify a packed release and its indexes without running components. Refuse a source with `release_not_packed`. See [S6 6.2](S6-declarations-and-locks.md#62-resolution) for verification. |
| `schema check` | Check documents or releases, including schema evolution and vectors. Further release problems go in `problems`. See 11.5 item 6 for outcomes. |
| `schema validate` | Validate in operand order against the selected type or root, applying defaults. Stop at the first schema-invalid value and name its file. See 11.5 item 6 for outcomes. |

`component init` creates a development directory with a working template and a scenario.
It creates a sibling schema release source or adds the template schemas to the source named
by `--schemas`. An occupied schema path or a packed release is refused.
`component pack` preserves manifest bytes and package digest, ignores dot entries and
writes bundle and data tars (gzip when requested) and the packed scenario. Refuse a
linked, non-directory or nonempty destination with `destination_not_empty`. Clean up
any staged output on refusal. `release pack` verifies and packs components and schemas
and stages both indexes before publication. See [S2 2.3](S2-component-model.md#23-declarations)
and [S6 6.2](S6-declarations-and-locks.md#62-resolution).

For `component check`, use built-ins and the schema pool formed from specified releases
and the selected or discovered experiment. Conflicting documents give `schema_conflict`.
Name the sources used besides built-ins. See [S2 2.13](S2-component-model.md#213-sdks-and-conformance)
for the work directory, execution defaults and sampling.

`--pin` and `--test-ca` on `component check` follow
[S9 9.16.2](S9-containment.md#9162-effective-containment-record).
Malformed pins and duplicate overrides are usage errors.

For scenario refusals, see [S2 §2.13](S2-component-model.md#213-sdks-and-conformance).
Schema sources can add `component_schema_present`,
`schema_conflict`, `release_invalid`, `release_name_reserved`, `release_version_invalid`,
`release_entry_unknown`, `release_index_mismatch`, `manifest_invalid`, `schema_invalid`,
`schema_file_name_invalid`, `schema_id_outside_release`, `schema_duplicate`,
`schema_minor_invalid`, `schema_vector_failed` and `schema_id_builtin`. See the
[conformance diagnostics](https://awere.dev/latest/reference/conformance/#when-the-scenario-is-refused).

**Completion.** A completion script uses the `awere` on PATH. It offers nothing when
the command is absent and suppresses query diagnostics. Completion is read-only,
starts no component, takes no experiment lock and does not wait for a live run. Omit
candidates that cannot be read or contain control characters. Pass names to the shell
as data. Candidates from an experiment use normal discovery or the explicit experiment
on the command line. The script's query interface is private.

## 11.4 Documents

1. An `awere.cli.*` document is a JSON object with `format` and an integer `version`.
   A reader MUST refuse unknown versions and validate against the type of the stated
   version. Unknown members and event kinds are invalid. Each document's version
   changes when members are added, removed or change meaning, or event kinds change.
   These versions are independent. Changing an existing member's type also requires a
   new major version of `awere.cli` ([S3 3.5](S3-ports-and-compatibility.md#35-compatibility)).
   Publish only the current CLI schema. `containment check --json` writes
   `awere.containment-report` under its own schema.
2. Omit members with no value. Preserve embedded records and stored documents as written,
   including nulls. Also preserve embedded report values verbatim, including export
   completeness, counts, warnings and conformance reports. `awere.cli.views.data` is
   always present and may be null. The failures
   keyed by instance in a run result or `ended` event use the fields of
   [S5 5.12](S5-host-protocol.md#512-failures), omitting absent values and preserving the
   portable `component_diagnosis`. Derive failure `conditions` from the execution's network
   settlements ([S9 9.10.6](S9-containment.md#9106-failures-at-the-network-boundary)).
3. The documents and the commands that write them.

| `format` | Version | Written by | Type in `awere.cli` 1.0 |
|---|---|---|---|
| `awere.cli.init` | 1 | `init` | `Initialized` |
| `awere.cli.list` | 1 | `list`, `list runs` | `Listing` |
| `awere.cli.schemas` | 1 | `list schemas` | `Schemas` |
| `awere.cli.schema-document` | 1 | `show schema` | `SchemaDocument` |
| `awere.cli.plan` | 1 | `run`, `derive`, `restore`, `rerun` with `--plan --json` | `Plan` |
| `awere.cli.specs` | 1 | `add spec`, `add change`, `show spec`, `show change`, `list specs`, `list changes` | `Specs` |
| `awere.cli.input` | 1 | `read spec` | `Input` |
| `awere.cli.run` | 1 | `run`, `rerun`, `restore`, `derive` with `--json` | `RunResult` |
| `awere.cli.event` | 1 | `run`, `rerun`, `restore`, `derive` with `--jsonl`, one per line | `Event` |
| `awere.cli.components` | 1 | `list components` | `ComponentListing` |
| `awere.cli.data` | 1 | `list data` | `PoolListing` |
| `awere.cli.install` | 1 | `install` for packages, releases and data | `Installed` |
| `awere.cli.remove` | 1 | `remove` | `Removed` |
| `awere.cli.import` | 1 | `import` | `Imported` |
| `awere.cli.export` | 1 | `export run`, `export checkpoint`, `export directory`, `export experiment` | `Exported` |
| `awere.cli.gc` | 1 | `gc` | `Garbage` |
| `awere.cli.summary` | 1 | `read summary` | `Summary` |
| `awere.cli.checkpoints` | 1 | `read checkpoints` without CKPT | `Checkpoints` |
| `awere.cli.checkpoint` | 1 | `read checkpoints` with CKPT | `CheckpointView` |
| `awere.cli.trajectory` | 1 | `read trajectory` (including `--lineage`), one per line | `TrajectoryLine` |
| `awere.cli.trajectory-digest` | 1 | `read trajectory --digest` (including `--lineage`), one document | `TrajectoryDigest` |
| `awere.cli.record` | 1 | `read records`, one per line | `RecordLine` |
| `awere.cli.evidence` | 1 | `read evidence`, one per line | `EvidenceLine` |
| `awere.cli.views` | 1 | `read views`, one per view | `ViewLine` |
| `awere.cli.network` | 1 | `read network`, one per line | `NetworkLine` |
| `awere.cli.progress` | 1 | `read progress` | `ProgressLine` |
| `awere.cli.ended` | 1 | the last line of a `--follow` read | `EndedLine` |
| `awere.cli.object` | 1 | `read object` | `ObjectWritten` |
| `awere.cli.lineage` | 1 | `read lineage` | `Lineage` |
| `awere.cli.schema-check` | 1 | `schema check` | `SchemaCheck` |
| `awere.cli.schema-validate` | 1 | `schema validate` | `SchemaValidate` |
| `awere.cli.release-check` | 1 | `release check` | `ReleaseCheck` |
| `awere.cli.release-pack` | 1 | `release pack` | `ReleasePack` |
| `awere.cli.component-init` | 1 | `component init` | `ComponentInit` |
| `awere.cli.component-pack` | 1 | `component pack` | `ComponentPack` |
| `awere.cli.conformance` | 1 | `protocol check`, `component check` | `Conformance` |
| `awere.cli.component-checks` | 1 | `component check --list` | `ComponentChecks` |
| `awere.cli.protocol-cases` | 1 | `protocol check --list` | `ProtocolCases` |
| `awere.cli.image` | 1 | `install IMAGE`, `list images` | `Images` |
| `awere.cli.refusal` | 1 | every command that refuses | `Refusal` |
| `awere.cli.notice` | 1 | a notice about the invocation, on standard error with `--json` or `--jsonl`; also `bundle_modified` when an attempt ends with changed code | `Notices` |
| `awere.containment-report` | 1 | `containment check --json`, with or without a network package | [Own schema](schema/awere/schemas/containment-report-1.0.json) |

4. **The types.** For the CLI envelope, validate the table's type against
   [`schema/awere/schemas/cli-1.0.json`](schema/awere/schemas/cli-1.0.json).
   The schema root is unconstrained. A conformance report
   also validates its embedded report against `ComponentReport` or `ProtocolReport`,
   as selected by `suite`.

## 11.5 Refusals of the experiment layer

1. For descriptor and discovery refusals, see 11.2 item 1.
2. For selector misses and imported sources, see 11.2 item 2 and 11.3.
3. **Renamed entries.** A run directory's name is its recorded run id. If they differ,
   refuse use with `run_renamed` and the fix to rename it back to the id. List the directory
   in `list runs`. A filename in sources that disagrees with its recorded id gives
   `source_renamed`. `init --from` refuses an experiment export containing such an entry.
4. Refuse an invalid run name before anything is created (`run_name_invalid`, validity).
   A refused start leaves no run directory behind.
5. For imports, see [S7 7.4.2](S7-persistence.md#742-immutability-and-loading). For package
   structure and installation, see [S2 2.3](S2-component-model.md#23-declarations) and
   [S6 6.2](S6-declarations-and-locks.md#62-resolution). An invalid data name gives
   `data_name_invalid`, an ambiguous component version gives `component_version_ambiguous`,
   and a malformed component selector gives `component_reference_invalid`.
   See 11.3.4 for removal refusals.
6. Completed schema checks and validations with an invalid result exit 1. In a completed
   `schema check --json`, report an unsupported document version as an item with
   `version_unsupported` and the diagnostic of [S0 0.4](S0-versioning.md#04-reader-policy).
   Unreadable or malformed value files, unavailable schemas and unknown types are
   refusals (exit 2).
7. An undeclared or missing data binding gives `data_binding_undeclared` or
   `data_binding_missing`. Debug verifies stated source digests. L2 applies the full
   source walk. A mount blocked by an image's links or files or by touching mounts gives
   `data_mount_unsupported`. Failure to mount at launch gives `data_unavailable`. See
   [S9 9.4.9](S9-containment.md#949-component-environments-at-l2).
8. The start checks machine-dependent containment before creating an attempt. The lock
   fixes the requested level. An L2 instance or group whose component has no image is
   refused even in the `--plan` form (`image_unavailable`).
9. An invalid view setting gives `views_invalid`. A malformed view line gives
   `views_unreadable` with the fix to remove the view files or export again. Damaged
   export view inventories give `run_export_unreadable`. Using `--confirm` with
   `remove views` is a usage error. `--follow` refuses an export or a checkpoint file
   with `follow_unavailable`, with the fix to read it without `--follow`.
10. A TLS-terminated route with no resolvable upstream trust root gives
    `network_trust_empty` before hosts start. See [S9 9.7.6](S9-containment.md#976-tls)
    for trust roots.

## 11.6 Exit status

Exit 0 for success, 1 for a failed check or attempt, 2 for a refusal, 64 for a usage error,
70 for an internal error and 130 for interruption. An attempt that ends `succeeded` exits 0.
A `failed` or `stopped` attempt, including an abandoned hold, exits 1. See 11.5 item 6
for schema checks.

## 11.7 Stability

The command-line interface has major version 1. Removing a command, argument or
document member, or changing its meaning, requires a new major version. Commands and
optional arguments may be added in any release. See 11.4 for document versions.
Text output is for people and can change. Machine output keeps complete identifiers,
digests and times.
