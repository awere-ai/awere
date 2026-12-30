---
description: Look up the fields that describe evidence recorded by a component.
---

# Evidence records

Background: [Evidence and the journal](../guide/evidence/index.md)

Evidence is what your program writes down for later analysis. Use `ctx.evidence` to record it.

## Evidence

`ctx.evidence(record)` writes an observation for people and evaluators: plain data (numbers,
text, booleans, `None`, lists, and maps with text keys), with `sdk.Object`s anywhere in it. It
is a separate stream that no component receives. `ctx.evidence` is available
during `advance` and can wait for space in the evidence window. Evidence from a
failed execution is kept and can be identified by its execution's failure
record. A record that holds a granted credential is
refused. Read evidence back with `awere read evidence`, from a
run directory or a run export ([evidence and export](../spec/S8-observation.md)).

Specification — [S8 Observation](../spec/S8-observation.md)

## View formats

The name is yours: pick one you own, as you do for a schema id (`example.world`, `bob.chess-board`),
with ASCII letters, digits, `.`, `_` and `-`. Declare it once on the component
class, for example `views = (sdk.View("example.world", version=1),)`. In a
handler, emit a patch with `ctx.view(patch, format="example.world", sync=False)`.
Packing writes the declaration to the manifest. The format's author defines
the data and the meaning of its version.

`ctx.view(patch, *, format, sync=True)` takes any `JsonValue`. `sync` says that a reader can
start here: a **sync view** is a complete display state, and a view with `sync=False` is a **patch**
to the state that a reader has built from the views before it. That bit is all the framework reads.
What the data hold and how a patch applies are the business of your format; write them down for the
authors of viewers. The default is `sync=True`, so a component that always sends complete views needs
nothing else.

`ctx.view` is also on `sdk.TaskContext`, in the coroutine style. When a restore runs an open task again, the steps it already ran emit no views. The SDK refuses (`AuthorError`):

* a format the class does not declare;
* an object in the patch (put the data in the view itself; a view is not a way to ship files);
* a granted credential in the patch;
* a view larger than the connection's frame limit: send a smaller patch;
* a call outside an `advance` (for example in `initialize` or `snapshot`).

A host written without the SDK declares `views` in its manifest and sends the `view`
message of the [protocol](own-host.md).

## View retention

* **The framework stores it, or not.** It reads every view in every setting and decides afterwards.
  The user's setting `--views all|off|sync=K` decides what is kept: `off` nothing, and `sync=K` the
  `sync` views at least K logical seconds apart, per instance and format. Do not write code that
  depends on that setting; a component cannot read it, and a setting that should change what you do
  belongs in your configuration.
* **A view waits for its call.** It is stored only when the `advance` that emitted it commits. A call
  that fails, and a catch-up after a failure, leave no views; a retry that commits keeps its own.
  A view carries the position of that commit, not the time you emitted it.
* **A view is bounded.** One budget of 256 MiB per attempt holds all views from the moment they are
  read until they are written, with what the framework keeps about them. A view that does not fit
  is dropped, as is anything that cannot be written or flushed to disk. Views that name an execution
  the framework did not start, or that has ended, are discarded. Receiving views
  never waits for the disk writer. Sending and parsing them takes wall time,
  which can affect measured durations or a watchdog.
* **Gaps.** After any loss, the framework gives no patch of that stream (one instance and one
  format) to a reader until the next `sync` view, and that view carries `gap: N`, the number of
  views lost before it. A stream that ends in a gap ends with a line that says so. Every
  stream of a new attempt starts that way: its first views are patches, the reader has no frame, and so they are dropped
  and counted. So **make the first view of every stream a `sync` view**, and send one at a rate that
  lets a viewer join late and recover from a loss. A patch is for the time in between.
* **Timing.** The run records its view setting. At L2 the component
  cannot see whether it is watched. At `debug`, it can read view files.

Views live in `.awere/runs/<run id>/views/attempt-N/<instance>.jsonl`, outside the journal and in no
checkpoint, so replay, verification and restore never read them. They contain what you put in them;
treat them as the data of your component. An export made with `--views` takes the protection that
the run export requires.
