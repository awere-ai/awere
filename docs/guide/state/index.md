---
description: Choose how a component stores its state, reads input data and records outputs that can be shared.
---

# State and data

The **state** of a component is what it must carry from one call to the next. A
**snapshot** is that state, saved at a checkpoint. A restored component starts in
a new process and has only its snapshot, its configuration and fresh copies of
its data, so anything else it knew is gone.

## Who keeps what

| Information | Kept by | After a restore |
|---|---|---|
| Pending messages, timers, group membership | AWERE | As at the checkpoint |
| The component’s own state | The component, in its snapshot | As captured |
| Declared snapshot directories | AWERE, with the snapshot | As captured |
| Configuration | The [lock](../projects/lock.md) | From the lock of the new attempt |
| Packaged and bound data | The package, the experiment or a host path | Provided again |
| Other files in the working directory | Nobody | Gone |
| Clients, caches, open connections | Nobody | Rebuilt by the component |

Timers and pending inputs belong to AWERE. Do not save them again.

## The rule

A snapshot must hold everything that the component’s future depends on. AWERE can
ask for it between any two calls, and the component must be able to give it.

For example, an agent must not propose a day twice:

```python
self.state.rejected.append(day)  # in the snapshot
self.rejected.append(day)  # lost in a restore
```

With the second line a run from the start looks correct, because the list builds
up again. After a restore the list is empty and the agent proposes Monday once
more. AWERE cannot detect this: it stores a snapshot without interpreting it.
[Test the restore](../testing/test-a-component.md) of every component that has
state.

In the Python SDK the state is `self.state`. Every other attribute is transient
and has to be set in both `initialize()` and `restore()`. Override `snapshot()`
if the state has to be computed at the moment of capture. It must not change
anything, because a run with checkpoints has to behave like one without. The
state can be built from dataclasses, the usual Python containers, bytes and
references to files; the [state format](../../reference/sdk-state.md) lists the
types. A value that could not be restored exactly is refused at capture.

If a component cannot save its state, declare `restorable = False`. Its runs can
be recorded and replayed, but not restored or derived from a checkpoint.

## Why the component writes its own snapshot

AWERE could save an image of the whole process instead. Such an image is complete
inside the sandbox, but it is tied to the kind of machine and contains the
code. A snapshot written by the component is portable data, can be read by a
fixed version of the component, and can be combined with a new configuration. The
cost is that its completeness rests on the author. This release supports only
snapshots written by the component.

## Restoring

AWERE starts a new process, provides the data, writes the saved files back and
calls `restore()` with the snapshot and the current configuration.

A component may refuse a snapshot and give a reason. The attempt is then
[held](../runs/failures.md#holds). AWERE does not fall back to `initialize()`,
because the run would go on with a component that has forgotten its past. The
SDK’s default `restore()` refuses a snapshot taken under a different
configuration. A component that can apply the change overrides it.

[Tasks](../time/tasks.md) that wait in the middle of a coroutine are restored by
running them again with the recorded results of their earlier waits.

## Files and data

A **data entry** is a directory that the component needs. It is packaged with the
component or, if declared as bound, chosen in the run spec. Writable entries are
fresh copies in every attempt, and AWERE does not record changes to them. A bound
entry is read-only, which is enforced at L2 and not at `debug`.

A **snapshot directory** is saved with the snapshot and restored before the
component starts. An **output directory** holds results. AWERE reads it when the
instance ends, and at checkpoints too if the component supports snapshots.

Large state is cheap to save repeatedly: parts that have not changed since the
last checkpoint are stored once.

## Checking completeness

[Conformance checks](../testing/index.md#the-component-check) capture a component, restore it and
compare the two. This finds many omissions, but only those that matter in the
tested scenario.

## Related ideas

[CRIU](https://criu.org/Main_Page) saves a running process from outside, as an
image of the kind described above. Stream processors such as
[Apache Flink](https://nightlies.apache.org/flink/flink-docs-stable/docs/concepts/stateful-stream-processing/)
save the declared state of operators together with their position in the input,
which is closer to AWERE. [Temporal](https://docs.temporal.io/workflows) rebuilds
a workflow by running its code again against the recorded history. AWERE uses
that method only for open tasks, and for a component without snapshots that has
to recover within its own run.

## See also

- [Restore a component and evolve its state](restore-component-state.md): change the code or the
  configuration between checkpoints.
- [Files and directories](files-and-directories.md),
  [Capture snapshot and output directories](snapshot-and-output-directories.md) and
  [Data entries and mounts](packaged-data.md): how to declare each kind.
- [S2 §2.7](../../spec/S2-component-model.md#27-capture-and-restore) and
  [S7 §7.11](../../spec/S7-persistence.md#711-checkpoints): the exact rules.
