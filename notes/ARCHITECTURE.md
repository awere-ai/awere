# AWERE Architecture

## Status

This document describes how the reference implementation, the Python package `awere` in
this repository, is built for the 0.9 release.
The [specification](../spec/README.md) governs contracts. Where this document and a
chapter disagree the chapter wins and the difference is a defect. Format identifiers and
versions are listed only in the generated [format table](../spec/formats.md). The module
layering described here is enforced by `tests/unit/test_import_architecture.py`; when the two
differ, the test is right and this document is the defect.

## 1. What AWERE is

AWERE runs experiments built from independently written components, typically a World and
one or more Agents. The framework owns the clock and the order of messages, process
isolation, checkpoints, restore and derive, evidence, and the record of what ran. It
prescribes no World model, Agent architecture, action vocabulary or reward. The framework's one
dependency is `cryptography` (network probes, TLS and export encryption); it does not depend on
the SDK, and there is no registry, no network service and no model API.

An experiment is:

- **components**: packages with a JSON manifest and a bundle of code; in Python, classes of an
  SDK project written against `awere_sdk` and packed by `awere-sdk pack` (or any program that
  speaks host protocol 1.0);
- **a run spec** (`awere.run-spec`, JSON): which instances of which components, how their
  ports are wired, and every setting of the run;
- **a lock** (`awere.lock`): the run spec resolved by planning, with every default explicit
  and every component, schema and setting bound by digest.

Replay reconstructs the recorded scheduling trajectory from its causal records and cuts.
Re-execution depends on the [reproducibility hypotheses](../docs/reference/guarantees-and-status.md#reproducibility-hypotheses),
including declared timing and recorded external inputs.

## 2. Data flow

```text
run spec and component pool                --> run     ---+
working run, run export or checkpoint file --> rerun   ---+
checkpoint in a working run                --> restore ---+
checkpoint in any of the three sources     --> derive  ---+
                                                          |
                       experiment -> runs -> localrun -> attempt.preparation
                                                 |
                                                 v
attempt.controller.RunController <--> host protocol 1.0 <--> hosts (awere_sdk)
drives awere.schedule through Fold and journals operations
                                                 |
                                                 v
working store: <run directory>/store (awere.storage)
SQLite metadata and journals, content-addressed objects
       |
       +--> runs.exporting.export -> run export or checkpoint file
       +--> runs.history.open_run <- run export or checkpoint file
```

**Plan.** `lock.planning` uses the run spec and supplied resolvers for components
and schemas. It can draw a seed and check TLS library availability. It defaults
to an empty known-bad provider. A plan holds the lock and any notices.

**Installed data.** Planning checks pool presence. At attempt start,
`sandbox.planning.begin_containment` checks each distinct installed path and
digest that debug or L2 can mount, including data for dynamic groups.
`directories.verification` verifies the tree and a digest mismatch gives
`data_modified`. See the [rules for reusing a full check](../docs/reference/cli/awere.md#installed-data-verification).

**Recording sources.** `experiment.operations` opens the named source run and
`runs.history` reads committed exchanges for its route. `attempt.recordings`
resolves the selector to a run ID, source route and digest-bound reply list.
The attempt owns the list and required bodies. `localrun.network` supplies the
resolved entries to the mediator. Real routes default to live for rerun and
derive. Restore defaults to the checkpoint's bindings. `--source` selects the
mode for eligible real routes.

**Run.** `experiment.operations.start` prepares the run with `runs.running.prepare_run`,
then creates the run directory and calls `localrun.run.begin_start` to create the working
store and start the first attempt with one host process per instance. The launcher (`launch.local`) writes a
bootstrap file and starts the host with a scrubbed environment. A Python component's bundle has an
`awere-host` launcher, which uses the `python3` on `PATH` to run the bundle's copy of the SDK
(`python3 -B -S <bundle>/awere_sdk/host.py`); it loads the class, restates its declarations in `hello` and
connects to the framework end (`protocol.framework`). `RunController` (`attempt.controller`)
drives the scheduling engine (`schedule.engine`): it asks for the next call, sends it to a
host, checks the answer against the rules of S4, and folds the result into the framework
state. The controller reaches hosts through the `Hosts` interface (`attempt.hosts`); only
`localrun` implements it with processes, so the controller is also tested with
in-process fakes. The attempt's network packages, when the lock selects some, are the pool's
`packages`, typed by `attempt.hosts.NetworkPackages` (`start`, `cut`, `shutdown`). A pool whose
hosts emit views says so (`emits_views`), and the controller then attaches the attempt's view
store (`attach_views`); a pool of in-process components has none. The controller keeps the dispatch
loop, launches, failures, retries, holds, commands, checkpoint publication and the end.
`attempt.catchup_run` (`CatchUpRunner`) runs a catch-up script from
`attempt.catchup` on a fresh host and journals its phases as `run.caught_up`.
`attempt.captures` (`Captures`) keeps each instance's last capture, captures and restores a
host it is given with the open tasks' replay and restore lists, and assembles the exchanges a
catch-up or a retry serves again. `attempt.bodies`
(`NetworkBodies`) stores the bodies of network records or, under digest recording, retains
them by owner (the record being journaled, the execution until its outcome, the instance's
one-task executions until its next capture).

**Journal.** Every scheduler operation is appended to the attempt's journal stream as one
`run.*` record (`attempt.records`) together with its consequences, in one transaction, before
its outputs reach a host. The lock's durability mode (S7 7.7) decides when the records are
flushed; failures, holds, checkpoint publication and attempt end are flushed at once.
Live commands use the fold's operation methods. Replay uses `Fold.apply` to
check recorded consequences and checkpoint state digests. `attempt.history`
folds each attempt and joins them into the run's trajectory.

**Fold and scheduler.** The fold reaches the scheduler only through its public methods. It
creates a scheduler for the journal fold (`Scheduler(..., journal_fold=True)` or
`Scheduler.from_state`), advances recording cursors on selection records
(S7B 7B.5), and settles dynamic removals and
parked releases at explicit events, choosing them live (`decide_settle`) and applying the
recorded lists on replay (`apply_settle`). Replay checks read the inputs a removal drops
(`queued_inputs`). Standalone scheduling settles implicitly inside
each operation (`records_settles` is false). The state document is encoded and decoded in
`schedule.state` (`encode_state`, `decode_state`), beside the component records.

**Store.** A working store holds exactly one run: a run record, one attempt record per
attempt, one journal stream per attempt, and the objects (locks, checkpoint documents,
framework states, component snapshots, message and evidence values). It is a directory
with a SQLite database (`metadata.sqlite`: `metadata_records`, `journal_records`,
`journal_integrity` and `objects`, store layout 1) and a content-addressed object store:
objects of at most 1 MiB are rows of `objects`, written in the store's next commit,
larger ones fsynced page files (`objects/sha256-<hex>`).
Journals are append-only (triggers refuse update and delete) and chained, each record's
chain digest covering its predecessor. An attempt holds an exclusive claim
(`attempt.claim`) while it runs. A store with an unsupported layout is refused
before any write.

**Checkpoints, restore, derive.** A checkpoint is a `run.checkpoint_published`
record plus a checkpoint document, framework state and component snapshots.
Restore starts another attempt from a checkpoint in the same working run and
permits strict rebinds and supported settings. Derive starts a new run from a
checkpoint in a working run, run export or checkpoint file. It also permits
`set_config`, `inject` and `replace_pending`. Its origin record names the source.

**Export.** `awere.runs.export` writes a run export or checkpoint file.
Experiment exports carry the available component and schema pools, saved run
specs and change sets, source copies and requested attachments. Eligible data
can be included with `--data` or `--complete`. These ZIP archives carry content
roots. A run export requires sealing or `--allow-unencrypted` when the run or
project is protected or the export carries a host diagnostic log. Export keys
come from a named environment variable. Run exports contain no component code.

**Read.** `awere.runs.open_run` opens a working run, run export or checkpoint
file. A checkpoint file exposes its single checkpoint and saved state.
Trajectory and journal history use a working run or run export.
`awere.evidence.open_evidence` verifies a run export and gives bounded access to
its records and objects. `attempt.payloads` checks normative journal payloads
against the built-in schema at the recorded version. Replay recomputes the
scheduling spec from the lock (`attempt.lockspec`) and checks the recorded spec.

**Trajectory.** The trajectory (S4 4.19) is a document built from the replayed history
(`schedule.records`, sorted in bounded memory by `attempt.trajectory_stream`); `read trajectory
--digest` prints its digest (`runs.history`, `RunHistory.trajectory_digest_and_end`), which is
computed and never recorded. `awere read trajectory` streams every part and the end from one fold
(`RunHistory.iter_trajectory_parts`).

**Independent verifier.** `packages/awere-verify` checks run and experiment
exports. Run checks cover the container, chain, records, fold, causality,
derived numbers, lineage and reproducibility hypotheses. The verifier uses the
standard library and `cryptography` for sealed exports. Export verification is
independent of the framework, SDK and spec files. Vector mode reads
`spec/vectors`. `tests/integration/test_independent_verifier.py` compares its
verdicts, trajectory digests and checkpoint states with the framework's.

**Observation (S8).** A component's `view` messages reach `attempt.views.Views` through the
host pool (`localrun.hosts`), which reads every one in every setting. The store keeps them in memory
until the execution's outcome, queues them at the commit for one writer thread and appends them to
`views/<attempt>/<instance>.jsonl` beside the working store, under one byte budget; the controller
closes it before it journals `run.attempt_ended`. Working-store views are outside
the journal and trajectory digest. After a write or flush fails, the writer discards the handle and
truncates to the last flushed whole line before opening the file again. If the
final flush or close fails, it reopens the file to append the affected streams'
closing gap lines. `awere read views` and `read progress` fold the journal and the files in
`runs.observe`, which reads them through `RunHistory.observed` (the protocol `runs.sources.Observed`) (the history chain and its line reader are `attempt.viewreader`; the file names and
the line check, which the run export also uses, are `base.viewfiles`). `cli.follow`
uses the read-only store wakeups described in §8. A reader can delay a SQLite
write-ahead-log checkpoint slightly. `export.views` writes and checks the
digest, size and line count of each file in the export view inventory. The user-run example in
`examples/viewer/__main__.py` keeps display state by stream and uses
`python -m examples.viewer` as its entry point.

**Scheduler timing (S4).** The attempt fences each call with routes, then uses
`schedule.network` to compute the charge from settled exchanges. For measured
calls the host connection times the write and receive endpoints and tracks the
estimate defined by `run.committed.round_trip` in S7B 7B.3.
The fold uses the measured duration and recorded charge. The live fold parks
routed outputs from busy dynamic calls and records the release decisions in
`settle` events. Upstream connections are pooled by the parsing and credential
processes, which originate TLS. The broker hands off the upstream socket
without keeping it, and manages its network-package pools separately. The
latency model example is in `examples/network/latency-tokens`.

**The verbs across the layers.** `cli` turns options into calls and results
into documents. The experiment layer resolves selectors and checks the pool.
`runs` works on individual runs. The local runner joins planning, hosts and
run control. `run --plan` takes the normal preparation path with
`plan_only=True` and prints the plan before any attempt begins.
`rerun --plan`, `restore --plan` and `derive --plan` use the corresponding
preparation paths.

| Verb | `cli` | `experiment.operations` | `runs` | `localrun.run` | `attempt.preparation` |
| --- | --- | --- | --- | --- | --- |
| run --plan | `run_commands._run` | `plan_run` | `running.prepare_run` | `prepare_start` | `prepare_fresh` |
| run | `run_commands._run` | `start` | `running.prepare_run` | `begin_start` | `start_run` |
| rerun | `run_commands._rerun` | `again` | `running.prepare_rerun` | `begin_start` | `start_run` |
| restore | `run_commands._restore` | `restore` | `running.prepare_restoration` | `prepare_local_restore`, `begin_local_restore` | `claim_restore`, `prepare_restore`, `begin_restore` |
| derive | `run_commands._derive` | `derive` | `running.preparing_derive` | `prepare_local_derive`, `begin_local_derive` | `prepare_derive`, `begin_derive` |
| read | `read._summary` and the other read handlers | `experiment.history.open_run` for a run ID | `history.open_run` for `--path` | none | none |
| export | `exchange_commands._export_run`, `exchange_commands._export_checkpoint` (and `exchange_commands._export_experiment`, which calls `experiment.exchange.export_experiment`) | `export_run`, `export_checkpoint` | `exporting.export` | none | none (`export.construction.create_run_export` writes the file) |
| gc | `exchange_commands._gc` | `gc` | `exporting.gc` | none | none (`storage.retention.collect_garbage`) |
| install, import | `install_commands._install`, `exchange_commands._import` | `experiment.directory.Experiment.install_path`, `experiment.directory.Experiment.import_path` | none | none | none |
| init --from | `experiment_commands._create` via `exchange_commands.load_experiment_export` | `experiment.exchange.load_experiment` | none | none | none |
| remove | `remove_commands._remove` | `experiment.removal.remove` or `image.store.Store.remove_many` | none | none | none |

`import` takes a run export or checkpoint file. `init --from` loads an
experiment export. `remove` handles runs, imported sources, views, saved run
specs and change sets, component and data entries, schemas and shared images.
Run and source removal previews by default and applies with `--confirm`.
Experiment removal checks applicable lineage, claims and dependencies under a
directory hold and uses `experiment.transaction` for publication and cleanup.
Data removal also drops the verification record. Image removal reports users
it can find.

The options that one invocation sets for the attempt it starts (credential values, sandbox
request, views setting, network choice, and for the tests the launcher and test addresses)
travel as one frozen value, `localrun.options.AttemptOptions` (exported as
`runs.AttemptOptions`): the command line makes it, and `experiment.operations`, `runs` and
`localrun.run` hand it down under the one name `options`. The local runner splits it: the
credentials, the sandbox and the launcher go to the host pool (`_pool`), the test addresses
to the mediator, the views setting into the attempt's `AttemptEngineering`, and the network
choice, which keeps the name `network_choice`, to `attempt.preparation`. In `attempt`,
`network` is only ever the attempt's mediator (`NetworkAttempt`). The engineering settings are
no option: each verb takes them from its own source (the run spec, the latest attempt, the
checkpoint's attempt).

Below `attempt.preparation` every verb that starts or continues an attempt reaches `RunController`
(`attempt.controller`), which journals through `attempt.store` and `storage`, and reaches hosts
through `attempt.hosts`, implemented by `localrun.hosts`. The experiment layer's `again` is the
`rerun` of the vocabulary.

## 3. Packages and layering

The runtime and the Python SDK are separate distributions. `awere-sdk` (`packages/awere-sdk`, import name `awere_sdk`) is
the Python SDK. Its runtime, which pack copies into every bundle, is the component API (schema
classes, typed declarations, `Component[Config, State]`; the public classes and protocols and
their descriptor bases are defined in `_component`, the module of origin that the API stability
test pins, which also runs the phases of a class's declaration at class creation; the checks
that need neither the declaration types nor `Component`, and `Declared`, what the manifest,
`hello`, the engine and the test driver read of a class, are in `_declarations` below it), the
SDK host and engine, host
protocol 1.0 (`_protocol`), the bootstrap reader (`_launch`), the state format
(`_state`, `_blobs`, `_capture`), canonical JSON, durations, the refusal types, its own implementation of
the schema language (`_lang`) and the generated protocol, dynamic-instance and probe modules
(`_wire`), the test driver (`testing`) and the probe (`probe`). Its authoring tools
(`_authoring`, the `awere-sdk` command) are not bundled: they stage development directories
and run the `awere` command, reading only its `--json` documents. It has no dependencies and
never imports `awere`; its own import test is
`packages/awere-sdk/tests/test_import_architecture.py`. `awere` (`src/awere`) is the
framework and the tooling. It depends on no SDK. What it
shares with the SDK (canonical JSON, refusals, versions, durations, the schema language and
the bindings runtime, manifest and lock reading, the protocol codec and both ends of a
connection, the bootstrap, schema packages, the tar and directory-tree primitives of the package format) is the framework's
own copy in `awere.base`, and its generated bindings (`awere.base.generated`) are written by
the development script `tests.support.bindings`. The SDK keeps its own copy of this shared code. `tests/unit/test_shared_copies.py` compares the
protocol, schema runtime, canonical JSON, versions, durations, refusals, bootstrap, and generated
bindings and their generators after normalising imports, docstrings and formatting. The same
test compares the CLI colour and completion modules byte for byte and records the reason for
each permitted difference. The framework's
tests use the SDK as a development dependency to build test components. The Python interface is
`awere_sdk` and its public submodules, listed in [API stability](../docs/reference/api-stability.md); `awere` exports
`__version__` only, and the command line is the framework's interface. Every other module is internal, whether or not it is importable.

The table lists the units of `src/awere` and their static import dependencies.
`base` imports no other unit.

| Unit | Role | May import |
|---|---|---|
| `base` | the shared formats: canonical JSON, the framework's digest and JSON pointer helpers (`digest`, `pointer`), refusals (the types in `refusal`, the constructors `engineering`, `validity`, `refused` and `refuse` in `refusing`), versions, durations, schema language and generated bindings, manifest and lock reading, protocol codec and both connection ends, bootstrap, schema packages, the tar and directory-tree primitives (`base.tar`) that the package format uses, and the names and line check of view files (`viewfiles`), which both the store and the export read. It also holds helpers and names shared across units, including the experiment and run layout | nothing |
| `package` | component packages in their two forms: the layout of both, the content and its package digest (`layout`, `content`), reading a package or a development directory (`inspection`), converting its scenario, `component pack`, the `component init` template | `base` |
| `logical_time` | positions (S4 4.1-4.2); durations and the timebase are `base.duration` | nothing |
| `values` | frozen values: identities, objects, credentials, recording policy, storage records and interfaces | `base` |
| `release` | release manifests, layout and digest verification, packing and offline conversion, and the release source of `component init` | `package`, `schemas`, `base` |
| `lock` | run spec, lock and planning (S6). `planning` runs `component_checks`, `network_checks` and `package_checks` on a shared `check_context.Context`. The manifest reader is `base.lock` | `base` |
| `schedule` | the scheduling engine, safe time and framework state (S4); no I/O | `logical_time`, `base` |
| `protocol` | the framework end of host protocol 1.0: evidence window, failure checks, the object-store backend. Framing, codec, handshake and the host end are `base.protocol` | `values`, `base` |
| `launch` | unpacking a component's code and data parts and watching the code for changes (`unpack`), launcher interface and the local-process launcher with the data mounts (S5 5.2), network packages in their sandboxes (`netpackage`), the sandbox process handling that both launch paths share (`process`: start with the first process held, group signals, discarding an attempt directory), and the network probes (`probes`, S9 9.16.1: the groups that need a mediator, run after the sandbox's, and the probes of one network package). The bootstrap file reader is `base.launch` | `directories`, `network`, `sandbox`, `package`, `values`, `base` |
| `workspace` | owned, reclaimable scratch directories, and the process-existence check | `base` |
| `export_key` | reads a run export key from a named slot of the environment | `values`, `base` |
| `framework_digest` | the digest of the `awere` package files, recorded beside the version (S7 7.3.2) | nothing |
| `version` | the package version | nothing |
| `image` | the image store ([S9 §9.4.9](../spec/S9-containment.md#949-component-environments-at-l2)): OCI manifests, the registry client, image files, and the hostile-input unpacking of layers into a root shared read-only; standard library only | `base` |
| `directories` | snapshot directory capture and restore ([S7 §7.11](../spec/S7-persistence.md)), bound data source walks, the data pool and installed-tree verification (`verification`) | `values`, `schemas`, `base` |
| `sandbox` | sandboxes ([S9 §9.4](../spec/S9-containment.md#94-isolation-levels-and-backends)): the profile and fixed layout, the backend interface, bubblewrap, Apptainer with its stage and frame, the seccomp filter, the probe suite (`probes` the probe driver, `probe_program` the program that runs inside, `proberoot` the root it runs on, `check` backend conformance), and containment planning at each attempt | `image`, `lock`, `schemas`, `directories`, `base` |
| `network` | the network (S9 9.6): the mediator's three processes (`parsing`, `credential`, `broker`) with what they share (`serve`, `channel`), their wire forms (`wire`), the route table (`table`), their filters and Landlock (`confine`), the framework's side (`mediator`: start, control, fence, loss) and the attempt's (`attempt`: listeners, begin and end, the charge) | `schedule`, `base` |
| `storage` | the working store: SQLite backend, journal and metadata repositories, object store, role registry, retention, inspection | `values`, `schemas`, `base` |
| `attempt` | run control and persistence: controller, fold, records, checkpoints, snapshots, catch-up (`catchup`, `catchup_run`), capture and restore lists (`captures`), recording sources (`recordings`), network bodies (`bodies`), recovery, change sets, history, the view store and reader (`views`, `viewreader`), and journal evidence (`evidence`) | `framework_digest`, `lock`, `network`, `schedule`, `logical_time`, `values`, `storage`, `schemas`, `version`, `base` |
| `schemas` | the schema layer: release schema checks, built-ins and the schema pool | `base` |
| `export` | run exports, checkpoint files and experiment exports: construction, verification, completeness, sealing, the container, the view inventory of a run export (`views`), the export error and report types; verifies derive's state change through `attempt.changes` | `attempt`, `lock`, `package`, `values`, `schemas`, `storage`, `version`, `workspace`, `base` |
| `evidence` | the verified, bounded, read-only reader of a run export | `export_key`, `values`, `export`, `storage`, `base` |
| `localrun` | the local runner: planning with resolvers, `ProcessHosts`, the component pool, the wire between hosts and the scheduler, the attempt's mediator, the invocation's `AttemptOptions` (`options`) | `network`, `directories`, `sandbox`, `launch`, `lock`, `package`, `protocol`, `attempt`, `schedule`, `schemas`, `values`, `export`, `version`, `workspace`, `release`, `base` |
| `protocol_conformance` | the host protocol suite (S5 5.16); the probe's manifest, with each host bringing its probe | `protocol`, `base` |
| `component_conformance` | the component suite (S2 2.13): re-executes journals through the local runner and the scheduler; its requester and stub instance are in-process peers of the internal launcher `peer` (`peer`), tasks of the `awere` process | `launch`, `localrun`, `package`, `attempt`, `directories`, `sandbox`, `schedule`, `schemas`, `storage`, `values`, `version`, `release`, `base` |
| `runs` | the internal run layer (the command line's Python layer, not a public module): plan, start, restore, derive, control, `open_run`, `inspect`, `export`, `gc`, observation (`observe`: the views on a run's history, progress, the end of a followed attempt) | `directories`, `sandbox`, `launch`, `package`, `localrun`, `lock`, `attempt`, `schedule`, `schemas`, `storage`, `logical_time`, `values`, `export_key`, `export`, `evidence`, `base` |
| `experiment` | experiment layout, run ids, install and import, experiment export, lineage lookup and explicit removal (`removal`). The component pool lives in `localrun` and the schema pool in `schemas` | `directories`, `package`, `localrun`, `lock`, `attempt`, `runs`, `schemas`, `export`, `export_key`, `release`, `values`, `base` |
| `cli` | `parser` declares the command tree, `_arguments` parses it and formats help, and `entry` imports the selected handler. `read network` uses `read._network`. `follow` handles live reads | `experiment`, `image`, `launch`, `package`, `runs`, `sandbox`, `schemas`, `version`, `component_conformance`, `protocol_conformance`, `release`, `base` |
| `awere` | the top level: `__version__` only, so `import awere` starts nothing | `version` |
| `__main__` | `python -m awere` | `cli` |
| `formats` | generates `spec/formats.md` and the format-to-module table below. Rendering imports registered modules on demand | nothing |

`tests/unit/test_architecture_document.py` keeps the table equal to the dependency map
in `tests/unit/test_import_architecture.py` and to the units of `src/awere`.

What the test enforces:

- The load-time module graph is acyclic. The test checks the declared layouts of `export`,
  `logical_time`, `protocol`, `lock`, `schedule`, `attempt`, `launch` and `storage`.
  It lists the exact internal edges of `export`, `protocol`, `lock`, `schedule` and
  `attempt`, checks that `launch` is acyclic and enforces the `storage` hierarchy.
- The unit graph counts static import statements at load time, in functions and
  for type checking. It equals the table. Format generation also imports modules
  through the registry at runtime.
- `attempt` reaches hosts only through an interface (`attempt.hosts`); it imports neither the
  launcher, the SDK nor the protocol. `localrun` is the one place that joins them.
- `awere_sdk` never imports `awere` (its own test checks it, and that it imports only the
  standard library). The SDK never imports run control or storage: a component's process holds the author
  API, the host end of the protocol and the schema validator, nothing of the framework's
  state. The two implementations of the spec are checked against the same vectors
  (`spec/vectors/`), and the SDK's host against `awere protocol check` with its probe.
- `storage` owns normal SQLite access. Shell completion has a direct non-waiting
  read-only connection. The export layer has private scratch indexes and reads
  the working store through `LocalStorage.read_snapshot`. The storage test
  enumerates the internal dependencies.
- `awere.values` has no flat aggregate (its `__init__` is empty): code imports the
  focused module that defines a name. The top-level `awere` exports `__version__` only, so
  `import awere` does not start the runtime.

## 4. Invariants

These are properties the code and its tests rely on. The contract text is in the chapters.

1. **One fold.** Live scheduling uses elapsed time, measured duration and
   settled network charge. The controller also acts on foreground commands.
   Replay reconstructs the state from recorded operations and cuts.
2. **Journal before effect.** A scheduler operation and its consequences are one
   transaction, written before the operation's outputs reach a host. On call
   failure, the controller terminates the failed host to collect diagnostics,
   then journals the failure before retrying or holding.
3. **Digest checks.** The lock binds components, manifests and schemas by digest.
   A working-store journal read checks each payload digest. The store maintains
   a separate chain index. Export verification checks the export's chain.
   Object reads check reference identity and size. Row reads hash the bytes
   each time. Scoped file reads may reuse a digest check while the file stamps match.
4. **Closure by role.** Which objects belong to a record is declared once, in
   `storage.record_roles`, and not inferred from shapes. Every record type, metadata kind
   and store table declares its roles (an empty declaration is a declaration); an
   undeclared one is refused.
5. **Readers do not guess.** A store, run export or checkpoint file with an unsupported
   version is refused with its reason and the fix. Nothing is migrated silently.
6. **Refusals say how to proceed.** Every refusal carries what was stopped, why, the fix
   and a class (validity or engineering). A validity failure is never retried.
7. **Credentials stay out of the record.** Values reach a host only through the protocol
   after the handshake, hosts start with a scrubbed environment, and the SDK refuses to
   put a credential into a snapshot, an output or evidence. run export keys are read from a named
   slot when needed and never stored.
8. **Components own their state.** The framework does not look inside a component. It stores what
   the component captured as data, hands it back on restore, and learns about the
   component only through its manifest and the protocol.

## 5. Where to look

| Question | Where |
|---|---|
| What must an implementation do? | [`spec/`](../spec/README.md) (S0-S11), vectors in `spec/vectors/`, schemas in `spec/schema/` |
| What are the public names? | [API stability](../docs/reference/api-stability.md), the generated [Python API](../docs/reference/python-api.md) |
| How do I run, restore, derive and read? | [Plan and run](../docs/guide/runs/plan-and-run.md), the [command line](../docs/reference/cli/awere.md) |
| How do I write a component? | [A component in full](../docs/guide/components/component.md), `examples/` |
| How is the code tested? | [Testing](TESTING.md). `tests/unit` holds the architecture and API checks. |
| What changed? | [`CHANGELOG.md`](../CHANGELOG.md) |

## 6. Formats and their modules

The reference framework offers `wake_on`, `measured`, `real_component` and
`directed_delivery`. Its planner refuses components that require
`real_component`.

The specification does not cite internal modules. This table names the module that
writes and reads each format. It is generated from the registry in `src/awere/formats.py`
(`python -m awere.formats --modules notes/ARCHITECTURE.md`), and a unit test fails
when it is stale.

<!-- format-modules:begin (generated by `python -m awere.formats --modules`) -->

| Format | Identifier | Module |
|---|---|---|
| Run lock (contract 1.0) | `awere.lock` | `awere.lock.lock` |
| Component manifest (contract 1.0) | `awere.manifest` | `awere.base.lock.manifest` |
| Run spec (contract 1.0) | `awere.run-spec` | `awere.lock.runspec` |
| Change set (contract 1.0) | `awere.change-set` | `awere.runs.changes` |
| Experiment descriptor | `awere.experiment` | `awere.experiment.directory` |
| Experiment index | `awere.experiment-index` | `awere.experiment.index` |
| Install journal | `awere.install-journal` | `awere.experiment.transaction` |
| Command-line documents | ``awere.cli.<document>`` | `awere.cli.output` |
| Host bootstrap file (contract 1.0) | `awere.bootstrap` | `awere.base.launch.bootstrap` |
| Conformance scenario | `awere.conformance-scenario` | `awere.component_conformance` |
| SQLite store layout | `awere.store-layout` | `awere.storage.backend.sqlite` |
| Run export | `awere.run-export` | `awere.export.run_export` |
| Experiment export | `awere.experiment-export` | `awere.export.experiment_export` |
| Verification report | `awere.verification-report` | `awere_verify.report, awere_verify.experiment` |
| Sealed export (envelope encryption) | `awere.sealed-export` | `awere.export.sealing` |
| Run metadata record | `awere.run-metadata` | `awere.attempt.store` |
| Journal record | journal record, field `record_type` | `awere.storage.repositories.journal` |
| Journal integrity chain | `awere.journal-chain` | `awere.storage.repositories.history_index` |
| Directory tree | `awere.directory-tree` | `awere.schemas.documents` |
| Replay list | `awere.replay-list` | `awere.schemas.documents` |
| Network package | `awere.network-package` | `awere.schemas.documents` |
| Containment report | `awere.containment-report` | `awere.schemas.documents` |
| Journal record `run.network` | `awere.run.network` | `awere.attempt.records` |
| Journal record `run.outputs_captured` | `awere.run.outputs-captured` | `awere.attempt.records` |
| Journal record `run.attempt_started` (contract 1.0) | `awere.run.attempt-started` | `awere.attempt.records` |
| Journal record `run.initialized` (contract 1.0) | `awere.run.initialized` | `awere.attempt.records` |
| Journal record `run.called` (contract 1.0) | `awere.run.called` | `awere.attempt.records` |
| Journal record `run.committed` (contract 1.0) | `awere.run.committed` | `awere.attempt.records` |
| Journal record `run.rejected` (contract 1.0) | `awere.run.rejected` | `awere.attempt.records` |
| Journal record `run.violation` (contract 1.0) | `awere.run.violation` | `awere.attempt.records` |
| Journal record `run.instance_initialized` (contract 1.0) | `awere.run.instance-initialized` | `awere.attempt.records` |
| Journal record `run.framework_event` (contract 1.0) | `awere.run.framework-event` | `awere.attempt.records` |
| Journal record `run.stopped` (contract 1.0) | `awere.run.stopped` | `awere.attempt.records` |
| Journal record `run.dropped` (contract 1.0) | `awere.run.dropped` | `awere.attempt.records` |
| Journal record `run.pending_end` (contract 1.0) | `awere.run.pending-end` | `awere.attempt.records` |
| Journal record `run.dynamic_instance` (contract 1.0) | `awere.run.dynamic-instance` | `awere.attempt.records` |
| Journal record `run.ended` (contract 1.0) | `awere.run.ended` | `awere.attempt.records` |
| Journal record `run.failed` (contract 1.0) | `awere.run.failed` | `awere.attempt.records` |
| Journal record `run.retried` (contract 1.0) | `awere.run.retried` | `awere.attempt.records` |
| Journal record `run.held` (contract 1.0) | `awere.run.held` | `awere.attempt.records` |
| Journal record `run.hold_expired` (contract 1.0) | `awere.run.hold-expired` | `awere.attempt.records` |
| Journal record `run.paused` (contract 1.0) | `awere.run.paused` | `awere.attempt.records` |
| Journal record `run.resumed` (contract 1.0) | `awere.run.resumed` | `awere.attempt.records` |
| Journal record `run.recording_selected` (contract 1.0) | `awere.run.recording-selected` | `awere.attempt.records` |
| Journal record `run.caught_up` (contract 1.0) | `awere.run.caught-up` | `awere.attempt.records` |
| Journal record `run.checkpoint_published` (contract 1.0) | `awere.run.checkpoint-published` | `awere.attempt.records` |
| Journal record `run.attempt_ended` (contract 1.0) | `awere.run.attempt-ended` | `awere.attempt.records` |
| Journal record `run.host_started` (contract 1.0) | `awere.run.host-started` | `awere.attempt.records` |
| Journal record `run.evidence` (contract 1.0) | `awere.run.evidence` | `awere.attempt.records` |
| Scheduling spec (contract 1.0) | `awere.schedule-spec` | `awere.attempt.specdoc` |
| Checkpoint (contract 1.0) | `awere.checkpoint` | `awere.attempt.checkpoints` |
| Component snapshot (contract 1.0) | `awere.snapshot` | `awere.attempt.snapshots` |
| Origin (contract 1.0) | `awere.origin` | `awere.attempt.preparation` |
| Checkpoint file (contract 1.0) | `awere.checkpoint-file` | `awere.export.checkpoint_file` |
| Host protocol (contract 1.0) | `awere.host-protocol` | `awere.protocol` |
| Schema document (schema language) | `awere.schema` | `awere.base.schema` |
| Release manifest | `awere.release` | `awere.release.manifest` |
| Schema vectors | `awere.schema-vectors` | `awere.schemas.package` |
| Trajectory | `awere.trajectory` | `awere.schedule.records` |
| Framework state | `awere.framework-state` | `awere.schedule.state` |
| Component conformance report | `awere.component-conformance-report` | `awere.component_conformance.report` |
| Protocol conformance report | `awere.protocol-conformance-report` | `awere.protocol_conformance.runner` |

<!-- format-modules:end -->

Plain run and checkpoint ZIP writers use level 3 deflate for JSON and
JSONL. Where they probe object bytes, they sample at most 64 KiB and store
the member if a sample of at least 4 KiB compresses to 98 percent or more
of its original size.

The loader uses bounded seekable spools for decoded bundle parts when hashing
requires file order. Independent experiment verification uses `--tmp` to
override the default spool location beside the experiment export.

The verifier's source digest covers immediate package files with names
ending in `.py` or `.json`. It hashes the canonical list of
`[filename, digest]` pairs in Unicode code point order by filename. Each
file digest covers the exact bytes.

The format test helpers validate payloads and framework states written by
the reference fold, controller and network writer, including diagnostic
state with in-flight calls.

## 7. Reference containment implementation

### Sandbox backends and stage

A backend turns a normalized profile into a host launch command. Its availability
report gives its version, the kernel and security modules, or the reason it is
unavailable. The profile includes the root, ordered binds and access modes, work
directory, environment, descriptors, filter, limits and GPU request. Planning
and launch compare its digest with host paths and descriptor numbers masked.

Preparation builds the containment profiles. At attempt start, the chosen backend
generates and checks the component command before preflight and host launch.
Bubblewrap uses this form. See
`src/awere/sandbox/bubblewrap.py` for option assembly.

```text
bwrap --clearenv --unshare-user --disable-userns --unshare-pid --unshare-ipc --unshare-uts
      --unshare-cgroup --unshare-net --new-session --die-with-parent --cap-drop ALL
      --seccomp FD --info-fd FD --block-fd FD
      --ro-bind ROOTFS /  --proc /proc  --dev /dev
      --size BYTES --tmpfs /tmp  --size BYTES --tmpfs /dev/shm  --size BYTES --tmpfs /awere
      --ro-bind CODE /awere/code  --bind WORK /awere/work  --ro-bind RUN /awere/run
      --bind STAGING /awere/run/staging
      [--bind COPY MOUNT | --ro-bind SOURCE MOUNT]...  --remount-ro /awere
      --chdir /awere/work  --remount-ro /dev  --setenv NAME VALUE ...  HOST-COMMAND BOOTSTRAP
```

Bubblewrap builds a temporary read-only root when a mount point needs directories
absent from the image. The builder binds existing entries read-only, reproduces
links and creates the required mount points. The launcher holds the first
process and sets its resource limits after namespace creation. Applying the
process limit before this step can count unrelated processes of the user.

Apptainer uses a read-only frame at `/awere`, with the stage and the mount
points. It masks host sysfs and the host resolver's directory, including the
parent of a linked `/etc/resolv.conf`. The stage replaces the environment from
its arguments so site defaults and shell interpretation do not change the
profile. The command reader checks the options and source and target paths.
See `src/awere/sandbox/apptainer.py` and `src/awere/sandbox/frame.py`.

```text
apptainer exec --userns --containall --no-privs --net --network none [--nv]
      --bind FRAME/awere:/awere:ro  --bind CODE:/awere/code:ro  --bind WORK:/awere/work
      --bind RUN:/awere/run:ro  --bind STAGING:/awere/run/staging
      [--bind COPY:MOUNT | --bind SOURCE:MOUNT:ro]...  --bind FRAME/empty:/sys:ro
      --bind FRAME/empty:/run/systemd/resolve:ro  [--bind FRAME/empty:RESOLVER-DIRECTORY:ro]
      [--bind FRAME/empty:/dev/dri:ro --bind FRAME/nofile:/var/run/nvidia-persistenced/socket:ro]
      [--bind FRAME/nofile:/dev/nvidiaN:ro]...
      ROOTFS /awere/stage FD LIMITS /awere/work NAME=VALUE ... -- HOST-COMMAND BOOTSTRAP
```

The stage is a static x86-64 Linux program with no libc. In Apptainer it reads
and closes the filter descriptor, applies hard and soft limits, enters the
work directory, leaves the backend session, replaces the environment, sets
no-new-privileges, loads the filter and executes the host. Bubblewrap applies
the filter, limits and environment itself. With routes, both use the stage to
bind the loopback listeners and pass them over an inherited Unix socket with
`SCM_RIGHTS`. The stage closes the channel and executes the host. Listening
sockets retain their network namespace when held by the mediator. In debug
mode, the launcher races for ephemeral ports while holding sockets that exclude
the attempt's pin ports.

On Linux, `RLIMIT_CORE=1` uses the crash helper's recursion guard for piped
`core_pattern`. A zero limit can still invoke the host helper. The filter
prevents changing the limit, and the probes check normal limit reads and an
unrelated limit as a control.

**GPU assignment.** Apptainer's `--nv` supplies devices and driver libraries.
The backend reads each UUID, PCI bus and minor number from the NVIDIA driver's
GPU descriptions and applies the selection rules of
[S9 §9.4.4](../spec/S9-containment.md#944-backends).
The frame masks every ungranted `/dev/nvidiaN` and the persistence daemon's
socket with an empty file. It binds an empty directory over `/dev/dri`.
The stage
exports granted UUIDs in grant order and puts `/.singularity.d/libs` first in
`LD_LIBRARY_PATH`.

For a profile with a GPU the backend reads the site settings in
`apptainer.conf`, located by `apptainer buildcfg`. It refuses the grant when
the site forces `--nv`, uses the `nvidia-container-cli` mode, or the file
cannot be read. A profile without a GPU does not read the file. On a site that
forces `--nv` the declared-mounts probe refuses it.

On a GPU profile's first preflight the probe driver makes one extra start.
It removes `--nv` and the binds covering `/dev/dri`, the persistence socket
and the ungranted GPUs. Their destinations can be absent without `--nv`.
Every other bind and every stage argument stays. The driver gives the main
probe the cover targets and the extra start's reachable mount paths. The
probe checks both against the declared mounts where they occur in the main
start. It reports the remaining paths in sorted order as `gpu_mounts`.
For a GPU profile the pass stores the canonical digest of that list alongside
the probe count. The cache key includes the ordered device paths because
the invoker's selection can change between attempts. No comparison runs on
a cache hit. The attempt records that same digest on the instance or group.
Its device list comes from the command's grant, with the driver's model,
kernel module version and PCI vendor and device IDs when available. UUIDs,
serial numbers and bus addresses stay out of the list.

In the main start, probes check for an empty display directory, empty regular
files over the socket and the ungranted GPUs, and no reachable socket.
The device probe checks the granted GPUs and the control and capability
devices. Apart from the device mounts and
Apptainer's read-only library tmpfs, additions must be regular files on
`ro,nosuid,nodev` mounts. The driver matches the device and filesystem root
from the sandbox mount table to the host's mount table. It checks device and
inode before using the host UID and mode. This avoids relying on the user
namespace's overflow UID. Only root-owned files readable by all and writable
by neither group nor others pass.

The Apptainer 1.5.5 checks on Linux 6.8 covered host resolver mounts, environment
preservation through the stage and the same-user namespace limitation. These
observations are tied to the measured backend and kernel.

### Mediator processes and record release

| Process | Holds | Does |
|---|---|---|
| **Parsing process** | The route table, placeholders, the attempt's CA key | Sandbox TLS and HTTP, and the admission pipeline. On an uncredentialed route, the entire pipeline, including upstream TLS and the response. On every route, the release to the client |
| **Credential process** | The route table, the real credential values, substitution values and substitution keys | Takes only structured messages, which it checks itself. Upstream TLS and responses on credentialed routes: the upstream pipeline, up to the release |
| **Broker** | The route table | Resolves names, opens connections and holds package socket pools. It parses neither sandbox nor upstream bytes |

The parsing process and broker start with cleared environments. The launcher
sends real credential and substitution values once on a descriptor inherited
only by the credential process. A recorded or cached answer is served by
parsing without sending the recorded request to the credential process. A run
with no live credentialed route needs no credential process.

The parsing and credential channel uses bounded, length-prefixed binary fields.

```text
exchange{network, source, execution, route, method, target, headers, body, task, sent}
reply{network, resolved, status, headers, body}    refused{network, resolved, code}
gone{network}
segment{network, status, headers, body}
```

The credential process checks independent route and source tables, counters
and position declarations. It derives the credential identity from a granted
placeholder. The message carries neither identity nor replacement offsets.
Refusals follow [S9 §9.10.6](../spec/S9-containment.md#9106-failures-at-the-network-boundary).
A segment crosses after it is journaled, and the parsing process checks the head for consistency across
the segments and final reply. A failed streamed reply ends with `refused`.
The final reply and refusal carry the settlement's `resolved` flag.

The framework opens socket pairs to both processes. It sends `begin(instance,
execution)` to both and waits for acknowledgement before dispatching a batch.
It sends `end(execution, cause)` to parsing and, once it answers, to the
credential process. It sends shutdown to both and replay lists and cut queries
to parsing. Each process sends the framework the records and objects it
owns and waits for an acknowledgement where the journal fence requires it.

| Process | May | May not |
|---|---|---|
| **Parsing process** | Process HTTP and TLS on handed sockets, read the interpreter, libraries and CA, and write its own staging files | By seccomp, everything off its list, among them `socket`, `socketpair`, `connect`, `bind`, `listen`, `sendmmsg`, `execve`, `fork`, `ptrace`, `process_vm_*`, `pidfd_*`, `kcmp`, `kill` and `io_uring_*`. By Landlock, as a second layer: any TCP connect, any file off its list, the `/proc` of other processes, ptrace-class access outside its domain, and signals and abstract sockets where the kernel scopes them |
| **Credential process** | Originate TLS, and read and write on sockets it is handed. It opens no file: interpreter, modules and trust store are loaded before the filter | All of the above, and also `accept` and every file call. Landlock gives it no file rule |
| **Broker** | Resolve names, connect by TCP on the table's ports, hold package socket pools | Read any file but the resolver's, `execve`, `fork`, `ptrace`, `process_vm_*`, `pidfd_*`. It takes one fixed-form message on each of two channels and no sandbox bytes: on the parsing process's channel it serves uncredentialed routes only, on the credential process's credentialed routes only |

Each process has a separate Landlock domain, a seccomp filter and dumpability
disabled. Landlock constrains TCP ports. The broker binds connections to checked
addresses, and passes the socket and its peer address by `SCM_RIGHTS`. The broker
uses TCP DNS on port 53 with resolver addresses read before confinement. Its two
channels distinguish credentialed from uncredentialed routes. The parsing and
credential filters were originally measured at 72 and 58 outright calls plus
seven argument-checked calls each. The current allow-lists live in the source and their digests contribute to
the probe suite.

The confinement limits what each compromised process can reach. The parsing
process holds the attempt CA and can submit otherwise valid requests to granted
routes, while the credential process handles secret material and upstream
responses for fixed routes. Neither can open new connections. The broker has
no credential values and receives fixed-form requests. The broker checks
addresses and ports. The sending process enforces authority at HTTP and TLS.
The processes themselves are trusted for the correctness of their records.

Each upstream HTTP pool keeps at most eight idle connections per key and 128
in total, expiring idle entries after four seconds. The pool holds no request
or response bytes.

**Reply release.** The parsing process sends a plain live settlement with its release
timestamp just before giving the reply. A settlement from the credential process, or one
whose request is tagged or whose duration is computed, can need a later internal
`release` message from the parsing process. That message completes the one journal
settlement with its release timestamp, take sequence number or computed duration as
applicable. If the reply is never released, the ordering interval ends at settlement.
The fence journals any settlement still held.
The structured message `exchange` carries the tag
(`task`, `sent`), which the credential process checks for form and copies into its records.

### TLS termination

The parsing process generates the CA in memory and exports its public
certificate to the launcher. The CA is ECDSA P-256 with 30-day validity.
The implementation uses a separate ECDSA P-256 key shared by the leaves, with
name or address SAN, key identifiers and server authentication. A leaf has a
day's validity, backdated by an hour, and is renewed after twelve hours. Python's
TLS context loads the leaf and its key from files in the parsing process's
private staging area. The process unlinks the files after loading. The launcher
binds the CA using the mount rules of
[S9 §9.6.4](../spec/S9-containment.md#964-proxy-and-base-routes). Debug trust
variables name the attempt-local file.

Measurements on a development machine with OpenSSL 3.5 and Python 3.12 gave
0.4 ms median leaf minting, 1.5 ms for the first leaf, and 0.7 ms for a TLS
handshake. From an L2 sandbox, `urllib` took 1.9 ms for the tunnel and handshake.

### Local host launcher

The reference launcher exposes `start(spec, bootstrap)` and keeps a handle
for status, termination and collection. Status moves from `queued` to
`running` to `exited(status)`. Collection returns the exit status and the
captured diagnostic streams. At debug, termination first sends SIGTERM to
the process group. At L2 it sends SIGTERM to processes inside the sandbox,
which leaves them time to flush. After the grace period the launcher kills
the outer group. The conformance `peer` launcher substitutes a framework task
and uses the task's messages as its log. Terminating it produces status −15.

For a routed L2 host, the network stage binds listeners, hands them to the
mediator and uses `exec` to run the host with the intended bootstrap argument,
environment and connection. At debug the framework opens the listener outside
the sandbox. The local launcher passes a socket-pair descriptor to the
host in both modes.

The reference unpacks a package once per attempt alongside its data parts.
It uses the verified unpacked tree to compare debug code at the end of the
attempt, then removes both trees, including directories made unreadable by
the host. Debug launches the declared host command directly with the bootstrap
as its last argument. A Python SDK bundle finds `python3` on the effective `PATH`.

### Package launch and capture

Before the package starts, the stage creates its pool of unconnected sockets
in the package network namespace, one per declared concurrency slot.
The stage hands off listeners followed by the package pool over one socket
(`listen CONTROL PORTS+COUNT`). The launcher forwards the pool to the broker over
a separate channel. For each exchange the broker connects an available socket
in the package namespace and hands it to parsing, retaining a duplicate for
recycling with `connect(AF_UNSPEC)`. Parsing polls readiness through the pool
and keeps the most recent possibly unread reply per connection.

When capturing packages, the launcher sends `SIGSTOP` across their PID namespaces,
asks parsing for the open and possibly unconsumed requests, captures the
directories, and sends `SIGCONT`. It resumes already stopped processes if
quiescence fails. The mediator can settle requests while packages are stopped.

Directory capture walks by descriptor without following links and reopens only a
verified regular file with the same inode. It checks for existing content in the
store to avoid writing duplicate bytes and still hashes every byte read. Restore
and tar export traverse a validated hierarchy without collecting all flat paths.
The directory modes, reference closure and limits are in
[S7 §7.11.1](../spec/S7-persistence.md#7111-composition).

### Containment probe harness

The preflight program lives in `src/awere/sandbox/probe_program.py`. Backend
conformance adds the drivers in `src/awere/launch/probes/`. These are the suite
inventory, with exact IDs also printed in `awere.containment-report`.
The local probe root is assembled from the running interpreter and cached beside
the image store. The harness starts host-side IPv4, IPv6, datagram and Unix
listeners, writes token files and launches a sibling sandbox. It uses `TMPDIR`
when usable and falls back to `/tmp` if a pathname would exceed the Unix socket
limit.

The filesystem probe reads `/proc/self/mountinfo` and checks mount flags
against declared mounts and backend allowances. The process probes exercise
architecture and filter behavior with positive controls where the host permits
them. The upload comparison is `routes/a long body is read in linear time`.
A refused preflight names the first five failed probes and counts any others.

The `pools` driver checks production reuse across changes to source, route,
scheme, host, port and identity. The `latency` driver uses a hostile test package
shared by two sources to check precision, bounds, deadline, payload budget and
release of pool slots after refusal. Package cut and restore checks and broader
route, substitution and limit cases live in integration tests. Pure parser and
policy tests run in the unit tier with seeded mutations of the vector corpus.
They check bounded processing, typed refusals and round-trip parsing for accepted
requests. The framework does not fuzz the linked TLS library.

## 8. Reference command-line implementation

### Read-only planning and following

Planning uses read-only store connections and may update SQLite's shared-memory
coordination file (`-shm`) for an active or killed attempt. Python may cache
bytecode for installed framework modules. Neither cache is part of the stored
run evidence.

A follower opens short read-only views of the run store. On Linux it uses
inotify to watch for creation, writes and replacement of the SQLite write-ahead
log. A timeout ensures periodic reads, with a 250 ms minimum polling interval
when inotify is unavailable. The final poll follows the read that sees the
attempt end, so records committed before the end reach the client.

### Image import and containment checks

The image store defaults to `$XDG_CACHE_HOME/awere/images`, under
`~/.cache` by default. `AWERE_IMAGE_STORE` overrides it. Each unpacked image
and its manifest and configuration live under `rootfs-sha256-<hex>/`.

The reference SIF importer locates the primary Squashfs partition and invokes
`unsquashfs` from PATH (squashfs-tools 4.5.1 or later) at the partition offset
without copying the partition out. It writes the converted OCI layout to a
private sibling of the image store and passes it through the OCI importer.
The reference importer decodes tar+zstd layers with Python 3.14 or later.

The general containment check uses a read-only probe root built from the
reference interpreter. It is cached at `$XDG_CACHE_HOME/awere/probe-root`,
under `~/.cache` by default, and built without fetching an image.

## 9. Reference persistence implementation

The working store uses SQLite layout `awere.store-layout` 1. Its tables
hold run and attempt records, journal records and their chained digests,
and objects of up to 1 MiB. Journal rows store the stream id, sequence,
record type and record version, and the payload bytes and digest. A store
writes a small object in or before the transaction of the first record
that cites it. Small objects staged beyond
16 MiB can be committed in advance. Derivation verifies and copies the
starting closure before publishing the run record. Large objects use
files and are copied by value. Within a run, `attempts/` holds host working
directories, `code/` holds unpacked code and `spool/` holds incoming chunks.

A large object uses fixed 8 MiB pages, with a final page of 1 byte to
8 MiB. An object of one page is that page. Larger objects use up to 64
content-addressed index nodes with up to 1 024 pages each. Successive
versions can share unchanged pages and index nodes. The store streams
pages and syncs published large objects and the objects directory before
returning from the put. Restore, export and collection follow the page
index. The Python SDK groups its own snapshot entries independently of
this layout. Leaving page boundaries stable across captures helps reuse.

A stopped store opens through SQLite's immutable URI. A live store uses
the read-only URI and SQLite's shared-memory read marks. A WAL with
commits and no shared-memory index, or a hot rollback journal, can require
recovery by a writer. A reader that outlives the writer can leave the WAL
and its derived index for the next writer to checkpoint. Outside a transaction
the reference reader can reopen the connection between statements when it sees
a WAL index or database change. See [S7 7.4.1](../spec/S7-persistence.md#741-working-store)
for a read interrupted by writer startup.

SQLite hands WAL frames to the operating system before a commit returns.
A background flusher enforces the consistent-prefix window between
commits. The framework caches its package digest once per process. When
the replay fold lacks earlier last-call facts and an input arrives before
τ, it uses `may_be_busy` to decide placement. That fallback moves the input
for an instance that can be busy and refuses it otherwise. The history index stores
the chain digest at each record. A selected read can verify a payload's
stored bytes without decoding it.

Export, checkpoint publication, restore checks, derivation and collection
use the role registry in `src/awere/storage/record_roles.py` for ownership.
The registry covers journal types, metadata kinds, object families and
store tables, including declarations with no owned references.
Confirmed collection deletes unkept object rows in a transaction.
Database space returns when the WAL is checkpointed. Collection also
accounts for interrupted writes in the temporary directory. Experiment
pool deletion uses a hidden sibling for the durable removal protocol of
[S7 7.4.8](../spec/S7-persistence.md#748-retention).

Directory-tree verification reads each distinct subtree document once and
counts its occurrences when checking expanded bounds. Restore walks with
directory descriptors. Restore and directory tar export traverse the
hierarchy without retaining all flat paths.

Plain exports can use on-disk SQLite scratch indexes. Sealed run and
checkpoint paths use in-memory indexes for their sealed inventories and
closures. The ZIP central directory uses memory proportional to the number
of embedded objects. AEAD uses `cryptography`. HKDF and HMAC use the standard
library.

## 10. Reference SDK and component conformance

### Release staging

SDK pack locks its stage and writes an ownership marker when it creates
the stage and when it publishes a build. It reclaims only an unlocked stage
that it recognizes by the marker. It checks the marker of an existing
output before replacing it. The marker is local publication metadata
and does not contribute to release identity. A release pack can reuse a
byte-equal, verified read-only bundle by hard link. It copies when linking
is unavailable.

### SDK snapshot storage

The SDK partitions a map with many keys into a power-of-two number of
entries. It groups small binary payloads by a hash of their position, aiming
for groups of about 1 MiB. It keeps the previous group count while the total
stays within a factor of two of its range. The SDK memoizes groups and
rebuilds one only when its content changes. Payload records identify their
entry and any tar member. Restore decompresses each required group once and
streams file members into place after checking their lengths.

### Component conformance peers

The requester and stub are ordinary packages and manifests with a
fixed executable host file. The internal `peer` launcher runs the peer host as an `awere` task
connected by a socket pair. It receives an unpacked bundle and reads its
fixed host file and generated data. It skips the local process launcher's
environment and sandbox setup. The peer runs with the framework. The subject launches under its own containment setting.
