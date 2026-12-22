---
description: Use the journal, trajectory and evidence views to inspect what happened during an experiment.
---

# Evidence and the journal

Every run records what happened, without any setting to switch it on. Four things
are easily confused:

| Term | What it is | Written by |
|---|---|---|
| **Journal** | All records of an attempt, in order | AWERE |
| **Trajectory** | What the run did: its messages, drops, changes of membership and ends, each at its logical position | Computed from the journals |
| **Evidence** | Observations that a component notes for later analysis | Components |
| **Views** | Display data for someone who watches the run | Components |

<div class="awere-figure" role="img" aria-labelledby="evidence-views-desc">
--8<-- "docs/assets/diagrams/evidence-views.svg"
</div>

## The journal

Each attempt has one journal. Records are only appended and never changed. Each is
linked to the one before by a hash, so a changed, missing or reordered record is
found when the run is exported or verified.

A result is recorded before its messages are delivered. AWERE’s own state,
such as pending messages and timers, changes only by applying a record. The same
records therefore always rebuild the same state, without running any component.
This is [replay](../reproducibility/index.md).

The journal keeps the full text of messages and network exchanges unless the lock
sets recording to `digest`. Digests save space but cannot be turned back into
content, so such a run cannot supply recorded replies and a failed component
cannot be caught up.

By default records reach the disk in batches. If the machine itself loses power,
the last batch may be missing. The setting `strict` writes every result to disk
before its messages are delivered, at the cost of speed. A crash of AWERE or of a
component loses nothing recorded in either mode.

## The trajectory

The trajectory leaves out everything that may differ between two equal runs, such
as the order in which processes were called. Two runs did the same if their
**trajectory digests** are equal. Timers, evidence, views and network exchanges
are not part of it.

After a restore the trajectory follows the latest attempt, and the earlier
attempts up to the checkpoints it continues from.

## Evidence

Evidence is for facts that no message carries, such as a score, a reason or the
internal state of a simulator. A component writes it during a call. It can be any
plain data and may include files as objects.

No component ever receives evidence. What you choose to note can therefore not
influence what the others do, and an evaluation can be written after the run.
Information that another component needs has to be sent as a message.

Two points matter for analysis:

- Evidence is a claim by its author. The journal shows that a component wrote it
  and when, not that it is true. Messages and network exchanges are observed by
  AWERE itself.
- Evidence is kept from all attempts and from failed calls. After a restore the
  same logical time can appear twice. [Count observations along the final trajectory](read-a-run.md#inspect-the-record)
  using the cuts and committed executions.

## Views

A view shows progress, for example the current position on a board. A **sync view**
is a complete picture, and the views after it may be patches. Views may be
dropped when too much arrives, or switched off. After a gap, the reader gets
nothing for that display until the next sync view.

This is the reason for two separate outputs. Evidence is never dropped, so it can
slow a component down. Views never make it wait, so nothing may depend on them.
They are outside the journal and all checks, and an export contains them only on
request.

With declared durations, the view setting does not affect results. If the run
measures real time, it can, like any other load on the machine.

## Reading a live run

A finished run and a running one are read with the same commands. A reader is a
separate process that opens the store for reading only. It cannot send anything to
the run, and components are not told that someone is watching.

## Related ideas

Rebuilding state from an ordered log is
[event sourcing](https://martinfowler.com/eaaDev/EventSourcing.html). AWERE
applies it to its own state and not to that of components, which are opaque and
saved as [snapshots](../state/index.md). Recording before acting is also the
principle of a [write-ahead log](https://en.wikipedia.org/wiki/Write-ahead_logging),
but a database can discard old entries, and the journal is kept as the scientific
record.

Sync views and patches relate like the complete and the predicted frames of
[compressed video](https://en.wikipedia.org/wiki/Video_compression_picture_types).

## See also

- [Write evidence and views](evidence-and-views.md) and
  [Read a run](read-a-run.md): how to use them.
- [Evidence records](../../reference/evidence-records.md): what a record may
  contain.
- [S7 §§7.5–7.8](../../spec/S7-persistence.md#75-history),
  [S4 §4.19](../../spec/S4-time-and-scheduling.md#419-the-trajectory) and
  [S8 Observation](../../spec/S8-observation.md): the exact rules.
