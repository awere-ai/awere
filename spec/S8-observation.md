# S8. Observation

This chapter specifies read-only observation and view retention for framework
contract 1.0. [S11](S11-command-line.md) defines the command-line documents.

## 8.1 One path for finished and live

A reader runs in a separate process and opens the working store read-only.
The framework exposes no subscription, back-channel or indication to a
component that it is watched. Evidence is never delivered to a causal
component and the fold ignores it. At L2 and above a component can observe
reader load only through timing. In `debug` it can see readers and files.

An attempt needs no option for observation. The views setting governs only
which views the framework keeps (8.2.7). A finished read and a follower use
the same document types, with the added ended line for the follower (8.3.4).
Follow a local run directory. Read an export offline.

## 8.2 Views

A **view** is a projection of component state for display and live progress,
outside the causal record. Evidence serves analysis and audit and may not be
dropped. View loss has no effect on verification of the run.

### 8.2.1 Declaration and emission

The manifest declares each format the component emits as `{format, version}`
([S2 2.3](S2-component-model.md#23-declarations)). A format name belongs to its
author and is unique in the manifest. The author's version governs its data.
A `sync` view gives a whole state from which a reader can start. Other views
are patches interpreted by the reader of that format.

### 8.2.2 The wire message

1. [S5 5.7.3](S5-host-protocol.md#573-evidence-host-framework-during-an-execution) defines the
   `view` message and limits. See the [Python SDK reference](../reference/evidence-records.md#view-formats)
   for Python view emission.
2. Emit a view only during an `advance`, in a format the manifest declares.
   Hosts and SDKs MUST keep objects and granted credentials out of views.
3. Decide retention after the wire receipt required by S5.
4. Redact granted credential values from `data` before retaining or passing on
   a view ([S9 9.8](S9-containment.md#98-credentials)).
5. Retain views only for the execution currently open for that instance.
   Discard a view of any other execution on receipt, without counting a loss.
   Apply the outcome and budget rules in 8.2.4 and 8.2.5. Reception never
   waits for retention or makes the run fail on a mismatched execution.
6. With retention enabled, drop an undeclared format and count it by
   instance and format. At attempt close, write
   `views/<attempt>/summary.json` as canonical `{"undeclared": {instance: {format: n}}}`
   if there are counts. Track at most 64 format names per instance,
   charged against the budget through attempt close, and count further
   formats under `*`. With views off, discard before counting (8.2.7).

### 8.2.3 Storage

1. **Place.** `<run directory>/views/<attempt>/<instance>.jsonl`, where `<attempt>` is `attempt-N`,
    beside the working store and outside the journal, the working store and the object store. One
    file holds the views of one instance in one attempt.
2. **Outside every digest.** Views are in no digest chain and no checkpoint. Replay, verification and
    restore MUST NOT read them ([S7 7.5.3](S7-persistence.md#753-views)).
3. **The stored line.** A line is one canonical JSON object (S1: sorted keys), ended by a newline,
    with these members. A complete line is at most 32 MiB including the newline.

    The run directory layout and its enclosing `awere.run-export` 1 govern this
    envelope (`commit`, `position`, `sequence`, `sync`, `gap`, `data`); no separate
    envelope version is added. `format` and `version` belong to the view's author.
    Writers and readers use canonical JSON for the entire envelope, including its values.

    | Member | Meaning |
    |---|---|
    | `format` | the view's format name |
    | `version` | the format's version, from the manifest |
    | `commit` | the journal sequence of the emitting execution's `run.committed` record, or of the last commit that touched the stream for a closing gap line |
    | `position` | `[t_ticks, microstep]` of that commit |
    | `sequence` | the view's `sequence` within its execution, or zero for a closing gap line |
    | `sync` | boolean |
    | `gap` | a positive integer, only when above 0: the number of views lost (8.2.6) |
    | `data` | the view's data, or `null` on a line that closes a stream in a gap |

4. **A torn last line** (a crash, or a write in progress) is not a line. A reader skips it.
5. **When the files are complete.** The store is closed, with everything written, before
    `run.attempt_ended` is journaled. A reader that follows the journal to its end has therefore read
    every view of the attempt.

### 8.2.4 Outcome

1. Retain a view pending its execution's outcome. Only the commit queues it
   for writing, stamped with that commit and position. A line counts as
   written once it has been flushed to its file.
2. Discard views of failed executions and catch-up executions
   ([S10 10.6](S10-run-control.md#106-catch-up-after-a-failure)).
   Neither discard counts as a loss. A retry that commits keeps its own views.
3. Reception and outcome handling MUST NOT wait for file writes.

### 8.2.5 The byte budget

1. One budget of 256 MiB per attempt, counted in bytes, bounds every view from its reception to the
    moment it is written or discarded. Waiting for an outcome and waiting for the writer draw on the
    same budget. So does what the store keeps about the views of an execution that waits: each
    entry that records a loss is charged 160 bytes, and a loss that the budget cannot pay an entry
    for is only counted, and applied to its stream when the execution commits.
2. A view is first compared by the size of its frame, and a view that does not fit is **dropped at
    reception**: the frame was read, nothing of it is kept, and the loss is counted (8.2.6). A view
    that is kept is charged the length of its canonical data plus 160 bytes, for the line around it.
    The charge is released when the line is written or discarded.
3. So neither a chatty execution nor a slow disk can exhaust the framework's memory or stop it
    reading.

### 8.2.6 Loss and gaps

1. **What is a loss.** A view dropped at reception (8.2.5), a view that fails to
    reach its file, and a queue lost with the framework. After a write or flush
    failure, preserve the complete prefix and count the failed view in the next
    sync or closing gap line. If final flush or close fails, count the affected
    views as lost and carry the counts in the closing gap lines. Discarded failed
    executions, catch-ups, undeclared formats and sampling are excluded.
2. **A stream** is one instance and one format.
3. **The rule.** After a loss the store discards the non-`sync` views of that stream until the next
    `sync` view that it can keep, and counts every view it dropped (the progress member
    `views_dropped`, 8.3.2). That `sync` view carries `gap: N`, the number of views lost before it. A
    reader therefore never applies a patch to a state it does not have.
4. **A stream that ends in a gap** ends with a line with `sync` false, `gap` above 0 and `data` null.
5. **A new attempt.** Every stream of a new attempt starts in this state: the patches before its
    first `sync` view are discarded and counted, since the queue of the attempt before may have been
    lost with it.

### 8.2.7 The setting

1. The setting is per attempt and defaults to `all`. A continuation does
   not inherit it. See [S11](S11-command-line.md) for the option.
2. `all` keeps every view that survives 8.2.4 through 8.2.6.
3. `off` retains nothing and creates no view directory.
4. `sync=K` keeps only sync views, per instance and format, with the first
   eligible view at least K logical seconds after the last kept one.
   K is exact rational duration text, compared as a fraction of a tick.
   Sampling does not count as a loss.
5. Record the normalized setting as `views` in `run.attempt_started` and in
   the attempt record when other than `all`. It belongs to no lock,
   configuration, environment, bootstrap or protocol message.
6. Refuse an invalid setting before anything starts with `views_invalid`
   (engineering). Direct the caller to use `all`, `off` or `sync=K`.

### 8.2.8 What the setting can change

The setting MUST NOT reach the host or affect what messages the host is
sent. Reading views and writing files still take wall time. Under the
declared-duration conditions of [S4 4.14](S4-time-and-scheduling.md#414-bound-invariance)
and the applicable [S7 7.9](S7-persistence.md#79-reproducibility-layers)
hypotheses, the setting preserves the causal trajectory. A wall limit such
as a watchdog can still cause a visible failure. On a component or route
with measured time the setting is a recorded experimental condition.

At L2 and above, the sandbox does not mount view files or expose reader
processes. In `debug`, a component can see them. A component that needs to
skip the work of projecting uses its own locked configuration.

## 8.3 Reading

### 8.3.1 `read views`

See [S11 11.4](S11-command-line.md#114-documents) for the view line document.
Without retained views, the read succeeds and prints no lines.

1. **History.** On a run with several attempts it shows the views of the run's history, taken from the
    journal: the latest attempt whole, an earlier attempt only up to the checkpoint its successor
    restored from (the journal sequence of the checkpoint's cut), and a derived run's source not at
    all. Read each attempt's ordinary views in commit order, then its closing
    gap lines. Within a commit, use the execution's view sequence.
2. **What it reads.** A run directory, and a run export that lists views (8.4). A checkpoint file
    has none.
3. **Refusal.** A line that is not a stored view is refused with `views_unreadable` (engineering), whose fix names
    `awere remove views` and a new export.

### 8.3.2 `read progress`

`read progress` uses the journal records and retained view files in the
selected run history (8.3.1). A checkpoint file has no history and is
refused as a usage error.

| Member | Meaning |
|---|---|
| `run_id`, `attempt` | the run and its latest attempt |
| `state` | `running`, `held`, or the latest attempt's final state, `succeeded`, `failed` or `stopped` |
| `t` | maximum logical tick over included commits, initially zero |
| `commits`, `messages` | number of `run.committed` records and number of outputs committed |
| `routes` | settled calls per route and the sum of their request and response body bytes, empty for a run without routes |
| `instances` | commits, maximum committed tick (initially zero) and `controlled_bits` per instance (zero without routes, [S9 9.11](S9-containment.md#911-limits-and-the-leakage-bound)) |
| `views_dropped` | sum of the gap counts on retained sync views and closing gap lines in the selected history |

A follower prints progress at most once a second with a final document
at the end.

### 8.3.3 `--follow`

Implementations SHOULD offer a follower. The
[command reference](../docs/reference/cli/awere.md) lists the reads
that accept `--follow`. See [S11 11.3.2](S11-command-line.md#1132-readers) for CLI semantics.

1. Print new documents in short read-only reads. Evidence lines follow
   journal order. Views follow the order in 8.3.1. Trajectory lines MUST match
   the finished read in order and content, each printed once. Wait for the
   attempt end if cutoff, ordering or late delivery could still change them.
2. After seeing the latest `run.attempt_ended`, take a final poll that reads
   everything written before the end. Then print the ended line (8.3.4).
3. Refuse a request to follow an export or a checkpoint file with
   `follow_unavailable` (validity). The fix is to read without following.
4. If the run process dies without recording an end, follow until the reader
   is interrupted.
5. The follower has the same isolation as every other reader (8.1).
6. **`read evidence`** takes `--instance I` and `--from SECONDS` (logical time, `n` or `n/d`), with or
    without `--follow`. The `t` of an evidence record is the batch time in ticks of the `advance` that
    produced it; for an eager `advance`, it is the instance's logical time when the call begins. A
    retry or a catch-up call has the time of the original execution. A record whose `execution` is
    null, or names no recorded call, has `t` 0. `--from SECONDS` keeps every
    record whose `t` is at or after the requested time, rounded up to the run's tick grid.

### 8.3.4 The ended line

A followed read ends with one `awere.cli.ended` for the latest attempt
and exits with status 0. Include the run end when present. The document
form is in [S11 11.4](S11-command-line.md#114-documents).

### 8.3.5 Deleting views

`awere remove views` deletes the selected runs' view files under `runs/` without
confirmation. A request to require confirmation is a usage error. Imported
sources are read-only and excluded. View files are retention data
([S7 7.4.8](S7-persistence.md#748-retention)). See
[S11 11.3](S11-command-line.md#113-commands-and-options) for selectors and the
`awere.cli.remove` result.

## 8.4 Exports

A run export omits views by default. When requested, include them under
the inventory, integrity and protection rules of
[S7A 7A.2](S7A-export-formats.md#views). Experiment exports omit views
from their runs ([S7 7.4.9](S7-persistence.md#749-experiment-export)).
Verification checks the included views against the declared content root.
Views support no replay claim.
When loading a run export that carries views, restore the files beside
the run. An imported run export is read in place.

## 8.5 Viewers and Evaluators

A **viewer** and an **Evaluator** are read-only programs outside the
experiment. Neither sends anything to the run. A user-run viewer states
which formats it accepts and can read the view follower. It starts a stream
at a sync view, applies subsequent patches and follows the gap rules
(8.2.6). An Evaluator reads outputs and evidence from run exports and
checkpoints ([S2 2.2](S2-component-model.md#22-categories)).
