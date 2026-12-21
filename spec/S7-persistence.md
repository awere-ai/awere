# S7. State and persistence

This chapter defines object ownership, working stores, history, durability, replay,
reproducibility, checkpoints and route sources. [S7A](S7A-export-formats.md)
defines the export containers. [S7B](S7B-record-formats.md) defines journal
records and framework state.

**Contents**

- [7.1 Terminology](#71-terminology)
- [7.2 Persisted objects and their containment](#72-persisted-objects-and-their-containment)

    - [7.2.1 Containment tree](#721-containment-tree)
    - [7.2.2 Code is referenced, never carried](#722-code-is-referenced-never-carried)

- [7.3 Identities](#73-identities)

    - [7.3.1 Lock](#731-lock)
    - [7.3.2 Run](#732-run)
    - [7.3.3 Attempt](#733-attempt)
    - [7.3.4 Restore versus derive](#734-restore-versus-derive)
    - [7.3.5 Checkpoint identity and origin](#735-checkpoint-identity-and-origin)

- [7.4 Working stores, run exports and checkpoint files](#74-working-stores-run-exports-and-checkpoint-files)

    - [7.4.1 Working store](#741-working-store)
    - [7.4.2 Immutability and loading](#742-immutability-and-loading)
    - [7.4.3 Export](#743-export)
    - [7.4.4 Run export](#744-run-export)
    - [7.4.5 Checkpoint file](#745-checkpoint-file)
    - [7.4.6 Provenance](#746-provenance)
    - [7.4.7 Starting an attempt](#747-starting-an-attempt)
    - [7.4.8 Retention](#748-retention)
    - [7.4.9 Experiment export](#749-experiment-export)

- [7.5 History](#75-history)

    - [7.5.1 Journal](#751-journal)
    - [7.5.3 Views](#753-views)

- [7.6 Recording](#76-recording)

    - [7.6.1 Recording levels](#761-recording-levels)
    - [7.6.2 Recording fidelity](#762-recording-fidelity)

- [7.7 Durability](#77-durability)

    - [7.7.1 Network records and the fence](#771-network-records-and-the-fence)

- [7.8 The transition function and replay](#78-the-transition-function-and-replay)

    - [7.8.1 apply](#781-apply)
    - [7.8.2 Requirements on records](#782-requirements-on-records)
    - [7.8.3 Live path](#783-live-path)
    - [7.8.4 Replay](#784-replay)
    - [7.8.5 Test vectors](#785-test-vectors)

- [7.9 Reproducibility layers](#79-reproducibility-layers)

    - [7.9.1 Trusted base and limits](#791-trusted-base-and-limits)

- [7.10 No side doors](#710-no-side-doors)
- [7.11 Checkpoints](#711-checkpoints)

    - [7.11.1 Composition](#7111-composition)
    - [7.11.2 Capture timing](#7112-capture-timing)
    - [7.11.3 Capture kinds](#7113-author-snapshots-and-system-captures)
    - [7.11.4 Machine-bound captures](#7114-machine-bound-captures)
    - [7.11.5 Restore checks](#7115-restore-checks)
    - [7.11.6 Derivation](#7116-derivation)

- [7.12 Source modes](#712-source-modes)

    - [7.12.1 Modes](#7121-modes)
    - [7.12.3 Matching replies](#7123-matching-replies)
    - [7.12.5 Replay lists](#7125-replay-lists)

- [7.13 Failures and recovery](#713-failures-and-recovery)

    - [7.13.1 Scope](#7131-scope)
    - [7.13.2 Failure records](#7132-failure-records)
    - [7.13.3 Presets](#7133-presets)
    - [7.13.4 Single-step automatic recovery](#7134-single-step-automatic-recovery)
    - [7.13.5 Multi-step recovery is a new attempt](#7135-multi-step-recovery-is-a-new-attempt)
    - [7.13.6 Retry accounting](#7136-retry-accounting)

- [7.14 What a run records about itself](#714-what-a-run-records-about-itself)
- [7.15 Interfaces with other chapters](#715-interfaces-with-other-chapters)

## 7.1 Terminology

Every term below is used with exactly this meaning in this chapter.

| Term | Definition |
|---|---|
| **Object** | An immutable byte string stored and referenced by its digest ([S1 §1.7](S1-data-model.md#17-digests)). |
| **Closure** | An object together with all objects it owns, directly or transitively. |
| **Working store** | Mutable local storage in which runs execute: attempts, journals and checkpoints are written there. |
| **Run export** | An immutable, self-verifying export format holding one complete run (7.4.4). |
| **Experiment export** | An immutable export format holding an experiment directory's runs (as run exports), component pool, sources and attachments (7.4.9). |
| **Checkpoint file** | An immutable export format holding one checkpoint with its lock and origin, and no history (7.4.5). |
| **Lock** | The planned configuration and dependencies of an attempt (S6). |
| **Run** | One trajectory, identified by a run id and defined by a lock and an origin. The trajectory is defined in [S4 4.19](S4-time-and-scheduling.md#419-the-trajectory). |
| **Origin** | How a run starts: *fresh*, or *derived* from a source checkpoint with a change set (7.3.5). |
| **Change set** | The recorded list of changes a derived run applies to its source checkpoint. It may be empty. |
| **Derived run** | A run whose origin is a source checkpoint. |
| **Attempt** | One contiguous execution segment of a run, with an explicit start (7.3.3). |
| **Start** | How an attempt begins: `fresh`, `restored` or `derived` (7.3.3). |
| **Cut** | A position in a run at which the framework state and every participant's state are taken together. |
| **Participant** | A component instance or an external service the run uses. |
| **Framework state** | The framework's causal state at a cut, for example pending messages with their payloads, timers, counters and dynamic instances. Component-internal state is not part of it. |
| **Component snapshot** | The state data a component produces at a cut. |
| **Author snapshot** | A component snapshot produced by the component's own code and restored by it. |
| **Checkpoint** | Framework state and a capture entry for each component at one cut. |
| **Starting checkpoint** | The checkpoint a derived run starts from. |
| **Restore** | Starting an attempt from a checkpoint. |
| **Derive** | Creating a derived run from a checkpoint and a change set. |
| **Export** | The explicit operation that packages selected content of a working store into a run export or a checkpoint file. |
| **History** | Everything recorded about a run over time: its journals and views (7.5). |
| **Journal** | The ordered, append-only sequence of records of one attempt. |
| **Causal record** | A journal record that changes the framework state when applied (7.8). |
| **Evidence record** | A journal record that does not change the framework state: a source-attributed statement about execution, such as a model call, token use or an owner annotation. |
| **Framework-observed** | Produced by the framework from what it observed itself. Authoritative. |
| **Component-reported** | Claimed by a component about itself. Untrusted. |
| **View** | A projection of a component's state for display and live progress, stored outside the journal and in no verification ([S8 8.2](S8-observation.md#82-views)). |
| **Recording level** | How much of each message the journal keeps: `full` or `digest` (7.6.1). |
| **Recording fidelity** | The declared relation between a stream's delivered bytes and its recorded bytes (7.6.2). |
| **Durability mode** | When journal records become durable relative to delivery: *strict* or *consistent prefix* (7.7). |
| **`apply`** | The pure transition function from a framework state and one record to the next framework state (7.8). |
| **Replay** | Folding journal records through `apply`, without re-deciding anything (7.8.4). |
| **Verification** | Replay that compares the folded framework state with a checkpoint's framework state. |
| **Source mode** | How a route serves requests (7.12). |
| **Tag** | A recorded statement attached to a run that names a guarantee that did not hold or a condition that weakens its results. |
| **Failure** | An execution, host or framework operation outside the framework's own logic that did not complete as its contract requires (7.13). |
| **Failure record** | The journal record that describes one failure (7.13.2). |
| **Retry** | A framework-level re-execution of a failed, uncommitted execution. An Agent's own in-task retry is not a retry in this sense. |
| **Failure preset** | One word in the lock that selects a failure policy: `hold`, `unattended` or `strict` (7.13.3). |

Containment levels L1–L4 (plus the tagged developer debug mode) and the egress presets are defined in S9. This chapter uses them by name.

## 7.2 Persisted objects and their containment

### 7.2.1 Containment tree

A run owns its lock, its origin if derived, and the records of its attempts.
An attempt has a start, a journal when it has begun writing records, and any
checkpoints published by that journal. Views are optional (7.5.3).

1. An export embeds the owned object closure required by its format and
    lists external citations separately. A digest alone does not establish
    ownership. See [S7A 7A.2–3](S7A-export-formats.md#7a2-run-export-awererun-export-1).
2. Restoring from a standalone checkpoint needs its owned closure, lock and
    component code. The source journal and views are unnecessary.
3. A saved component snapshot by itself has neither framework state nor the
    other components' state. It serves as history.

### 7.2.2 Code is referenced, never carried

1. A run export or checkpoint file MUST NOT carry component code. The lock
    identifies each instance's and dynamic group's package and manifest by digest
    ([S6 6.3](S6-declarations-and-locks.md#63-lock-fields)). Component snapshots are
    carried as data.
2. External assets a component needs MUST be distributed with the package or
    referenced by digest. OCI images and data mounted from a host path are cited
    by digest and omitted from every export ([S9 9.4.9](S9-containment.md#949-component-environments-at-l2)).
3. The experiment export carries the component pool (7.4.9).

## 7.3 Identities

### 7.3.1 Lock

A lock is identified by its digest, the digest of its canonical value ([S1 §1.7](S1-data-model.md#17-digests)). Several runs MAY
share one lock, for example replicates of a nondeterministic Agent.

### 7.3.2 Run

1. A run is one trajectory: a run id, a lock and an origin.
2. A run never branches. A continuation that is not a further attempt of the run (7.3.3) is a new
    derived run (7.3.4).
3. A run id MUST NOT be reused for another run.
4. **Run ids are minted.** AWERE mints every run id as
    `<UTC time YYYYMMDDTHHMMSS>-<8 lowercase Crockford base32 characters>[-<name>]`, for example
    `20261023T220658-k3v9q2m7-baseline`. The name is optional, given by the user for reading, and
    matches `[a-z0-9][a-z0-9._-]{0,63}` (1–64 characters, starting with a lowercase letter or digit). The time comes first, so a directory lists in creation
    order; the random part (40 bits) makes ids distinct across users in practice. A local collision
    is retried when the run directory is created; a collision across users needs the same second
    and the same random part, and even then import refuses a same-id run with other content, so a
    collision is never silent.
5. The run id is the identity: it is the name of the run's directory and the `source_run_id` of
    origins, and it cannot be chosen or renamed. A run directory whose name is not the run id it
    holds is refused with the fix "rename it back to `<id>`" (an engineering refusal). The run id
    stays non-causal: the same-instant shuffle uses instance names, which are causal ([S2 2.4](S2-component-model.md#24-lifecycle) item 6).
6. **Rerun.** A rerun plans the source lock again and starts a fresh run.
    Select the latest attempt's lock from a run directory or run export, or the
    captured lock from a checkpoint file. Record the source run id and selected
    lock digest in `rerun_of`. This citation is outside derive lineage (7.3.5).
7. The run record and each `run.attempt_started` carry the framework version and
    `framework_digest`. Hash the framework package's files with the bundle file
    framing of [S2 2.3](S2-component-model.md#23-declarations) item 6. Exclude
    bytecode, the interpreter and dependencies.

### 7.3.3 Attempt

1. An attempt is one contiguous execution segment of a run. Attempt N has id
    `RUN_ID:attempt-N`. Its start kind is `fresh`, `restored` or `derived`.
2. Restore starts a further attempt after an interruption. Pausing and resuming
    continue the same attempt ([S10 10.2](S10-run-control.md#102-commands)).
3. The attempt record MUST hold the start. The first journal record
    (`run.attempt_started`) MUST repeat it when the stream exists. The allowed
    empty prefixes are defined in [S7B 7B.9.1](S7B-record-formats.md#7b91-cross-record-checks-on-a-run-export).
4. The latest attempt defines the trajectory after its start cut. Records of
    earlier attempts after that cut remain as evidence and MUST NOT be deleted
    or rewritten.

The framework scopes idempotency keys for commands and observations to the
attempt. A caller can reuse a key in a later attempt with a distinct identity.

### 7.3.4 Restore versus derive

The user chooses the operation; each operation has a fixed meaning. A run has exactly one valid
continuation at any time.

1. **Restore** a checkpoint as a new attempt of the same run. This declares that the new attempt
    supersedes any earlier continuation after the checkpoint's cut. The superseded records remain as
    evidence. A restore MUST be refused while an earlier attempt of the same run is still running.
    Typical use is continuing after an interruption, including when the same checkpoint was already
    used for an earlier recovery.
2. **Derive** a new run from a checkpoint. Earlier continuations stay valid, so this is how to
    resample, run parallel arms or continue someone else's run. Its change set MAY be empty.

### 7.3.5 Checkpoint identity and origin

1. A checkpoint's portable identity is the digest of its canonical document
    ([S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)).
    The document includes its local name.
2. The digest stays the same when the checkpoint is exported or loaded.
3. A derived run's origin identifies the source checkpoint by digest, run id,
    lock digest and cut. It records the change set and the source export root
    if known. The run owns the source checkpoint document and its closure
    ([S7B 7B.7](S7B-record-formats.md#7b7-origin-awereorigin-1)).
4. Each origin cites exactly one level up. A derive writes a distinct
    checkpoint of kind `derived_start`, named `start`, under the new run's
    first attempt and lock. It keeps the source
    snapshots and stores the transformed framework state (7.11.6).
    The origin cites both checkpoints. Restore, derive and export can select
    `start` by name or digest in the derived run's store or run export once
    its first attempt owns it.
5. Find the source independently at each level, by run id, in the experiment's
    `runs/`, then in `sources/` with run exports before checkpoint files.
    The candidate MUST hold the cited checkpoint digest. A non-null
    `source_export_root` binds a run export: a candidate holding the run and
    checkpoint under a different root is refused with `source_export_root_mismatch`
    (validity). A null root binds nothing, and a checkpoint file has no run
    export root to compare. A missing source
    ends traversal with partial lineage. A joined trajectory needs the
    missing history and gives import as the fix.

**Locks of restore and derive.** Restore applies its change set to the latest
attempt's lock. Derive applies its change set to the checkpoint's captured lock.
Replan under [S6 6.6](S6-declarations-and-locks.md#66-planning-checks), keeping the
timebase and same-instant seed. A rebind takes scheduling declarations from the
new package's manifest, including `port_kinds`, group timing and
`deterministic`. Resolve the retained data bindings again against the planned
manifest at each attempt ([S9 9.4.9](S9-containment.md#949-component-environments-at-l2)).
Refuse a change set that fails planning before writing the new attempt.
The attempt runs under the changed lock. Once a start records `protect_data`
as true on the run, later starts keep it true.

**Dynamic instance identities.** For minting and addressing, see
[S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances). Persist the
per-group high-water marks as `dynamic_instance_counts`
([S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1)).
Restoring a cut restores its counters. Deriving continues those counters in
the new run while keeping the checkpoint's existing instance ids. A minted id
below the counter with no live instance is retired. Addressing it is refused.

## 7.4 Working stores, run exports and checkpoint files

### 7.4.1 Working store

Attempts, journals, checkpoints, interruptions and recovery happen in a working store. Saving during
a run means publishing checkpoints in the working store. This chapter does not define the physical
layout of a working store.

1. The user chooses the location of every working store explicitly. There is no default location.
    An implementation MUST NOT write run data anywhere else, including its own installation
    directory. Explicitly scoped temporary files that it removes are the only exception.
2. **Working stores are self-contained.** A store derived from another store's checkpoint MUST
    contain the starting checkpoint's complete object closure. The source is recorded only as
    origin (7.3.5), never as a dependency. Deleting any store MUST NOT affect another.
3. Implementations SHOULD copy immutable objects by hard link or reflink
    on the same filesystem.
4. **Reading never writes into a store.** A read MUST give a snapshot of a committed
    prefix, including while a writer is live on the same machine. Reading a stopped
    store while a writer starts can observe the store midway through startup.
    A reader that finds an inconsistent store reports it. The caller repeats the
    command. Readers neither repeat the read automatically nor take the writer's
    run claim. A read MUST NOT create, change or remove store files or repair or
    recover the store. A backend may maintain a derived read-coordination index
    outside the record. Refuse a store requiring recovery with `store_needs_recovery`
    and a fix to open it with a writing command. Cache other derived data outside the store.

5. **The experiment directory.** The project has one reserved entry, `.awere/`.
    It holds all experiment state.

    ```text
    .awere/
      experiment.json
      index.json
      .gitignore
      components/sha256-<hex>/
      schemas/<id>/<major>.<minor>.json
      data/sha256-<hex>/
      runs/<run-id>/
      sources/
      specs/<name>.json
      changes/<name>.json
      tmp/
    ```

    The regular file `.awere/experiment.json` has `format: "awere.experiment"`, integer
    `version: 1`, optional text members `name` and `description`, and optional
    Boolean `protect_data` (effective default `false`). It admits no other
    members. See the [descriptor schema](schema/awere/schemas/experiment-1.0.json) and
    [S11 11.2](S11-command-line.md#112-conventions) for discovery and
    [S11 11.3.3](S11-command-line.md#1133-experiment-setup-and-exchange) for repair.
    See the [refusal reference](../reference/refusal-codes.md#experiment_invalid) for remedies.
    Initialization creates an empty index. Repair adds missing pool directories, index
    and Git ignore file, preserving any existing index or Git ignore entry. The descriptor,
    index, Git ignore file, named specs and named change sets can be tracked. Absent pools
    are empty. A fresh clone can be used immediately. To initialize a real
    `.awere/` directory with no descriptor, take the exclusive experiment hold,
    recover any install journal and create missing pool directories, index and
    Git ignore file while preserving existing entries. Publish the descriptor
    last without replacement. Refuse an existing descriptor, or a link or
    non-directory at `.awere/`, with `experiment_exists`.

    The named document directories hold the original UTF-8 bytes of validated run
    specs and change sets. Their names match `[a-z0-9][a-z0-9_-]{0,63}`, excluding
    `con`, `prn`, `aux`, `nul`, `com1` through `com9` and `lpt1` through `lpt9`.
    The documents may use digest and name selectors, including local version-less
    component names. Component paths, data source paths (with or without a digest),
    and path-form rebinds are refused. These documents add no garbage collection roots.
    Listing and showing take a shared experiment hold. Adding and removing take
    an exclusive hold. Adding publishes one file atomically and equal bytes need
    no replacement. See [S11 11.3](S11-command-line.md#113-commands-and-options).

    Each component pool entry holds exactly the package's files, read-only. Each schema pool
    entry is the canonical read-only document for its id and version. Planning consults
    built-in schemas first and records each resolved digest in the lock ([S6 6.2](S6-declarations-and-locks.md#62-resolution)).
    Installing an identical pooled schema is a no-op. A different document for the same id
    and version is refused with `schema_conflict`. A built-in id is refused with
    `schema_id_builtin`. Pooled schema ids have at least two dot-separated segments and
    contain no slash. The data pool holds content-addressed trees. The sources directory
    holds the read-only starting points of 7.4.2. The owner can write the directories
    of the experiment's store on the host.

    Data installation accepts a writable source directory. Refuse a source that contains
    the staging directory with `data_source_overlap` before staging or copying. Refuse
    sockets, FIFOs and devices with `data_mount_special_file`. Digest the installed copy
    as a canonical list of nodes sorted by path. A file has
    `{path, kind: "file", digest, size, executable}`, a link
    `{path, kind: "link", target}`, and a directory `{path, kind: "directory"}`.
    Only the owner-execute bit (octal 0100) contributes to `executable`. Pool files
    are read-only and directories owner-writable. Verify a reused tree on reinstall
    and before use, refusing a modified tree with `data_modified`. See
    [S9 9.4.9](S9-containment.md#949-component-environments-at-l2) for attempt-time verification.

    The [experiment index](schema/awere/schemas/experiment-index-1.0.json) has
    `format: "awere.experiment-index"`, `version: 1`, `components` and `data`.
    Writers sort object members, indent by two spaces and end the document with
    a newline. Component rows hold the installed `name`, `version`, and package
    `digest` (S2 2.3.1). Rows are unique and sorted by `(name, version)` in Unicode
    code-point string order.
    Data rows, unique
    and sorted by tree `digest`, hold that digest and sorted unique `names`.
    Each data name matches `[a-z][a-z0-9-]*` and belongs to one row. Rows can
    exist while their pool bytes are absent. `remove data NAME` removes
    the name and drops the row when its last name is removed. An unnamed row
    loaded from an export preserves the identity and does not root pool bytes.
    Confirmed GC prunes it when no lock references it.

    A missing index is empty. An invalid index is refused with
    `experiment_index_invalid` when resolving names, installing, removing components or data,
    running `list components` or `list data`, or exporting the experiment.
    Unsupported index versions use the shared version refusal (S0 0.4).
    Restore a known-good index from version control or backup. If merging two versions of
    the file in version control left its component rows out of order, sort them by name,
    then by version, using Unicode code-point string order for both.
    Recorded runs and run exports carry their own evidence.

    Each run directory holds `store/` and the non-built-in schemas cited in its locks under
    `schemas/`. Exports omit transient host material. Each store is independent
    (item 2).

    Outside `.awere/`, the framework reads sources explicitly named in the invocation or by
    path in those inputs. An experiment export uses only content inside `.awere/` and
    explicitly supplied attachments. Output outside `.awere/` requires an explicit destination,
    apart from the per-user stores and caches of [S9 9.4.9](S9-containment.md#949-component-environments-at-l2)
    and the SDK schema cache.

    On a shared local store, participants MUST use `flock` on an open file descriptor
    for the `.awere/` directory itself, using `LOCK_SH` for a shared hold and `LOCK_EX`
    for an exclusive hold. This creates no lock file.
    Experiment CLI readers take a shared hold while reading a run. Planning and
    starting without path imports, listing pools,
    exporting an experiment and dry-run GC hold a shared lock. Repair, removal,
    confirmed GC and updates of named inputs hold an exclusive lock. A start that saves
    its input under a name holds an exclusive lock through publication.

    Install, import and a plan or start that copies packages by path stage the complete
    set under a shared hold. They release the shared hold before taking the exclusive
    hold, recover any journal and revalidate the index and pool dependencies. If those
    dependencies changed they refuse or repeat staging. A refused plan publishes no
    packages. Restore and derive also revalidate the latest attempt, checkpoint and base
    lock under the run store claim. A start retains the experiment hold until the attempt
    lock is committed and its run directory is visible. The starter holds an advisory
    lock on the run directory through startup. A run directory with no run record and
    no held start lock is an abandoned start, including when SQLite exists but its
    store layout has yet to be created. Export and GC treat it as absent, and
    `gc --confirm` removes it. Take the experiment lock before a run store claim.
    Writers sharing the reference run layout MUST hold `flock(LOCK_EX | LOCK_NB)`
    on the open `store/attempt.claim` file for the claim's lifetime. Keep the
    file in place. Closing the descriptor or exiting releases the claim.
    Conflicting reentrant experiment acquisitions on the same thread are refused
    with `experiment_lock_conflict`.

    Staging uses `.awere/tmp/<id>/`. The stage owner holds `flock(LOCK_EX)` on its open
    `live` file for the lifetime of staging. The next exclusive writer removes
    abandoned stages, even without a publication journal. Remove a stage after
    acquiring `flock(LOCK_EX | LOCK_NB)` on its live file. Lock contention means the
    stage is live. Also remove a `stage-*` directory left by an interrupted
    creation before its `live` file existed. An object
    with no index change can be committed by one no-replace rename. A multi-object
    publication or an index update uses `.awere/journal.json`
    ([install journal schema](schema/awere/schemas/install-journal-1.0.json)). The
    journal records `state`, `old_index`, `new_index` and `entries`. The digests are
    SHA-256 of the exact index file bytes. `old_index` is null for an absent index.
    Each unique entry gives a `pool` and a POSIX `path` relative to that pool, in its
    ordinary pool layout. Entries identify exactly the new objects, which were absent
    before publication.

    The writer atomically publishes and syncs the prepared journal and `.awere/`,
    places the entries by no-replace renames, and writes `index.next.json` beside
    `index.json`. It syncs every placed entry, its parent and the next index before
    atomically replacing the journal with the same document in state `committed`.
    The journal replacement commits even when the two index digests are equal. The
    writer syncs the committed journal and `.awere/`, promotes the next index over
    `index.json`, syncs the promoted index and `.awere/`, then removes the journal.

    Readers take one view of the journal and index under the experiment hold.
    The next writer recovers under an exclusive hold.

    | Journal | Visible index | Visible entries | Next writer action |
    |---|---|---|---|
    | Absent | `index.json` | Pool contents | None |
    | `prepared` | `index.json`, matching the old digest or its recorded absence | Pool contents except listed entries | Remove the listed entries and next index. Sync removals before removing the journal. |
    | `committed` | `index.next.json` if present, else `index.json`, matching the new digest | Pool contents, including every listed entry | Promote the verified next index if present, then finish the publication cleanup. |

    If a reader uses the next index, the current index must be absent or
    match the old or new digest. An unreadable or inconsistent journal
    refuses every locking command with `experiment_journal_invalid`.
    The [install vectors](vectors/install-journal-1.json) cover these states
    with changed and unchanged index bytes.

    A durable commit with unfinished cleanup succeeds with `install_cleanup_pending`.
    When the commit's durability is uncertain, the command reports
    `install_outcome_unknown`. Repeating the same install recovers first and reports
    the resulting install state. `awere gc --reconcile-journal` can roll back a
    structurally valid prepared journal while retaining the current index. It can
    finish a structurally valid committed journal only if an index file matches the
    new digest. Missing pool objects remain absent in the reconciled index. If
    neither index matches, or the next index would replace an unrelated current
    index, it refuses and names the file to restore from version control or backup.

6. **Object identity.** References and transfer use the digest of the whole
    object. A local page layout does not enter a portable reference. The
    maximum object size is 512 GiB.

### 7.4.2 Immutability and loading

1. A run export or checkpoint file MUST NOT be modified after it is written.
2. Loading MUST mount a run export or checkpoint file read-only. It SHOULD NOT copy it.
3. Restoring or deriving from a loaded checkpoint MUST write the new attempt or run into a working
    store, never into the run export.
4. A reader MUST verify each object it uses against its digest before use.

5. **Import.** External content enters an experiment directory only through
    an explicit import, and AWERE never reads other directories on its own.

    - A run export or a checkpoint file is imported into `.awere/sources/`, kept as it is: read-only,
        loaded without copying, still encrypted if it was. It is named `<run-id>.awere-run`, or
        `<run-id>.sha256-<hex of the checkpoint digest>.awere-ckpt` for a checkpoint file. An encrypted
        file needs its key to be verified and to read its run id. The run id is validated against
        the run-id form (7.3.2 item 4) before use, with `run_id_invalid` (validity) on failure.
    - The same file again is no change. A run id that `.awere/runs/` holds is refused (`run_exists`).
        `.awere/sources/` holds, per run id, one full export or one or more checkpoint files with distinct
        checkpoints; any other import of a run id that `.awere/sources/` holds is refused
        (`source_conflict`, fix: review `awere remove source RUN` and confirm removal before importing the replacement), whatever the file
        names are: another export of the run, a plain or an encrypted variant of one, a full export
        beside checkpoint files, or a checkpoint file beside a full export that does not carry that
        checkpoint. A checkpoint file of a run whose full export is imported and carries that
        checkpoint adds nothing; lineage prefers the full export (7.3.5 item 5).
    - An import never replaces a file of `.awere/sources/`, and concurrent imports of one run id are
        checked against each other by the rules above. An import that the directory cannot publish
        is refused with `source_publish_failed` (engineering), naming the directory and the operating
        system's reason; the fix is a writable file system that supports the publication, then the
        import again. The verified staged file is published by a no-replace rename under
        the exclusive experiment hold (7.4.1).
    - A component package is installed into the component pool (`awere install`, [S6 6.2](S6-declarations-and-locks.md#62-resolution) item 6), and a
        packed release installs its component packages and schema documents together. `awere import`
        takes run exports and checkpoint files.

6. **Use of imported runs.** Imported runs are never continued: a restore appends nothing to
    them. They are rerun ([S11 11.3](S11-command-line.md#113-commands-and-options)) or derived from, and deriving needs the source's packages in
    the pool; otherwise it is refused, naming the missing digests.
7. **Read-only directories route through export and import.** A run of another directory is used by
    exporting it there and importing the export here.


A source file whose name disagrees with its recorded identity is refused with
`source_renamed` (validity). Loading an experiment export checks source names
too (7.4.9). Import of an experiment export is refused with
`experiment_export_needs_init`.

### 7.4.3 Export

Export is explicit. A run export carries one complete run, including when that
run is a derive. A checkpoint file carries one selected checkpoint. An
experiment export carries the experiment directory. Implementations MUST NOT
offer exports of a range of a run's history.

### 7.4.4 Run export

[S7A 7A.1–2](S7A-export-formats.md#7a1-rules-of-all-containers) defines the
container. [S7B 7B.9.1](S7B-record-formats.md#7b91-cross-record-checks-on-a-run-export)
defines consistency checks across its records.

1. A run export holds one run.
2. A complete run includes all attempts as recorded, whether or not they
    reached a terminal state. Export a single committed prefix of the store.
3. Include the run and attempt records, their locks, the origin if derived,
    and each attempt's journal as recorded.
4. Views are optional and outside the owned closure, completeness and counts.
    The default omits them ([S8 8.4](S8-observation.md#84-exports)).
5. Include every published checkpoint and every starting checkpoint owned
    by the run and attempt records, with their owned closures.
6. Each publication record establishes the checkpoint's provenance: run,
    attempt, cut and publication sequence. Opening a checkpoint by name or
    digest verifies the document digest.
7. For a derived run, embed both its owned source checkpoint and its owned
    starting checkpoint. The source run export remains an external citation
    when its root is known. See 7.4.6 for missing source history.
8. The export records effective `protect_data` from the run record and the
    exporting project's current setting ([S7A 7A.6](S7A-export-formats.md#7a6-protection-and-tags)).
9. Protected data or a stored host log requires sealing by default and
    disallows public-hub upload by default. Protection covers the whole
    export, including views.
10. Explicit weaker protection or public upload settings carry the warnings
    and tags of [S7A 7A.6](S7A-export-formats.md#7a6-protection-and-tags).
11. **Schemas.** Apply the [inventory rules of S7A 7A.2](S7A-export-formats.md#schema-members).
    Import and load keep the run's own copies and add nothing to the
    experiment schema pool (7.4.1).

**Owned closure.** Follow declared role fields of records and owned documents.
The derived closure MUST equal the embedded object table, including each
object's sorted, unique list of owning roles. Validate owned checkpoint documents
and framework states before following their roles. Follow
`object_pointers` beside committed and refused output values and the
`pending`, `held` and `feed` values of framework state
([S5 5.7.2](S5-host-protocol.md#572-advance-and-advanced)). A
`run.evidence` record owns its document and the references at its pointers
(7.5.1). An `awere.snapshot` owns its entry objects. Checkpoint directories and
network lists own their contents under roles `directory_tree` and
`replay_list` (7.11.1). A `run.network` record owns full object references
at `request.body` and `response.body` under roles `network_request` and
`network_response`, respectively. A quoted reference or a value kept only
as a digest owns nothing.

[S7A 7A.2](S7A-export-formats.md#run-export-summaries) defines the export summaries.

**Sealing.** See [S7A 7A.5–6](S7A-export-formats.md#7a5-sealed-export-aweresealed-export-1)
for the envelope, key custody and protection.

### 7.4.5 Checkpoint file

1. A checkpoint file holds one checkpoint and its owned closure, its lock,
    its origin if derived and the run export root if extracted from an export.
    A file taken from a working store cites no extraction root. The origin
    can still cite the run export its source checkpoint came from.
2. A checkpoint file claims no history.
3. It has its own identifier and version ([S7A 7A.3](S7A-export-formats.md#7a3-checkpoint-file-awerecheckpoint-file-1)).
4. Include the non-built-in schemas named by the captured lock, with the
    same writer and reader checks as in 7.4.4 rule 11. Use the source run's
    schema copies.
5. The checkpoint file records the OR of the extracting project's current
    `protect_data` setting and the source's effective protection, from the
    run record for a working store or from the manifest for a run export
    ([S7A 7A.6](S7A-export-formats.md#7a6-protection-and-tags)).

### 7.4.6 Provenance

Verify cited provenance when the source becomes available (7.3.5).
Report absent source history as unavailable. Reading or restoring the
checkpoint uses its owned closure and requires no source journal.

### 7.4.7 Starting an attempt

A fresh start folds from the lock and initialization
([S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1)).
Restored and derived starts fold from their recorded checkpoint. Restore and
derive require the author snapshots specified in 7.11.3. Catch-up follows
[S10 10.6](S10-run-control.md#106-catch-up-after-a-failure).

### 7.4.8 Retention

1. Recorded data MUST NOT be deleted automatically. Published checkpoints
    remain owned by their journal records.
2. Store collection keeps all objects reachable through the role closure
    (7.4.4). A quoted reference keeps nothing alive. Refuse collection if
    an owning table or record type is unknown or an owned checkpoint
    document or framework state fails validation.
3. Without confirmation, garbage collection is a read-only preview of the
    objects and bytes it would remove. Confirmation may be supplied on the
    first invocation. For experiment collection, recompute reachability
    under the exclusive experiment hold. Take each run's attempt claim before
    recomputing reachability and sweeping that store. Keep a busy run and
    report `attempt_running` at the store boundary.
4. Experiment pool collection roots component and data entries through the
    held index view and every attempt's lock in every run or imported source.
    Locks root instance, dynamic-group and network packages, and bound data.
    Confirmed collection prunes data rows with no names or lock references.
    An unreadable index, source or run keeps the pools and reports why.
    Collection leaves the schema pool intact.
5. Run, source and view removal are explicit operations
    ([S11 11.3](S11-command-line.md#113-commands-and-options)). Removal of
    views does not collect objects. Resolve all requested entries and check
    dependencies before deleting. A surviving derive or rerun keeps its
    referenced run id. Saved specs and change sets keep the component
    selectors they resolve, and saved specs keep the data names or digests
    they bind. Attempt locks of runs and sources keep bound trees and prevent
    deleting their package bytes. A package name may be removed if another
    installed name keeps those bytes and no saved document needs the removed
    name. Installed packages and attempt locks keep the pooled schemas they use.
6. Pool collection and explicit removal durably hide shared entries before
    deleting their bytes. The next exclusive writer cleans up collection leftovers.
    Index changes use the publication protocol in 7.4.1.

### 7.4.9 Experiment export

The experiment export carries an experiment directory in the format of
[S7A 7A.4](S7A-export-formats.md#7a4-experiment-export-awereexperiment-export).

1. An experiment export holds:

    - the experiment descriptor (`.awere/experiment.json`: name, description and optional `protect_data`);
    - the runs listed once under the shared experiment hold, including a run only after
        its first attempt lock commits. Stage each run export (7.4.4) from one committed store
        prefix, including just the attempts committed in that prefix. Until then, a
        readable live starter contributes its recorded protection. A live starter
        with an unreadable record, a store needing recovery, or an unreadable
        source requires protection for the outer export. Views are omitted
        ([S8 8.4](S8-observation.md#84-exports));
    - every package in the component pool, with all files of its distribution
        so readers can recompute its package digest ([S2 2.3](S2-component-model.md#23-declarations))
    - the schema pool: every document, as `schemas/<id>/<major>.<minor>.json`;
    - `sources/`: the imported run exports and checkpoint files, byte for byte, still encrypted
        if they were;
    - the dependency inventory of S7A 7A.4, with any eligible trees requested by
        `--data` or `--complete`, and the named run specs and change sets as bytes;
    - the **attachments**: files that the exporter chose to carry (run specs, notes, analyses).
        The user's other files in the directory are not exported unless attached.

2. **The attachments area is never unpacked.** An implementation MUST NOT extract, interpret,
    index or execute an attachment, and loading MUST NOT write one into the new directory. An
    attachment is stored and verified as bytes, and it is read out by the user with an ordinary
    run export tool. A path is a relative path of regular files; links and special files are refused.
3. **Loading creates a new experiment directory** and never executes code. The directory gets the
    descriptor, the component pool (each package placed as the pool places a package: verified
    against its digest and read-only), the schema pool (each document checked to be the id and
    version its member path names), imported sources and each local run under `.awere/`: the
    records of the run export are written into a new working store, so the run can be read,
    restored, derived from, rerun and exported again. A load MUST reproduce each run as
    recorded: its records with their revisions, sequences and wall-clock times, and its objects,
    so that an unsealed re-export preserves member content and content root when
    export options, project protection and effective protection are unchanged. Re-sealing produces a new content root, as specified by
    [S7A 7A.4](S7A-export-formats.md). The target directory MUST NOT exist or
    MUST be empty, and MUST NOT be a link. The loader uses a private staging directory
    beside the project, checks the target is still empty, syncs the staged contents,
    publishes only `.awere/` by a single no-replace rename and syncs its parent directory.
    Fresh `init` uses the same durable publication boundary. On refusal the loader
    removes its staging directory and any empty project directory it created.
4. **Verification.** A reader MUST verify before it writes anything: the manifest against its
    content root, every member against its digest and size, the member set against the manifest
    (no member the manifest omits), every package against its package digest, and each run
    export as a run export (7.4.2 item 4). A run export that does not carry the content
    root the manifest lists for it is refused. Every file of `sources/` is verified as `import`
    verifies it (7.4.2). The name MUST contain the
    run id and, for a checkpoint file, the checkpoint digest read from the source content
    ([S7A 7A.4](S7A-export-formats.md#7a4-experiment-export-awereexperiment-export)).
    `--key` opens sealed runs.
    `--source-key` opens sealed sources and defaults to `--key`. A member with no
    usable key is refused as `export_key_missing`, naming the member. "Before it writes anything" means before it places
    anything in the published `.awere/`: run exports and sources are copied to the private
    staging area, where all of them are verified, and the pool, the sources and the runs are placed only
    after every one has verified. A damaged run export or source is reported by its member
    (`runs/<run-id>.awere-run of <export>`) as `experiment_export_unreadable`, a validity refusal.
5. **Protection.** Each run export is protected as a run export is (7.4.4 rules 8-10): a key
    encrypts it, and a run that needs protection is refused without a key or an accepted
    unprotected export. The container, the component packages, the sources and the attachments
    are not encrypted by the export key: a package is code, a source keeps the protection it had,
    and an attachment is the exporter's choice.
6. An experiment export is not a run export: `import` refuses it and names the load.

7. Load materializes carried trees from their verified node documents and blobs
    and checks their digests again. It writes the index from the listed component
    and data rows, including identities with absent bytes, and stores named docs
    at their original names.

## 7.5 History

The journal is the ordered history of an attempt. Views are a separate display
record (7.5.3). Evaluators read exported evidence under
[S8 8.5](S8-observation.md#85-viewers-and-evaluators).

### 7.5.1 Journal

1. Each attempt has one append-only journal stream when it records a start.
    Records of one operation are appended as a transaction.
2. Causal records carry decisions and inputs. Consequences are compared with
    what the fold computes.
    See [S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements)
    for output-capture records.
3. Evidence is non-causal and names its source. Readers MUST distinguish
    framework observations from component-reported claims.
4. The fold leaves evidence out of framework state (7.8.1).
5. Large causal and evidence payloads are objects referenced by digest.
    Write `run.evidence` before its receipt under S5 5.7.3. It records
    the source, execution, sequence and `caught_up` status. A failure's
    `failed_execution` identifies that execution's evidence
    ([S2 2.8](S2-component-model.md#28-evidence)). The record owns its
    document under role `evidence` and through that document it owns the
    objects named by the pointers in the record. A reader follows those
    pointers into the document.
6. Network records follow [S9 9.10.3](S9-containment.md#9103-the-record-runnetwork)
    and the ordering rules of 7.7.1.
7. Use the [journal chain, sequence and digest rules of S7B 7B.2](S7B-record-formats.md#7b2-the-chain-awerejournal-chain-1).
8. Use the kind and semantics of each record in
    [S7B 7B.1](S7B-record-formats.md#7b1-common-forms-and-registry). The
    control record `run.recording_selected` updates the
    [recording cursor](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1).
9. Apply the [journal reader checks of S7B 7B.2](S7B-record-formats.md#7b2-the-chain-awerejournal-chain-1).

### 7.5.3 Views

Views never affect scheduling, commits, replay or checkpoints. See
[S8 8.2](S8-observation.md#82-views) for storage, losses and read behavior,
and [S8 8.4](S8-observation.md#84-exports) and the [view inventory](S7A-export-formats.md#views)
for export and verification.

## 7.6 Recording

### 7.6.1 Recording levels

1. The lock MUST state the recording level explicitly. The default is **full**: the journal keeps
    every message with its payload.
2. **Digest recording** keeps message order and payload digests, without payloads. The routing of
    an output, its `port` and its `receiver`, stays in clear, because the fold needs it. It is
    NOT RECOMMENDED: what a participant saw cannot be known afterwards.
3. There is no level that records nothing. History is always kept.
4. An implementation MUST NOT change the recording level, or warn, based on payload size or rate.
    The experimenter sets the level for the scenario.
5. AWERE's own auxiliary disk use MUST NOT grow except through what is recorded.
6. A payload recorded only as a digest cannot serve as recorded input (7.8.4, 7.12). Verification
    (7.8.4) remains possible.
7. **Network bodies** follow the level. At `digest`, a `run.network` record keeps the digests of
    its request and response and not their bytes, so its exchanges cannot serve a catch-up, a
    retry, a recorded route or a network recording (7.12.3, 7.12.5). The replay lists of a
    checkpoint (7.11.1 item 5) are stored exactly at every level, as pending messages are.


Committed and refused dynamic-instance requests and replies keep their
full values at either level. At `digest` an ordinary output carries
`value_digest` and retains its `object_pointers`. The digest owns no object
([S7B 7B.3](S7B-record-formats.md#7b3-causal-records)).

### 7.6.2 Recording fidelity

A 0.9 writer records exact delivered values in full recording and emits an
empty fidelity map. Readers interpret the map under
[S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document).
Checkpoints keep pending values exactly at either recording level, including
the objects named by their pointers. Framework compression MUST be lossless
and digests identify the logical content.

## 7.7 Durability

The lock declares one durability mode. The default is consistent
prefix, and strict is available.

| Mode | Rule | Lost after a crash |
|---|---|---|
| `consistent_prefix` (default) | Each commit's record MUST be handed to the operating system before its outputs are delivered, without waiting for it to reach the disk. Records reach the disk in batches, at the latest after `max_commits` commits or `max_delay`, whichever comes first. | Component or framework crash: nothing. Machine crash (power, kernel, storage): at most the commits of the current batch. The journal MUST remain a gap-free prefix. |
| `strict` | Each commit's record MUST be on disk before any of the commit's outputs is delivered. Implementations SHOULD group commits that are ready together into one disk flush (group commit) without delaying any commit. | Nothing whose outputs were delivered. |

1. The default window is `max_commits = 64`, `max_delay = 1 s`. Count
    metadata-only commits and measure the delay from the oldest unflushed commit.
2. Under both modes, recovery after a crash starts from the last checkpoint (7.13.4, 7.13.5).
3. A published checkpoint MUST be durable, together with its closure, before it is visible as
    published. Failure records (7.13), external-operation intents and transitions, and run-closing
    records are flushed at once under both modes.
4. External effects follow [S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain).
5. Version 1 uses the default window for consistent prefix. It carries no
    window tag.
6. Network records follow 7.7.1.


A restore or derive may change the mode. In either mode, a durable
record MUST have durable objects for its owned references. A process
crash can lose staged, unreferenced objects. Flush attempt start,
initialization, stop, run end, failure, retry, hold, hold expiry,
checkpoint publication and attempt end immediately in either mode.

### 7.7.1 Network records and the fence

The framework is the only journal writer; the mediator's
processes send it the records of the exchanges they carry ([S9 9.6.3](S9-containment.md#963-the-mediator)).

1. **Intent before dispatch.** A live request to a `real` route has an `intent` record. In the
    records: every settlement whose request the mediator sent upstream has an `intent` before it
    with the same `network` number. Such a settlement has an `outcome` other than `denied`, a
    `source_mode` `live` (including a cache fallback), and a
    route whose target is not a network package; a `mediator_lost` settlement without an intent requires prior
    segments of the same package-target request. A denial, a reply served from a recording, a recorded route or a replay list, and a
    package-target exchange have none. A package's own live request to `real`
    requires intent. The
    mediator sends nothing and resolves nothing until the framework acknowledges that the record is
    on disk. Rule 3 of 7.7 flushes intents under both modes, so [S9 9.10.4](S9-containment.md#9104-durability-of-live-requests) holds under
    `consistent_prefix` too.
2. **Settlement before release.** Each request has one `settled` record, with the sanitised
    response. For a live request to a `real` route it is flushed at once, as an external-operation
    transition (rule 3 of 7.7). Other settlements follow the ordinary commit rule.
    Release the final reply after settlement. For a live streamed reply
    ([S9 §9.6.8](S9-containment.md#968-what-the-mediator-does-with-a-request)),
    journal each segment before releasing it. For exchanges with an intent,
    sync the segment bytes immediately before journaling and flush the record
    before release. Otherwise apply ordinary journal durability. A framework
    crash can leave a published segment digest without its body bytes.
3. **Execution fence.** Open network admission for a routed execution before
    dispatching its batch. An execution ends by `advanced`, `failed`, a watchdog
    timeout, a lost host, a protocol violation, a stop or an abort. On each, the framework stops d
    where it applies ([S4 4.8](S4-time-and-scheduling.md#48-measured-components))
    and closes admission and drains the execution before committing, recording
    a failure, retrying, catching up, holding or capturing. The records of an
    execution precede its commit.
4. **Drain.** Once admission closes, the mediator admits no new request of that execution
    (`outside_execution`). Every exchange still open runs to its settlement, bounded by its route's
    `timeout`, before the drain completes. Expiry of the drain deadline fails
    the fence as mediator loss (item 5). A partial list of settlements cannot authorise a commit.
    The framework computes the charge from the
    settled records ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)). An exchange whose client has gone settles as `not_delivered`; one
    that reaches `timeout` is closed upstream and settles as `timeout`, unresolved ([S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain)). A
    request still open at `advanced` is the component's R1 fault ([S4 4.5.1](S4-time-and-scheduling.md#451-rules-on-components)) and no failure: its
    client connection is closed, it settles as `not_delivered`, its measured interval ends at
    `end`, and it is counted in `network_outside_execution`.
5. **A lost mediator or framework.** If any mediator process is lost, the framework writes one
    `settled` record, `mediator_lost`, unresolved, for every open intent and every open stream, once per
    network number. For a stream it stores the released bytes, their count, segment offsets
    and response head. A package stream has no intent and may lack request details. The
    framework records these settlements before the failure ([S10 10.3](S10-run-control.md#103-holds)). If the framework dies, the mediator sees its control channel close and exits,
    closing what is open; the journal then holds an intent without a settlement, which recovery
    reads the same way ([S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain)).

So no execution ends with a network operation pending, and every checkpoint lies after the fence
of every execution before it: a component's intent can precede a checkpoint only with its
settlement. A network package's own request belongs to no execution and may be open at a cut
([S9 9.6.9](S9-containment.md#969-network-packages)).

## 7.8 The transition function and replay

### 7.8.1 `apply`

```text
apply(framework state, record) → framework state
```

1. The framework's causal state MUST change only through `apply`.
2. `apply` is pure: it MUST NOT read a clock, perform I/O, call a component or access the network.
    Equal inputs give equal outputs.
3. `apply` covers framework state only. Component-internal state is covered by component snapshots
    and checkpoints.
4. For an evidence record, `apply` returns the state unchanged.
5. The framework state keeps only what later records need, so its size MUST NOT grow with the
    number of records: an item leaves it when it is consumed, an external or dynamic-instance operation
    when it settles (committed or failed), and an execution's disposition is not kept after its
    commit. Settled history stays in the journal and the history index, where inspection, source
    modes and evaluation read it. A state is bounded by what is open (pending items, unsettled
    operations, commands and control intents awaiting their outcome), by the live dynamic
    instances, and by the run's configuration. A removed dynamic instance leaves the state; the instance
    counter (7.3.5) is the high-water mark of archived identities, so the state keeps neither
    retired dynamic-instance records nor identity tombstones. Retired dynamic-instance history stays in the journal
    and the history index.
6. **Settling.** After every causal operation `apply` decides message limits below
    the frontier ([S4 4.12.4](S4-time-and-scheduling.md#4124-message-limits)) and forgets outputs no later instance can receive (the feed rule of [S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1) rule 6).
    Dynamic instances are removed and parked outputs released only at a
    `run.framework_event` of kind `settle` that names the `removed` instances and
    `released` input ids ([S7B 7B.3](S7B-record-formats.md#7b3-causal-records)). The live scheduler chooses those decisions using
    [S4 4.6](S4-time-and-scheduling.md#46-safe-time); replay applies the recorded lists without recomputing safe times or
    emission bounds. Released inputs are placed or dropped from the sender's
    committed removal position. Limits remain computed from the frontier, which
    needs only the framework position and start terms. The automatic part is a
    function of state and the operation's `elapsed` map and is idempotent.
    Start records check a state already settled at construction. A record without
    `elapsed`, including a refusal, uses an empty map on both paths ([S7B 7B.3](S7B-record-formats.md#7b3-causal-records)).
    The controller publishes measured-call progress in calls, commits and framework
    events.


Retire a removed instance's state once its parked outputs and message-limit
decisions settle. Drop later inputs addressed to it as `receiver_removed`.
The journal retains any earlier end of the instance.

### 7.8.2 Requirements on records

1. A causal record MUST carry everything `apply` needs, so that replay never re-decides. In
    particular it carries the decisions of the scheduler: which participant executed, at what time,
    which inputs it consumed in which order, which outputs it produced, and each execution's advance
    bound (S4).
2. A record MUST NOT require information that exists only in the live scheduler, a component, or the
    wall clock at replay time.
3. A member marked **checked** in S7B MUST be computed and compared; `apply` MUST refuse
    the record when it differs, except for `charge`, which replay verification checks
    against evidence records outside the fold (7.8.4). Members retained as facts are identified there.
    Full replay checks the Result digest; digest replay retains it as a fact because the
    full values are unavailable. The fold also compares call time, added instance ids,
    checkpoint-event cuts and the descriptive members of an instance initialization.

### 7.8.3 Live path

```text
loop:
  1. decide      the scheduler chooses what executes next      nondeterministic (clock, idleness)
  2. execute     the component runs                            nondeterministic (e.g. an LLM)
  3. record      build record r from the result                from here on: deterministic
  4. journal     write r (durability mode, 7.7)
  5. state ← apply(state, r)
  6. deliver     outputs go to their recipients
```

Under `consistent_prefix`, step 6 MAY precede the durable write of step 4.

### 7.8.4 Replay

Replay folds records through `apply`: `state ← apply(state, r)` for each journal record `r` in
order, starting from a fresh initial state ([S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1)) or from a checkpoint's framework state. The
fold also takes the attempt record's scheduling spec (`awere.schedule-spec`, [S7B 7B.8](S7B-record-formats.md#7b8-the-scheduling-spec-awereschedule-spec-1)), which is
a function of the attempt's lock ([S7B 7B.8.1](S7B-record-formats.md#7b81-the-spec-as-a-function-of-the-lock)). Replay and run-export verification recompute it
from the recorded lock and refuse an attempt whose recorded spec differs.
Replay takes the recorded scheduler choices and MUST NOT contact a live external service;
no mediator runs. It repeats pure scheduling operations, including settling and the reference
fold's call-legality checks; it does not make new live choices. (A rerun that
uses routes `live` is a new run, not replay; 7.12.)

- **Verification** folds a journal prefix and compares the result with the framework state of a
    checkpoint at the same cut. The two MUST be equal ([S1 §1.3](S1-data-model.md#13-equality)). No component runs.

    Verification also checks, for every attempt:

    Catch-up repeats committed executions under their original ids (7.12.5).
    For charge and fence verification, settlements whose `source` is an instance
    between its `run.caught_up` phase `started` and its next `finished`, `failed`
    or `diverged` record are catch-up evidence, not the original call's settlements.
    Other instances' settlements remain subject to both checks during that interval.

    1. **Charge.** At each `run.committed`, the charge recomputed from the settlements
        of its execution ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge) item 7) equals the record's. Before the arithmetic, each
        settlement's `charge` MUST have the form its route and outcome give ([S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements)
        "Charge forms"); a settlement whose form disagrees fails this check, so a missing or
        relabelled charge cannot pass as an exchange that costs nothing.
    2. **Fence.** No `settled` record names an execution after that execution's commit
        (7.7.1 item 3), including a settlement that contributes no charge.
    3. **Published bound.** For each causal record whose `elapsed` holds w for an
        instance, that instance is measured and has a call in flight just before the
        record's own operation ([S7B 7B.3](S7B-record-formats.md#7b3-causal-records) `elapsed`: before a `run.called` makes its call,
        before a `run.committed` ends its call), and the commit
        of that call has `measured_duration` ≥ w. Publications during a failed
        execution also bound the d of its eventual retry's commit.
    4. **Retry order.** A `run.retried` record follows the `run.failed` record it names
        (7.13.2); the failure's `position.failed_execution` equals its `failed` member.
    5. **Removal.** No input with effective position before a live instance's removal
        position arrives after the `settle` record that removed it. Verification reads
        the recorded trajectory and removal requests; it does not recompute safe times.
        An already ended instance has no live safe-time node and can be retired
        immediately ([S4 4.6.3](S4-time-and-scheduling.md#463-dynamic-instance-terms)); its earlier end already prevents further delivery.
        Dropping a pending or held input at retirement is not a new arrival: the
        input was already in the instance's state before the settle.
    6. **Busy placement.** Let j be an instance, τ_j its τ after its last committed call,
        and b the batch position of that call. An input of j whose effective position e lies
        before τ_j takes effect at τ_j ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge) item 6, 4.8 item 5) only when that call was
        busy, that is measured (its commit has a non-null `measured_duration`) or charged (its
        commit has a `charge`), and b < e: the input falls inside the busy interval of that
        call. e is the position at which the input takes effect at j without the busy rule:
        e_j of its output position ([S4 4.6.1](S4-time-and-scheduling.md#461-definition)), or for a held input its release position
        ([S4 4.5.2](S4-time-and-scheduling.md#452-when-a-component-is-called) item 3). The rule covers an input pending at j when the busy call commits
        and an input delivered to j after that commit and before j's next call. Any other
        input with e before τ_j is early, after a busy call too when e is at or before b:
        safe time excludes it ([S4 4.6.4](S4-time-and-scheduling.md#464-guarantee)), and verification refuses the journal at the record
        that delivers it, or at the commit for an input pending then. Verification reads the
        recorded trajectory and does not compute safe times. An input with e at or after
        τ_j is not moved. The rule concerns inputs placed at j; an input that is dropped
        instead (`run.dropped`, for example `before_activation` or `receiver_removed`) is not
        placed. A busy call whose result ends j moves nothing: its pending inputs are dropped
        as `receiver_ended` at their own effective positions ([S4 4.8](S4-time-and-scheduling.md#48-measured-components) item 5), in the combined
        order of pending and held inputs ([S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1) rule 4). An instance without a committed
        call with a batch has no busy interval.

        **The last call across a start.** In an attempt that starts from a checkpoint, j's last
        committed call before its first call in the attempt is in an earlier journal: for a
        restored attempt, the attempt the start continues ([S7 7.3.3](#733-attempt) item 4), in the same
        export; for a derived run, the source run, up to the source checkpoint's cut. The
        framework state does not record it. When a restore selects the derived
        run's own start checkpoint by digest, use the same available last-call
        facts as at the original derived start. Verify the start under
        [S7B 7B.9.1](S7B-record-formats.md#7b91-cross-record-checks-on-a-run-export).
        If the earlier journal is unavailable, report that item 6 could not
        check these inputs before j's first call. They do not cause a refusal.
        Vectors: `busy-call-moves-a-late-input` (`fold-1-1.json`) and
        `busy-call-with-an-input-at-its-batch` (`fold-1-3.json`).

    A journal that fails a check is refused as one whose record differs from the fold
    (`history_unreadable` in the reference reader). The diagnostic names the call and
    the recorded and recomputed values, or the conflicting publication or order.

### 7.8.5 Test vectors

The normative [S7B 7B.6 vectors](S7B-record-formats.md#7b6-vectors) give the
inputs to the fold and the expected state and digest, or the expected refusal.
A conforming implementation reproduces them ([S0 0.7](S0-versioning.md#07-conformance)).
An implementation SHOULD also test that each published checkpoint's
framework state equals the fold of its journal prefix.

## 7.9 Reproducibility layers

| Layer | Question | Requires |
|---|---|---|
| ① Replay | Can what happened be reconstructed exactly from the record? | Records carry all decisions and times, and replay only applies `apply` (7.8). Holds in every timing mode. |
| ② Re-execution | Does a new run with the same lock give the same trajectory, on any machine? | Logical time (S4) and deterministic components. |
| ③ Continuation | Does checkpoint, restore and continue equal running without interruption? | Logical time. Under wall-clock time, checkpoint pauses change timing. |

1. A run's records show which hypotheses hold for it. A reader computes them; no record states
    them. Each hypothesis gets one status:

    - a **computed** hypothesis (`logical_time`, `recorded_inputs`, `route_limits_not_reached`,
        `ordered_replies`, `no_side_doors`) `holds` or `fails`;
    - a **declared** one (`deterministic_components`, `complete_snapshots`, rule 5) is `claimed`
        when the declaration is recorded and nothing contradicts it, `fails` when a record
        contradicts it or a declaration is missing, and `not_recorded` when the records cannot hold
        the declaration;
    - `lock_as_planned`, partly computed, is `partly_checked` when the parts that the records
        allow are compared and agree (the scheduling spec against its lock, [S7B 7B.8.1](S7B-record-formats.md#7b81-the-spec-as-a-function-of-the-lock)), and `fails`
        when one differs; the rest of it is planning, which a reader does not repeat.
        Route sources are selected per attempt and are part of the attempt's lock (7.12.3).

    A layer is **claimable** when none of the hypotheses it needs `fails` or is `not_recorded`.
    The claim then rests on those hypotheses, as a proof rests on its axioms: a report of the
    claim lists each of them with its status (`holds`, `claimed` or `partly_checked`) and the
    records that show it, and lists the hypotheses that keep a layer from being claimed.

2. The hypotheses:

    | Hypothesis | Holds when | Shown by (record members read) | Needed by |
    |---|---|---|---|
    | `logical_time` | the clock is `logical`, and no instance and no route has a `measured` duration source | lock `clock.kind`, `instances.*.duration_source.kind`, `dynamic_instances[].duration_source.kind` and `network.routes.*.duration_source.kind` ([S6B B.1](S6B-lock-format.md#b1-identity)–B.2) | ②, ③ |
    | `deterministic_components` | every instance's and every dynamic group's manifest declares `deterministic`; no catch-up diverged; no request was made outside an execution | lock `instances.*.deterministic` and `dynamic_instances[].deterministic` (written only when true; [S6B B.2](S6B-lock-format.md#b2-members)), the manifest's `deterministic` ([S2 2.3](S2-component-model.md#23-declarations)) as planning recorded it; `run.caught_up.phase` = `diverged` and `instance`; `run.network.phase` = `settled`, `source`, `code` = `outside_execution` or `open_at_advanced` contradict the claim ([S7B 7B.1](S7B-record-formats.md#7b1-common-forms-and-registry), 7B.4; [S9 9.10.3](S9-containment.md#9103-the-record-runnetwork)) | ②, ③ |
    | `complete_snapshots` | every snapshot, restored, behaves as the captured state did | checkpoint `components.*.capture`, `snapshot` and `directories` show what was captured (7.11.1). Evaluate the checkpoints that start an attempt (`restored`) or a derive (the origin's source checkpoint). When there are no starting checkpoints, evaluate every checkpoint published by the run, identified by `run.checkpoint_published.checkpoint` ([S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements)). The claim `fails` when any checkpoint evaluated has capture `none` for an instance. Otherwise it is `claimed`. With no starting or published checkpoints the claim is vacuous, and the report says there are no checkpoints | ③ |
    | `recorded_inputs` | the journal prefix has no live intent and every settlement has `source_mode` `recorded` or `cached` | `run.network.phase` (`intent` or `settled`) and `source_mode` ([S9 9.10.3](S9-containment.md#9103-the-record-runnetwork)) | ②, ③ |
    | `route_limits_not_reached` | no request was denied with `route_limit` | `run.network.phase` = `settled`, `code` ([S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements); [S9 9.6.2](S9-containment.md#962-routes) item 7) | ③ |
    | `ordered_replies` | no two served entries of one ordered list and source execution overlap, have equal request content and have different replies | `run.network.phase` = `settled`, `recording_entry`, `execution`, `source_execution`, `order_interval`, request content after `match_ignore`, and the reply (7.12.3) | ②, ③ |
    | `no_side_doors` | no instance ran at level `debug`; no data mount is a host path; no credential was passed as `insecure_plaintext`; no package's code changed during an attempt | `run.attempt_started.containment.instances.*.level` ([S7B 7B.3](S7B-record-formats.md#7b3-causal-records); [S9 9.16.2](S9-containment.md#9162-effective-containment-record)): a level `debug` is the side door, and the run tag "developer debug mode — no containment" is not read, since it repeats that fact and a derived run inherits it from its source; lock instance and dynamic-group `data_bindings.*.path` ([S6B B.2](S6B-lock-format.md#b2-members)); run record `tags` `insecure_plaintext` and `code changed during a run`, and `notices` (`code: bundle_modified`, `attempt`, `package_digest`, `paths`; [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)) | ②, ③ |
    | `lock_as_planned` | the scheduling spec of each attempt is that of its lock, and a derived run's lock is planned from its source's lock, the change set and the attempt's route sources | run record `lock` and `origin` (`source_lock_digest`, `change_set`); attempt record `lock` and `spec`, and `run.attempt_started.lock_digest` (7.3.5, 7.11.6; [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)). Readers compute the scheduling spec as a function of the lock ([S7B 7B.8.1](S7B-record-formats.md#7b81-the-spec-as-a-function-of-the-lock)). Checking how a derived lock was planned requires the source lock, packages and manifests (S6) | ①, ②, ③ |


    Layer ① needs only `lock_as_planned`. For it to reproduce message
    payloads exactly, the stream must retain the delivered bytes with
    `exact` or `delivered_as_recorded` fidelity
    ([S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)).

3. The table is closed. A feature that makes a trajectory depend on anything else adds a row
    (7.10 rule 5).
4. A hypothesis is evaluated over every attempt of the run, superseded ones included: a live
    request of a superseded continuation changed the outside as much as any other.
5. `deterministic_components` and `complete_snapshots` are claims of authors. The records can
    contradict them and cannot prove them.
6. Durations recorded in a real-time run MAY serve as the declared durations of later runs or
    derived runs. A derived run that uses them keeps the original timing as long as its executions
    match the recorded ones.


The report is computed evidence, with no layer tag or new journal member.
Report when the required evidence is unavailable.

### 7.9.1 Trusted base and limits

Reading a recorded run recovers the trajectory, evidence and checkpoints
that were recorded, subject to payload coverage. Export verification checks
digests, cross-record consistency and the owned closure. Replay verification
also folds the journal and checks derived values (7.8.4). Integrity checks
cannot establish that a self-consistent journal was honestly produced or that
the components or the specification model reality. Retry counts let readers
check whether outcomes correlate with re-execution.

The checks rely on the specification and vectors, the verifier and SHA-256.
For inputs to reflect what really arrived, they also rely on the framework,
mediator, sandbox and backend at the recorded versions
([S9 9.2.6](S9-containment.md#926-trusted-base-and-assumptions)).
Re-execution additionally relies on the component environments and the
hypotheses of 7.9. Live models and services can return different outputs,
which a re-execution records as they arrive.

## 7.10 No side doors

1. Every state that can affect a run's trajectory MUST be either AWERE-managed state (component
    state or framework state) or reach the run only through AWERE: ports, commands, recorded external
    input, or mediated egress.
2. Components MUST NOT run directly in the host environment, except in developer debug mode
    (rule 4). Each runs in a sandbox at some containment level (S9).
3. Containment at level L1 and above enforces rule 1 for components. A run without enforcement MUST
    be tagged.
4. Running components directly in the current environment is a **developer debug mode** only. Its
    runs MUST be tagged as debug runs and MUST NOT be presented as evidence of containment
    ([S9 9.4.1](S9-containment.md#941-sandbox-everywhere-debug-mode)).
5. A feature keeps a run checkable by including its fixed terms in the lock
    and recording each outside value once, before anything depends on it.
    A reader must be able to recompute derived numbers from the records.
    The feature records failures as failures. Any further condition on the
    trajectory is stated as a hypothesis (7.9).

See `notes/KERNEL.md` for the design checklist and
[S9 9.16.3](S9-containment.md#9163-run-tags) for tag forms.

## 7.11 Checkpoints

### 7.11.1 Composition

1. A checkpoint holds the framework state and a capture entry for each live
    or initializing component instance at one cut, with the lock digest
    and cut position ([S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)).
2. Record each entry's capture kind (7.11.3). Store pending values exactly
    (7.6.2).
3. An author snapshot is a set of named JSON or binary entries. Store every
    entry and return it at restore without interpreting component state.
    The `awere.snapshot` document names each entry's kind and object.
    A JSON entry owns its canonical bytes. A binary entry owns its object
    with its media type. Transfer only objects the store lacks at capture
    ([S5 5.10](S5-host-protocol.md#510-objects)). At restore obtain every
    binary object before calling the component's `restore`. All entries
    fit one protocol frame. Objects are limited to 512 GiB each, with
    no separate total byte limit for a snapshot's objects. A closure
    is limited to 1 000 000 objects
    ([S5 5.7.4](S5-host-protocol.md#574-snapshot)).
4. **Directories.** An author capture's `directories` maps each declared
    snapshot or output directory to a CitedObject of an
    `awere.directory-tree` document.
    [S2 2.3](S2-component-model.md#23-declarations) defines the declarations
    and capture timing, including `run.outputs_captured` when the host
    ends. A checkpoint component owns its top tree. Each tree owns its
    file objects and child trees.

    A directory document has `format: "awere.directory-tree"`, `version: 1`,
    `nodes` and `mode`. A directory absent at the cut has no `mode` and
    empty `nodes`. Only the root can represent an absent directory.
    Each node has a `name`, a `kind` and the following members.

    | `kind` | Additional members |
    |---|---|
    | `file` | `object`, `mode` |
    | `link` | `target` |
    | `fifo` | `mode` |
    | `socket` | None |
    | `directory` | `tree` |

    - `object` and `tree` are direct references `{digest, size, media_type}`.
      Store only permission bits in each present mode. Refuse modes outside
      0 through 511 and refuse devices.
    - Store each name once in sorted name order. A name is a single normal
      POSIX component, excluding slash, empty name, `.` and `..`, and at
      most 255 raw bytes. Preserve valid UTF-8 bytes without normalization.
      For each byte outside a valid UTF-8 sequence, store U+0000 followed
      by that byte's two uppercase hex digits. No other byte is escaped
      (including an ordinary percent sign). Link text uses the same
      canonical escape, with at most 4095 raw bytes and no NUL.
    - Validate all descendant documents. Limit each expanded top-level
      tree to 200 levels and 1 000 000 descendant entries. Sum the UTF-8
      lengths of the escaped root-relative paths, including slash
      separators, and cap that sum at 256 MiB (268 435 456 bytes).
      Exclude the root and count each occurrence of a shared subtree.
      Apply these bounds also to output directories and package `keep`
      trees. A capture past a bound fails with `directory_capture_refused`.
      The reader or restore fails with `directory_restore_refused`
      (wrapped as `history_unreadable` by the CLI reader).
    - Bound the apparent size of regular files across an instance's
      captured directories by its locked `snapshot_directory_bytes`.
      Capture past that limit fails with `directory_capture_refused`
      ([S5 5.7.4](S5-host-protocol.md#574-snapshot) item 6).
    - Restore link targets as raw bytes. Leave sockets out and report
      their paths in a notice. Restore the directories after preparing the
      fresh working directory and data, before launching the host
      ([S9 9.4.9](S9-containment.md#949-component-environments-at-l2)).
      See [S11 11.3.3](S11-command-line.md#1133-experiment-setup-and-exchange)
      for directory tar export.

5. **Network and packages.** The component's `network` is null, or a
    CitedObject of an owned [replay list](schema/awere/schemas/replay-list-1.0.json).
    It holds exact exchanges by open task and carries forward while the task
    is open (7.12.5). The list owns the bodies named by each exchange.
    Keep streamed response segments. A task records its shared executions
    with unattributable exchanges in `unattributed`. The component's list is
    null if there are neither exchanges nor such executions.

    An exchange records `network` (`ATTEMPT/N`), `source`,
    `source_execution`, `route`, `authority`, `request`, `response`,
    `outcome`, `code` and `interval` (null when unknown). Headers are inline
    and bodies are objects. A tagged request adds `task: {id, sent}`.
    A computed duration adds `duration: {value, by}` and is absent for a
    transient exchange. This exchange form is shared by network recordings
    (7.12.3). The optional Boolean `condition_resolved` preserves the original
    client condition's flag. Its default is true.

    The checkpoint's `packages` gives each started network package's
    owned `directories` (empty without `keep`), `open_requests` and
    `unconsumed_requests`. These requests may repeat at startup. Each
    entry gives the network id, route, route source mode and `side_effects`.
    A settled entry also gives `resolved`
    ([S9 9.6.9](S9-containment.md#969-network-packages)).
    The checkpoint file, attempt start and network recordings carry
    `substitution_checks`, which planning checks before live access
    ([S9 9.8](S9-containment.md#98-credentials)).

### 7.11.2 Capture timing

Capture an instance between calls, after any in-flight call finishes
([S2 2.7](S2-component-model.md#27-capture-and-restore)).
Scheduled checkpoints use a single-time cut. On-demand checkpoints use an
immediate mixed-time cut ([S4 4.11](S4-time-and-scheduling.md#411-checkpoints)).
In a logical run the pause MUST NOT change the trajectory. In a real-time run
the pause can change which inputs are available. Journal the pause and tag
the run as not continuation-reproducible (7.9). Real components contribute
only their recorded deliveries and emissions
([S5 5.11](S5-host-protocol.md#511-real-components-feature-real_component)).

The fence of 7.7.1 settles component requests before the cut. For a network
package's own in-flight requests see [S9 9.6.9](S9-containment.md#969-network-packages).
A fresh host reconnects idle connections.

### 7.11.3 Author snapshots and system captures

Version 1 accepts two per-instance capture kinds.

| Kind | Meaning |
|---|---|
| `author` | The component implements `snapshot` and supplies state entries for `restore` ([S5 5.7.4](S5-host-protocol.md#574-snapshot)). |
| `none` | The checkpoint records the instance with no author snapshot. Restore and derive that require its snapshot refuse with `snapshot_unavailable`. |

For directory encoding and restore of snapshot directories see 7.11.1.

### 7.11.4 Machine-bound captures

Version 1 has no representation for machine-bound captures. Refuse an
unsupported capture kind with `capture_kind_invalid`
([S0 0.4](S0-versioning.md#04-reader-policy)). The checkpoint cut forms
are specified in [S7B 7B.3](S7B-record-formats.md#cut).

### 7.11.5 Restore checks

Before starting from a checkpoint, verify every object in its owned closure
against its digest and match the component code to the package and manifest
digests in the planned lock (7.2.2). Check the capture kinds and required
snapshot availability (7.11.3–4). Refuse a failed check or restore plan
before writing the new attempt. During restore, record the selected checkpoint
and refusals in the run record
([S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)).

### 7.11.6 Derivation

1. Changes of a derived run are applied to the source checkpoint's state before the derived run
    starts: the derived run's starting checkpoint holds the changed state, so every restore from it
    starts from the same changed experiment.
2. Restore keeps captured component state. Derive supplies the derived
    configuration to the component's `restore`. The change set is recorded
    in the origin and attempt (7.3.5).
3. Keep the change set with the origin so reviewers can inspect the basis
    of the derived trajectory.
4. A verifier MUST compare the source checkpoint C and derived start D.

    - the digest of C's document is the origin's `source_checkpoint`, and C's run id,
        lock digest and cut are the origin's `source_run_id`, `source_lock_digest` and `cut`;
    - D has the kind `derived_start`, and C's cut, component records, package records
        and open calls: D's `cut`, `components`, `packages` and `excluded` equal C's (the
        members of the checkpoint document, [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document));
    - D's framework state equals `change(C's framework state, change set)` ([S1 1.3](S1-data-model.md#13-equality)),
        comparing digest against digest. `change` applies `inject` and `replace_pending`
        entries in order by [S4 4.11.3](S4-time-and-scheduling.md#4113-changes-applied-to-a-checkpoint-state) under the derived run's scheduling spec and the lock's
        timebase, and settles (7.8.1 item 6). A change set without such entries leaves the
        state as it is. Values are the recorded values, already checked and defaulted.
        The effective position after sampling decides `change_after_end`, including for
        an unchanged position. An injection follows the current wake predicate.
        A replacement keeps its queue and removes the old object pointers when given
        plain data. For an injection or timed move, advance `last_event` to the maximum
        of its old value and the new origin. As in an uninterrupted run, sampling alone
        does not process a batch. A future sample counts when processed. A value-only
        replacement leaves `last_event` unchanged.


    A version-1 derived run export MUST embed and verify C. Report
    unavailable source history separately. An empty first-attempt prefix
    may precede ownership of D. Check C then and report the D comparison
    as unavailable
    ([S7B 7B.9.1](S7B-record-formats.md#7b91-cross-record-checks-on-a-run-export)).
    The state check does not repeat lock planning (7.9).

## 7.12 Source modes

### 7.12.1 Modes

1. Component instances execute live. An attempt started from a checkpoint
    declares the mode of every route it can use.
2. Record component `sources` and route modes before the attempt starts.
    The lock binds copied route lists and grants live access.
3. A route can serve recorded traffic only from complete payloads.
4. The recorded traffic of a live run may serve as a recorded source in a
    later run.

**Routes.** A real route uses one of three modes.

| Mode | Behaviour |
|---|---|
| `live` | Send requests to the external service. |
| `recorded` | Serve the next exchange from a copied ordered list. A miss stops the run. |
| `cached` | Serve the next reply of equal request content from a copied list. A miss goes live. |

Rerun and derive take real routes live by default. Use
`--source ROUTE=recorded` or `--source ROUTE=cached` to take replies from the run being
rerun or derived. Rerun uses its committed executions in the effective attempt history.
Derive uses the records of the checkpoint's attempt after the cut. For a fresh run a
real route may specify `"cache": {"run": RUN}`. It supplies all real route members.
Both cache and recording selectors in a run spec require a full run id so the spec
keeps referring to the same source when runs with the same name are added or removed.
A restore continues with the lock's copy and the checkpoint's consumption state by default.
An explicit new source mode on restore uses the run's records after the cut when it
needs a new list. `--source ROUTE=live` selects live access. A source option applies only
to eligible real routes (`source_mode_refused`, engineering). Package targets go to their package, whose
`keep` comes back with the cut (S9 9.6.9). Recording targets always use their ordered
lists. The attempt records the mode of each non-deny route in `route_sources`.
A live fallback on a cached route is journaled with `source_mode: live`. A cache hit
has `source_mode: cached`. Replay lists still use `source_mode: recorded`.

### 7.12.3 Matching replies

**Content.** Compare the canonical authority, method, canonical path and query,
forwarded headers and body, with plaintext credential values replaced as in S9 9.8. Apply the route's locked `match_ignore` to headers or
JSON fields. Route keys, instance names and task tags are outside the comparison.
Resolve all field pointers against the original body and omit their union
simultaneously. Missing paths, duplicates and descendants of an omitted member
have no additional effect. Array indices use ASCII decimal digits without
leading zeros except `0`. Other tokens select no element.

**Ordered lists.** A recording target and a real route selected as `recorded` use the
same matching and failure rules. A recording is the list of exchanges on one route of one
run. Build the list from its committed executions in the effective attempt history used by
`committed_network`. Keep the outcomes and codes the requests received, including timeouts,
connection failures and late replies. Omit refusals before an answer source. Order by
the execution's batch position (tick, microstep), then by instance name, then by request
arrival within the execution. An exchange uses the representation of 7.11.1, with
`order_interval` giving the request's arrival at the mediator and the release of its reply.
A served exchange keeps the interval from the entry it served. An entry without
`order_interval` stays in strict list order relative to the other entries.
Its `source_execution` identifies the committed execution in the source run, including
when that execution itself received a recorded reply. The list is a
canonical JSON array with media type `application/vnd.awere.recording-list+json`. Its body
references own the exact bytes in the consumer run. The lock binds the source run ID,
source route key, its creation time when known and the list digest. Run exports and checkpoint files carry the list and bodies
as objects of the lock. The protection of the new run applies to these objects.

At dispatch the users of a recording route take turns by S4 4.5.2. Every
entry of an earlier source execution must be served before an entry of a later
one. Within a source execution, an entry is eligible once every entry that
ended before it began has been served. Requests that were in flight together
in the source run may arrive in any order. A request takes the first eligible
entry of equal content in list order, including for tagged requests. Equal
overlapping requests can swap different replies. This is the component's
own nondeterminism.

A request with no eligible match fails with `recording_miss`.
`recording_miss` ends the attempt as failed under every preset.
If a consuming execution ends after serving only part of a source execution, the list
has a gap and every later request to it misses.
The framework discards the requester’s execution and releases no reply to it.
The failure creates no retry, resumable hold or failure-boundary checkpoint.
The refusal identifies the request by its number in the list and its method and URL. When
those differ it gives the expected ones; otherwise it names the first differing part, with
a JSON pointer for a JSON body when possible. Protected or
private text is withheld. An unused suffix alone does not fail the run.

Refuse a source route absent from its lock with `route_unknown`. Refuse a
source without a journal or with digest-only body evidence with
`source_not_recorded` (engineering). Use the same refusal before selecting any
entry if a reply to `HEAD` or a reply with status 204 or 304 carries a nonempty
body or any segments. For an ordered recording, also refuse exchanges sent
by network packages because they have no logical position.

**Cached replies.** The k-th request of a given content takes the k-th entry of that
content from the same list order. There is one sequence per content across instances
and tasks. Requests take available replies as they arrive. No instance waits for
another. The logical order of dispatch constrains some arrivals. Which of several
equal concurrent requests receives which reply is unspecified when their arrivals
can race. For a cache used by network packages, source exchanges with no logical
position follow the component exchanges in journal order. A cache reads only the
journal of the named run. It does not read other runs or unused entries from their
locked lists. A reused reply keeps the usual recorded-duration rules (S4 4.5.6).
Use a cache only for services whose replies are independent of request history and
of when they are asked. AWERE cannot determine that property.

Restore and derive keep the served entries of carried lists, including any gaps. A newly selected list starts
at its first entry. A rerun starts recorded targets at their first entry. The open-task
restore list replays earlier entries without selecting a new one. The verifier
checks each selection against the locked list, the earlier selections and the settlement.
The selection updates the cursor under [S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1).
A list on a route with `match_ignore` binds the digest after omissions in its requests
and records that digest in each selected settlement. The result gives reused and live counts
per route, with the run ID and date of each copied list.

### 7.12.5 Replay lists

Three operations repeat executions whose network calls
already happened. The framework supplies the mediator with the list for
that instance before the operation. Serving an exchange from the list has
no new external effect. Replay lists and recordings may carry
`condition_resolved` (7.11.1). Playback uses it for the client condition
and sets the new settlement's `resolved` to `true`. Retry misses follow the policy in the table
([S9 9.6.8](S9-containment.md#968-what-the-mediator-does-with-a-request) step 7).

| Operation | List and how it is served | Charge | Miss |
|---|---|---|---|
| Catch-up (7.13.4, [S10 10.6](S10-run-control.md#106-catch-up-after-a-failure)) | The exchanges of each replayed execution, by its journaled id; within one execution by the matching rule below | the journaled charge | denied with `replay_diverged`; hold |
| Retry of a failed call ([S10 10.5](S10-run-control.md#105-retries)) | The resolved exchanges of the failed execution, by the matching rule below | by [S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge): replies served again keep their duration or interval | ordinary processing, charged as new |
| `restore` of an instance with routes | The checkpoint's list for each open task (below), by the matching rule below; empty unless the host names open tasks | none | `task_diverged` |

Catch-up and retry need full recording over the range (7.6.1 item 7), else the run holds with the
fix "enable full recording"; a digest recording cannot serve.

**Task identity** ([S5 5.7.5](S5-host-protocol.md#575-network-in-an-execution)).
`run.committed` keeps `task_steps` and `captured` names `open_tasks`.
For each open task the framework takes the
executions it ran in, in order, and their exchanges; the checkpoint's component record holds them
as its `network` list (7.11.1). During `restore` a tagged request takes the entry with the same task and send number, wherever
it lies, and its effective request MUST equal that entry (the route's `match_ignore` applied).
If no entry has that tag, it takes the first untagged entry, which MUST have equal content.
An untagged request also takes only the first untagged entry, with equal content. Tagged
entries are reserved for their own tag. Catch-up and retry use the same tag rule; their untagged
requests take the next untagged entry of equal content.
Anything else, or an entry unserved when `restored` arrives, refuses restore with `task_diverged` (engineering). A client with random ids in its requests ends there unless `match_ignore` covers them;
then only a checkpoint between tasks restores.

**What a restore promises.** It is exact for a deterministic component, one whose requests and use
of replies follow from its batch and state. For any other, the sequence catches what differs and no
more: workers of one task that send identical untagged requests at once can swap replies on restore
and still match. Requests tagged with the same task and send number keep their own replies. A swap is the component's own nondeterminism, as in 7.12.3. Where a list shows the case, equal requests with overlapping
intervals and different replies, the restore goes on and is tagged
`restore_duplicates_overlapped`, with the count.

**Limit: what cannot be attributed is refused.** An exchange belongs to a task only if that
task alone ran in its execution. If an execution of an open task has exchanges and another task or
a plain handler also ran in it, no content rule can attribute them: a closed task's reply could
reach the open task unnoticed. Such a checkpoint does not restore (`network_restore_ambiguous`,
validity; fix: derive from a checkpoint between tasks). The refusal is conservative: it also refuses
valid restores, for example when one task made the only request and another merely ran in that
execution. Capture still succeeds ([S4 4.11.1](S4-time-and-scheduling.md#4111-scheduled-checkpoints) item 3), `read checkpoints` shows the state, and a
catch-up that needs the checkpoint holds and marks the component not deterministic. Serial tasks meet this only when one task closes and the
next opens in one call and they use the network; concurrent tasks meet it whenever they share a
call.

## 7.13 Failures and recovery

### 7.13.1 Scope

1. This section covers failures outside the framework: Worlds, Agents, external services and
    infrastructure.
2. Framework correctness is a precondition, not something recovery provides. On a violated
    framework invariant the implementation MUST stop safely, without corrupting records, and MUST
    NOT retry.
3. A failure caused by a nondeterministic component's own output is the component's behaviour,
    not a framework failure.

### 7.13.2 Failure records

Journal the failure before any retry, restart or exit. For executions with
routes, the mediator fence comes first (7.7.1).

Use the descriptive failure classes and diagnostics of
[S5 5.12](S5-host-protocol.md#512-failures) and the record forms of
[S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements).
A failure record identifies the boundary, participant, class, run position
and sealed input digests. Diagnostics describe what was observed.
An implementation SHOULD test failures at each boundary.

### 7.13.3 Presets

1. [S10 10.3–4](S10-run-control.md#104-failure-presets) defines failure
    presets and hold timing. A `recording_miss` follows 7.12.3.
2. When ending after a hold expires or is abandoned, attempt a
    `failure_boundary` checkpoint if a consistent framework state exists.
    If capture is refused, record `run.held` of kind `boundary_refused` and
    end the attempt as failed with `checkpoint: null`. The cut
    excludes open calls as specified in
    [S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements).
3. External effects constrain retries and operator reissues under
    [S10 10.5](S10-run-control.md#105-retries) item 3 and
    [S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain).

A `run.held` record has `kind`, `instance`, `failure` (failure record id
or null), `reason` (stopped, why, fix and class), `resumable`, `log` (host
standard-error tail or null) and `while_held` (true when an earlier hold
remains active). Kinds `failure`, `diverged`, `start` and `capture`
record holds. The other kinds are `end` for immediate failure,
`abandoned` for a hold with no console left to resume it, and
`boundary_refused` for a failed boundary capture. The attempt's `hold`
and `run.hold_expired.hold` have the same shape without `while_held`.

### 7.13.4 Single-step automatic recovery

An automatic retry reissues only the failed uncommitted call. It MUST NOT
change committed history. Eligibility and procedure are in
[S10 10.5–6](S10-run-control.md#105-retries). When a snapshotless component's
earlier calls are in the source run of a derive, catch-up within the new run
is unavailable (`catch_up_path_unavailable`).

### 7.13.5 Multi-step recovery is a new attempt

1. A human restores a checkpoint to continue past the cut with a new
    attempt. The attempt records any restore change set, such as a
    strict rebind or an engineering setting. Configuration changes
    belong to derive. A component may refuse the derived configuration in
    `restore` ([S10 10.8](S10-run-control.md#108-change-sets)).
2. A restore records `superseded` on the new attempt
    ([S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document))
    and keeps the superseded calls as evidence (7.3.3). Presets never start another attempt.
3. Before restore or derive, list live requests on `side_effects: true`
    routes recorded after the cut and package requests at the cut that may
    repeat at startup ([S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain)).
    A standalone checkpoint file supplies only the package requests at its
    cut. Refuse unacknowledged effects with
    `external_effects_unacknowledged` and record explicit acknowledgements
    in the attempt.
4. The component author is responsible for external state beyond the
    framework's mediation and the captured state (7.10).

### 7.13.6 Retry accounting

Record each retry and its link to the failure and the repeated execution
([S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements)).
Count retried executions on the attempt and run, including in the run
export. A run with retries carries `includes N retried executions`.
The records MUST allow reviewers to associate retries with outcomes.

## 7.14 What a run records about itself

[S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)
defines run, attempt and checkpoint metadata. Tag forms are in
[S9 9.16.3](S9-containment.md#9163-run-tags). Record component and route
sources before the attempt starts (7.12.1).

Framework limits apply to fixed units such as frames, journal records,
objects and the open state at a checkpoint. Only live or open entries
count towards the framework-state partition limit of 100 000 entries and
256 MiB. Settled history stays in the journal (7.8.1).

## 7.15 Interfaces with other chapters

| Chapter | What it defines that S7 uses |
|---|---|
| S0 | Format identifiers and versions for run export, checkpoint file and record formats; reader policy (run exports and checkpoints are evidence). |
| S1 | Portable values, canonical encoding, digests and value equality. |
| S2 | Component declarations and the author snapshot and restore contract. |
| S4 | Semantics of each causal record type; time, clock modes, the causal constraint and advance bounds; requests and replies. |
| S6 | The lock document, including the fields this chapter requires. |
| S8 | Views: their declaration, storage outside the journal, loss and gaps, reading a run live, and the view inventory of a run export. |
| S9 | Containment levels L1–L4 and debug mode; the network: routes, the mediator, credentials and substitutions, `run.network`, settled and resolved outcomes, network packages; grants and live-access tags. |
| S10 | Run control states, pauses, holds and their timeouts, and finalization (end state). |
