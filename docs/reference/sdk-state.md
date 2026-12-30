---
description: Look up how the Python SDK stores component state in a snapshot.
---

# The SDK state format

Background: [State and data](../guide/state/index.md)

A snapshot of a Python SDK component is a set of snapshot entries (S5 5.7.4). The framework
stores them and gives them back at a restore; it never reads their content. Their layout is the
Python SDK's own format, **`awere.sdk-state`, version 1**, which this page describes. It is not
in the framework's [format table](../spec/formats.md): the SDK versions it. You need it only
to read a snapshot without the SDK, or to write another implementation that restores one.

Version 1 captures `self.state`, or what `snapshot()` returns, with the open
[tasks](#tasks) of coroutine handlers, the configurations each open task
ran under and the parts of each logged effect. A restore refuses a snapshot of another format or
version, as `sdk.Refuse` does, and names the reason. SDK releases that write
version 1 can read each other's version 1 state, subject to the class and
field compatibility rules below.

## Entries

| Entry | Kind | Content |
|---|---|---|
| `sdk` | JSON, or binary `application/json` | the SDK document (below) |
| `author` | JSON, or binary `application/json` | a part: the whole state (layout `value`), or the small fields of a dataclass state (layout `fields`) |
| `author/<h>` | JSON, or binary `application/json` | a part: one large field of a dataclass state; `<h>` is the first 16 hexadecimal digits of the SHA-256 of the field's name |
| `author/<h>/<n>` | JSON, or binary `application/json` | a part: bucket `n` of a field that is a map with many keys, split by key |
| `blob/<key>` | binary | the bytes of one large payload (an object, `bytes`, or a file), exactly |
| `blobs/<nnn>` | binary, `application/gzip` | a group of small payloads: a gzip-compressed tar whose members are named by a hash of their position |

Whether an entry of JSON content is a JSON entry or a binary one depends on its size, never on
its name. The ordinary `author` and `sdk` entries use a 1 MiB inline limit.
Separately stored fields and map buckets have a 16 KiB limit per part and a
4 MiB total inline budget per capture. Larger entries are binary. A reader
accepts either form. A capture can list up to 20,000 entries.

A part is `{"records": [...], "value": V}`: `V` is the plain JSON value, and each record
describes one special position of it. A binary entry that did not change since the previous
capture is sent as `unchanged` (S5 5.7.4), so it is neither transferred nor stored again.

## The SDK document

```json
{
  "format": "awere.sdk-state",
  "version": 1,
  "config": {},
  "config_schema": {"id": "chess.world-config", "version": "1.0"},
  "next_request": 1,
  "next_step": 1,
  "requests": {},
  "waiting": null,
  "author": {"layout": "fields", "class": "chess.world:WorldState", "parts": {}},
  "steps": {},
  "tasks": {"next": 1, "open": [], "queue": [], "configs": {}}
}
```

| Member | Meaning |
|---|---|
| `config` | the configuration in force: the one the component was initialized or last restored with; `restore` receives it as `previous` |
| `config_schema` | the `{"id", "version"}` of the schema of `config`, or `null` when the class has none. A restore into a class whose configuration schema differs does not decode `config`, and `restore` receives `previous=None`. If the member is `null`, the SDK decodes the configuration with the receiving class’s schema. |
| `next_request`, `next_step` | the counters of the SDK's request ids and completion steps |
| `requests` | the open requests by id: `{"port", "tag"}`; a request of `ctx.call` adds `task` and `call`, and `abandoned` once its await was cancelled (its reply is dropped) |
| `waiting` | `null`, `{"timers": true}` or `{"replies": [ids]}`: the `wake_on` wait |
| `author` | the layout of the state: `{"layout": "value"}`, the whole state in the entry `author`; or `{"layout": "fields", "class": "MODULE:QUALNAME", "parts": {...}}` for a dataclass state |
| `steps` | the delayed outputs of `after=` by step id: `{"at", "end", "outputs": [{"port", "request_id", "reply_to", "value", "objects"}]}`, `objects` being records of the kind `object`. A directed output adds `receiver` |
| `tasks` | the [tasks](#tasks) of coroutine handlers, always present: `next` (the next task id), `open`, `queue` and `configs` ([below](#tasks)) |

With the layout `fields`, the entry `author` holds a map of the small fields, and `parts` names
the entries of every other field: `{"entries": [...], "split": false}`, or for a split map
`{"entries": [...], "split": true, "order": [...]}` with optional `order`. A restore reads every part, puts the fields
together, and builds the class without calling `__init__`.

Every dataclass record, including a nested `sdk.Struct` or `sdk.Pending`, matches its fields by
name. A field absent from the snapshot receives the current default or the result of its
`default_factory`. Choose a default that fits snapshots from before the field existed, and use
a deterministic factory. Changing a default changes how those snapshots restore, while snapshots
that hold the field keep their stored value. This decoding skips `sdk.Struct` value checks and
fills defaults before the restore guard records state for open tasks. Running the task again still checks
effects against the saved prefix, and code beyond that prefix sees the new fields.

A missing field without a default is refused as `state_field_missing`. A snapshot field absent
from the class is refused as `state_field_unknown`. Keep a renamed or removed field until the
snapshots that hold it are retired, and transfer its value in `restore()` as needed. If a class
moves or is renamed, keep its recorded name bound to the current class.

## Tasks

Each open task is `{"id", "handler", "started", "trigger", "log", "effects", "config",
"switches"}`; each queued
trigger of a serial component is `{"handler", "arrived", "trigger"}`. Times are ticks. Values
are state parts, `{"records", "value"}` as above, so the objects of a trigger or a reply are
entries of the snapshot like any other. A member without a value is absent.

```json
{"id": 5, "handler": "on_task", "started": 3000000000,
 "trigger": {"kind": "input", "input": {"port": "task", "sender": "main", "id": "…",
             "stamp": 3000000000, "effective": 3000000000, "value": {"records": [], "value": {}}}},
 "log": [{"kind": "reply", "call": 0, "time": 3010000000,
          "reply": {"id": "…", "stamp": 3010000000, "effective": 3010000000, "value": {"records": [], "value": {}}}},
         {"kind": "timer", "timer": 0, "time": 3600000000}],
 "effects": [{"kind": "request", "digest": "sha256:…", "port": "model_request", "call": 0, "request": "agent-rq12",
              "parts": {"port": "model_request", "value": {"digest": "sha256:…", "pointers": {"/body": "sha256:…"}}, "after": 0, "call": 0}},
             {"kind": "timer_set", "digest": "sha256:…", "timer": "~task-5-0", "parts": {"timer": "~task-5-0", "at": 3600000000}},
             {"kind": "emit", "digest": "sha256:…", "port": "result", "parts": {"port": "result", "value": {"digest": "sha256:…"}, "after": 0}}],
 "config": "sha256:…",
 "switches": [{"log": 1, "config": "sha256:…"}]}
```

| Member | Meaning |
|---|---|
| `trigger` | `{"kind": "input", "input": {"port", "sender", "id", "stamp", "effective", "value", "request"?}}` (`request`: the `{"id", "port", "tag"?}` that a reply answers), `{"kind": "timer", "timer", "key"?, "time"}` or `{"kind": "spawned", "value"}` |
| `log` | the completed awaits in order: `{"kind": "reply", "call", "time", "reply": {"id", "stamp", "effective", "value"}}` or `{"kind": "timer", "timer", "time"}`; calls and timers are numbered separately, from 0 |
| `effects` | each effect in order: `kind` (`emit`, `request`, `reply`, `evidence`, `end`, `timer_set`, `timer_cancel`, `spawn`), `digest` and `parts`, with `port`, `timer` (the wire id; a task's own timers are `~task-<task>-<number>`), `call` and `request` (the request id), or `handler` where they apply. `parts` names what a `task_diverged` refusal can print: the members `port`, `timer`, `handler`, `after`, `at`, `call`, `reply_to` and `to` as they are, and for every other member `{"digest"}` (a short digest), for a `value` or `record` that is a map or list of at most 64 entries `"pointers"`, a short digest per top-level key or item by JSON pointer (absent when a key holds a granted credential) |
| `config` | the digest of the configuration in force at the task's start |
| `switches` | the later changes of the configuration (a derive's `set_config` at a restore) in order: `{"log", "config"}`, the number of log items delivered before the change and the digest of the configuration from then on; a restore runs each part of the task again under the configuration in force then |

An effect's digest is SHA-256 over the canonical JSON of the effect as planned (its kind,
port, value with each object replaced by its digest, media type and size, `after` in ticks,
receiver (`to`), tag, timer and time, or spawn target and value). Only the timers that are still pending at the
end of an item are effects.

`configs` holds each configuration that an open task names, once: its value (as in `config`)
by its digest, SHA-256 over its canonical JSON. A restore reads it whole and refuses a
snapshot whose task names a configuration it lacks, whose switches are out of order or beyond
the log, or whose last configuration is not the one in force (`config`).

## Records

| `kind` | The position held | Members besides `pointer` and `kind` |
|---|---|---|
| `tuple`, `set`, `frozenset` | a list in `value`, restored as that type (a set's elements sorted by their canonical encoding) | |
| `fraction` | the text `"numerator/denominator"` in `value` (lowest terms, a positive denominator, decimal digits; `"5/1"` for 5), restored as a `fractions.Fraction`; a reader refuses any other text | |
| `order` | a map whose keys were not in sorted order (JSON storage sorts them) | `order`: the position of each key, in the captured order, in the sorted list of the keys |
| `dataclass` | a map, restored as an instance of the class | `class`: `MODULE:QUALNAME` |
| `absent` | `null`; `sdk.ABSENT` (an optional `any` field left out) | |
| `bytes`, `bytearray` | `null` | `size`, `entry`, `member` |
| `object` | `null`; an `sdk.Object` | `size`, `entry`, `member`, `media_type` |
| `file` | `null`; an `sdk.FileState` | `root` (`scratch`, `workspace:<name>`, or `""` for an absolute path where the host may record one), `path` (relative to the root, or absolute), `exec`, `size`, `entry`, `member` |
| `directory` | `null`; an `sdk.DirectoryState` | `root`, `path`, and `tree`: one item per entry below it, in path order (below) |

The items of a directory's `tree`, each with `path` (relative to the directory, `/`-separated)
and `kind`:

| `kind` | Members | A restore writes |
|---|---|---|
| `directory` | | a directory |
| `file` | `exec`, `size`, `entry`, `member` | a regular file with that content, executable or not |
| `link` | `target`: the link's text | a symbolic link with that text, never followed |
| `fifo` | `mode`: the permission bits, a number (`416` is `0640`) | a FIFO with that mode |

A `link`'s target must resolve inside the directory, step by step through the tree's other
links; an absolute target, a `..` above the directory and a chain of more than 40 links count
as outside. A capture and a restore both refuse an outward link (the no-sandbox rule, [file restore rules](#file-restore)); a restore checks every link
before it writes anything. Sockets and devices are never in a tree.

`pointer` is an RFC 6901 JSON pointer into the part's `value`. `entry` names the entry that
holds the bytes, and `member` the member of a group entry (`null` for an entry of its own).
A position key begins with the ASCII byte `P` followed by the scope and pointer, or `D`
followed by the scope, pointer and relative directory member path. Each field starts with
its UTF-8 byte length as an unsigned eight-byte big-endian integer.

| Scope | Position |
|---|---|
| `v` | whole state |
| `a:FIELD` | one author state field |
| `s:STEP:OUTPUT_INDEX` | delayed step output |
| `t:TASK:trigger` | open task trigger |
| `t:TASK:log:INDEX` | open task log item |
| `q:INDEX` | serial queue trigger |

The first 24 lowercase hex digits of the key's SHA-256 form the suffix of
`blob/<key>` or the tar member name. Capture refuses duplicate positions and
derived names before placement, including in groups. Restore refuses two
claims on the same pair of entry and member, including a null member
for a standalone entry. See the [position vectors](../spec/vectors/sdk-state-1-positions.json).

File and directory paths in SDK state use UTF-8 segments of up to 255 bytes. Empty segments,
`.`, `..`, NUL and backslash are refused. An empty relative path names the root itself.
Where a restore writes files and directories is on [file restore rules](#file-restore).

## Versions

The SDK reads version 1. Rerun to produce current SDK state if the version is unsupported.
An unknown record kind or a missing `config_schema` member is refused.
The [field restore vector](../spec/vectors/sdk-state-1-fields.json) covers adding
dataclass fields while reading version 1.

## Python state values

The state is `None`, a dataclass, or a value of these types, nested as you like: numbers,
text, booleans, `None`, lists, dicts with text keys, `tuple`, `set`, `frozenset`,
`fractions.Fraction` (kept exactly, so the times of an `sdk.Input`, `sdk.Requested` or
`sdk.Reply` may stay in the state, for example a request answered in a later batch), `bytes`,
`bytearray`, `sdk.Object`, `sdk.FileState` and `sdk.DirectoryState`,
and instances of dataclasses, schema classes and `sdk.Pending` included. A restore gives each value back with
the type it had: a tuple comes back as a tuple, a set as a set, a dataclass as the same
class, restored field by field without calling `__init__`. A dataclass is recorded by its
module and qualified name. Its module must already be loaded from the bundle
or the SDK. Import state classes when loading the component. Restore looks up
names in those modules without importing code. It checks the class names
and fields in author state and task values before running default factories.
A restored dict
keeps its key order. A restored set holds the same members, but its iteration order is not
guaranteed to be the one it had. Only the exact types are kept: a subclass (an `OrderedDict`,
a named tuple, an `Enum`) would come back as its base type, so the capture refuses it and
names it. Capture also refuses cycles and any list, dict, set, bytearray or
mutable dataclass instance reached from two positions. It names both
positions.
See [the SDK document](#the-sdk-document) for the encoding.

**Request tags have a canonical order.** When you call `ctx.request`, the SDK copies
the tag and sorts every dictionary in it by Unicode code point. Both `pending.tag` and
`reply.request.tag` use that order, including in task handlers and after restore.

## Configuration changes and objects

A derive with `set_config` supplies the new configuration as `config` on
restore. The default `restore` refuses when it differs from the configuration
recorded in the snapshot. It compares the canonical encoding of both decoded
configurations with schema defaults applied. A decoded JSON null remains
a configuration value when the schema accepts it. Override `restore` to
handle a change explicitly.

Use a new version to repair or debug a run. Compare methods with different
configurations or fresh runs. In 0.9 a derive can rebind to
a different compatible component. It must read the old state to continue.
From 0.10.0 a derive will require the same component.

When the snapshot and the receiving class have different configuration
schema identities `(id, version)`, the SDK passes `previous=None` to
`restore` and supplies the captured state. The default `restore` refuses such a snapshot. A component that accepts
it annotates `previous: Config | None` and converts the captured state in `restore`.
If `config_schema` is null, the SDK decodes the recorded configuration with
the receiving class's schema.

**Objects in the state.** A large or binary part of the state is an `sdk.Object` (or plain
`bytes`), at any depth. Up to 1,024 of the largest payloads of at least 1 MiB
get individual entries. The rest share up to 256 compressed groups. A
large field of a dataclass state is an entry of its own too. An entry that did not change since
the previous checkpoint is neither transferred nor stored again, and `restore` hands the objects
back where they were. Neither the bytes nor the media type of an `sdk.Object` may hold a granted credential.
There is no limit on the objects of a snapshot together; one object is at most 512 GiB. An
`sdk.Object` holds its bytes in memory; for data that should not be in memory use
`sdk.FileState`.

A missing required field gives `state_field_missing`. Removing or renaming a saved field gives `state_field_unknown`. Keep the old field and translate values in `restore` at a cut between tasks. Keep a moved or renamed class reachable under its recorded name.

## File restore

Capture reads regular file contents and executable bits in a stream. The SDK
hashes the bytes and serves them from the file while it stays unchanged.
A file that changes while it is read fails capture with its path. Restore
streams the files into temporary directories on the destination filesystems.
It checks all targets, tree entries, links and payloads before replacing
fresh data at mounts. The author's `restore()` sees the restored files.

- `sdk.FileState(path)` refers to one regular file. Capture rejects a
  symlink or special file before opening it.
- `sdk.DirectoryState(path)` refers to a directory. Inside it, capture keeps
  regular files with content and executable bit, directories, confined
  symbolic links with their link text, and FIFOs with permission bits. A
  socket or device fails capture with its path and type.

**Links.** A link inside a `DirectoryState` must resolve inside that directory. The SDK resolves its target step by step,
as the kernel would, following the directory's other links: an absolute target, a `..` above
the directory or a chain of more than 40 links counts as outside, and fails the capture with
the link's path. A restore checks the same before it writes anything, because a checkpoint
imported from elsewhere is data and must not plant a link that redirects a component's writes.
A link to a path that does not exist yet is kept.

A path under a supplied root, such as `ctx.scratch` or a `ctx.workspace`
directory, is recorded relative to that root because the root can move across
attempts. A host that opts into stable absolute paths may capture and restore
a path outside those roots with `root: ""`. By default, capture and restore
refuse that form. Restore checks confinement and follows no links in the path. Two references to one path, or a `FileState` or `DirectoryState` inside a
`DirectoryState` of the same state, fail the capture, which names both places: keep one
reference. A file or directory must not hold a granted credential, in its content or in its
path and names.

Where a restore writes:

- below a data mount, which holds the
  part's fresh initial content again in every attempt, a `DirectoryState` at or below the mount
  first empties its place, and a `FileState` overwrites its file. So a component that changes
  its data keeps the changed tree with `sdk.DirectoryState(self.entry.path)`, and a
  restore gives it back exactly;
- anywhere else, a file is written only where nothing exists, and a directory only into a
  directory that is new or empty.

A file-state reference that overlaps a bound data directory fails capture.

**Size.** A message is at most one frame (16 MiB when the framework runs hosts
locally), but a snapshot's objects are not: the SDK sends a part of the state larger than
1 MiB as an object, which crosses the connection in chunks. An output value beyond 16 MiB
fails the call as a `component_error` that says so (not as a lost host). Send bulk data as an
`sdk.Object` output instead of an ordinary value, hold bulk data in the state as
`sdk.Object`s rather than as large text or lists, and keep an agent's long history
as objects or as a bounded window.

## Declared directories

Each path is relative to the working directory, or at or below an absolute `rw` data mount.
It may not overlap a read-only mount or another declared directory, and an `sdk.FileState` or
`sdk.DirectoryState` that overlaps one is refused at the capture.

After the host answers a capture, at the same call boundary, the framework walks each
directory from outside. Each regular file becomes an object, by content, so a file that did not
change costs nothing. A restore makes the directory equal to the checkpoint, after the fresh
working directory and data and before the host starts, so `restore` finds its files in place;
anything else in the working directory is gone. A directory that did not exist at the cut does
not exist after the restore.

| Entry | At a capture |
|---|---|
| Regular file | Its content and its permission bits (a key at 0600 comes back at 0600); setuid, setgid and sticky are dropped |
| Directory, FIFO | Kept with their permission bits |
| Symbolic link | Its text, never followed. A link that leaves the directory is refused at `debug` and kept at L2 |
| Socket | Recorded as a node without content and omitted on restore, with a notice |
| Device | Refused: `directory_capture_refused` |
| Name or link text that is not UTF-8 | Preserved byte for byte using the directory tree's byte escape |
| Unreadable entry, a tree deeper than 200 levels | Refused: `directory_capture_refused` |
| All the files of the instance's directories together past `options.snapshot_directory_bytes` (16 GiB by default; apparent size, so a sparse file counts whole) | Refused before a file is read: `directory_capture_refused`. Raise the option in the run spec, or keep less in the directory |

A capture is **detection, not a freeze**. Your code is idle at a call boundary, and that is
what makes the tree a snapshot; a background process that keeps writing is the component's
fault. If a file changes size, modification time, change time or inode during its read, or a
directory changes during the walk, the capture fails with `capture_torn`, which can miss a
write within one tick of the clock. A failed capture holds the run like any failed capture.

`Driver.capture()` takes an in-memory copy of declared snapshot and output directories
after the component snapshot hook. Both `Driver.restored()` and `check_restore=True`
put them back over fresh data before the restore hook. The Driver uses the debug link
rules and the default size limit. Access absolute mounts through `self.entry.path` in tests,
as the Driver gives each instance a private copy.

The paths follow the rules of the snapshot directories: relative to the working directory, or
at or below an absolute `rw` data mount, none inside another, none in both lists.
See [S2 §2.3 item 12](../spec/S2-component-model.md#23-declarations).

- **When.** At the end of the run, at the removal of a dynamic instance, and when the host
  fails, as far as the directory can be read. The walk and its refusals are those of the
  snapshot directories (`directory_capture_refused`, `capture_torn`). A directory that is
  refused gives the run a notice, `output_directory_refused`, and no tree; the run keeps its state.
- **With `restorable = True`.** An output directory is also captured at each checkpoint and
  restored, so that its final tree is the same whether or not the run was restored.
- **Taking it out.** After the run, the experimenter writes it as a tar file:
  `awere export directory RUN INSTANCE PATH --out FILE.tar`. A component cannot ask for
  it. The tar file holds regular files and directories only, in path order, with times and
  owners zeroed and the modes 0644 and 0755 (0755 for a file with an execute bit), so that the
  same tree gives the same bytes. Links, FIFOs and sockets are left out and listed in the command's
  JSON report, with the digest of the tree. Link targets in that report keep the canonical
  byte escape (U+0000 and two uppercase hex digits for a non-UTF-8 byte). Member names are
  written raw in the tar. The command refuses an existing file.
  `awere read summary` lists the captured trees of each attempt.

## Task configuration

A configuration is canonical JSON: its maps are unordered and the SDK does not keep their order, so
`self.config` always holds the map keys in canonical (sorted) order, in a `Driver` as under a host, and a
configuration that differs only in map order is the same configuration.

A task reads the configuration through `self.config`, the configuration in force, which the
SDK sets, and not through attributes that `restore()` derives from it: `restore()` runs once,
under the new configuration, and does not rewind what the task's executed part read. A derive may change it (`set_config`) while a task is open. The restore calls
`restore()` under the new configuration, then runs the task again through the task's executed part under the
configuration it ran with (under each one in turn, if the task stayed open across several
derives), and only then switches the task to the new configuration. So:

- a value read from the configuration before an await and kept in a local variable keeps its
  old value for the rest of that task;
- a read of `self.config` after the await sees the new configuration;
- tasks that start after the derive, and derives between tasks, need nothing special.

`restore()` runs before the SDK runs the task again, and may refuse. **While a task is open or a
trigger is queued, `restore()` may not change the state:** the SDK compares the state, with
the content of its state files, and the class of the state, before and after `restore()`, and
refuses a change with `restore_changed_state`. A task's executed part read the state as the capture kept it, and
may have kept what it read in local variables (`saved = self.state.n`, then `await`, then
`emit(saved)`); run again against a changed state, it could reproduce every effect and still
continue from a value that the uninterrupted task never saw, which no check would find. To
change the state, derive from a checkpoint between tasks; to change what an open task does
after its pending await, put the change in the configuration, which the task reads through
`self.config`. With no open task and no queued trigger, `restore()` may adjust or replace the
state as usual.

`restore()` may still return another object with the same content (a copy): the open tasks
run again against the state it returned, so a task that holds `self.state` (or a part
of it) across an await holds that object. Running them again must leave the returned state unchanged.

## Task recovery checks {#task-recovery-checks}

<span id="task-replay-checks"></span>

The **task log** of an open task keeps its trigger, the result of each completed await (a
reply or a timer, with the batch time at which it came) and the digest of each effect: emit,
request, reply, evidence, end, timer set or cancel, spawn. Calls and timers are numbered
separately. It also keeps the configuration in force at the task's start and each later
switch, with the number of log items before it. A capture stores the logs in the
[task entries](#tasks). Beside the digest, an effect keeps its names and numbers (port, timer,
`after`) and a digest per top-level member of its value, which is how a refusal can say what
differs without keeping the value.

A restore rebuilds each open task, in start order, by calling the handler again
with the trigger. The SDK answers its awaits from the log, compares each effect with the logged digest
instead of sending it, and stops where the log ends. The task then waits for the same pending
calls and timers, whose replies and firings the framework delivers as usual. The SDK decodes
the state and checks the handlers, spawned tasks and task mode before writing files
or calling `restore()`. The hook runs under the restore's configuration (a derive's
`set_config`). If a task is open or queued, the SDK checks that the hook left the
state unchanged. It runs the open tasks again under their recorded configurations,
checks the state and switches the tasks to the restore's configuration.

**A snapshot is trusted input.** Restore starts only methods the class declares
for that kind of trigger. An input or timer must name the handler for that port
or timer. A spawn must name a method declared with `@sdk.task`. These checks
find code that no longer matches the snapshot and limit what the snapshot can
start to the declared entry points. The state and values in the snapshot are
still trusted input. Restore only snapshots whose source you trust.

The framework stores network exchanges of each open task separately from the
SDK task log. If another task or a plain handler shared an execution containing
those exchanges, capture succeeds but restore, derive and catch-up may refuse
with `network_restore_ambiguous`. Take a checkpoint between tasks. A changed
request or an unused reply when AWERE runs the task again gives `task_diverged`.

| Refusal | When |
|---|---|
| `task_diverged` | an effect from running the task again differs from the logged one (kind, port, value with object digests, `after`, timer, spawn target and value), the task waits for other calls at the end, or the handler returns or raises before the end of its log. The message names the handler, the task, its trigger, the effect index, the recorded and new effect (kind and port), and what differs: the first differing member (`after`: recorded 1/2 s, now 2 s, exact in seconds) or the pointer of the differing part of a value (`value` differs at /messages). Values are never printed, so a credential in a request cannot reach the message |
| `restore_changed_state` | a task is open or a trigger is queued, and `restore()` changed the state (a field, its class) or the content of its state files. The fix: derive from a checkpoint between tasks, or put the change in the configuration (read through `self.config`) |
| `task_changed_state` | running a task again changed `self.state` (a field, its class; as `restore()` returned it) or the content of its state files |
| `task_handler_missing` | the handler of an open or queued task is missing or is not asynchronous, the handler differs from the one declared for its input or timer, or a spawned method lacks `@sdk.task`. The SDK checks this before replacing files or calling `restore()` |
| `task_mode_changed` | the snapshot has queued triggers and the class is concurrent, or several open tasks and the class is serial |

**A discarded instance** (a restore elsewhere, the end of a run) drops its open tasks; they are
not cancelled, because their `finally` code would have nowhere to send its effects.
