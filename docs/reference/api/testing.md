---
description: Use the Python test driver to send inputs to a component and check its outputs.
seo_title: Python testing API
---

# Testing

## In-process driver

With `check_restore=True`, the Driver compares portable values by
[S1 canonical bytes](../../spec/S1-data-model.md#14-canonical-encoding-awere-json-1).
It also compares object positions and the actual bytes of their objects.

::: awere_sdk.testing.Driver
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      merge_init_into_class: true

::: awere_sdk.testing.Snapshot
    options:
      show_root_heading: true
      show_root_full_path: false
      heading_level: 3
      show_signature: false
      members: false

::: awere_sdk.testing
    options:
      heading_level: 3
      members:
        - Emitted
        - Ended
        - Pending
        - Sent
        - TaskView

Use port declarations from the component class or its bases in the Driver and in scenarios. A matching wire name on another class does not identify the same port.

## Test experiments

::: awere_sdk.testing
    options:
      heading_level: 3
      members:
        - Packed
        - pack
        - scratch_experiment
        - assert_succeeded

## Driver arguments and methods

| Argument | Meaning |
|---|---|
| `config` | the configuration, an instance of the config schema class. A configuration is canonical JSON: the order of its maps is not kept (`self.config` holds the keys in canonical order), as under a host |
| `instance` | the instance name (default `"subject"`) |
| `timebase`, `start` | ticks per second (default 10^9), and the start time in seconds (default 0) |
| `credentials` | values by need name; any other need gets a synthetic value |
| `workdir` | the working directory (default: a new temporary directory, removed at `close`) |
| `data` | the data parts by entry name (default: the project's `data/<name>/`), copied to their mounts |
| `check_restore` | `True`: capture after every batch and continue with a restored instance, compared with an uninterrupted one |
| `network` | a handler for `ctx.fetch` requests |

| Member | What it does |
|---|---|
| `inject(Class.port, value, at=None, sender="test")` | deliver a value on an input port at `at` seconds (default: now). In a run and in `awere-sdk check`, an injection comes from `awere`: pass `sender="awere"` to test what the component does with it, for example that it does not direct a reply to the sender |
| `request(Class.serve, value, at=None, sender="test")` | send a request to a `Serve` port as `sender`; returns a `Sent` |
| `replies(sent)` | the component's replies to that request, as `Emitted` |
| `requests(Class.request)` | the requests the component made, as `Sent` |
| `reply(sent, value, at=None)` | answer one of them; a reply to a request that is not open (answered already, or never made) is refused with `sdk.AuthorError`, as is a second reply |
| `outputs(Class.port, to=None)` | what the component emitted on an output port, as `Emitted` (`time`, `value`, `port`, `to`); with `to`, the outputs directed to that receiver. The driver models no connections, so any receiver but `awere` passes here: an output directed to `awere`, which no connection can reach, raises `sdk.AuthorError` (`output_receiver_unknown`), as a run refuses it. The check of the run spec's connections belongs to `awere-sdk check` and to runs |
| `step()` | run the next due batch; `False` when nothing is due |
| `run_until(time)` | run every batch up to `time`; then `now` is `time` |
| `run(max_batches=10000)` | run until nothing is due or the component ended |
| `capture()`, `restored(snapshot, config=ABSENT)` | Capture a `Snapshot` or restore it in a new directory. Omitting `config` reuses the driver's current configuration. Explicit `None` supplies JSON null. The new driver keeps the input sequence and the component's request history. Use `restored.requests(...)` to list requests and `reply` to answer open ones. Closing the parent closes the restored driver too. |
| `snapshot()` | what a capture keeps now, as `restore()` receives it: the component's `snapshot()` (by default `self.state`), checked and encoded exactly as a capture does, and decoded again. Read-only: it changes neither the component nor the capture baseline. The result is a decoded copy: its objects are equal to the state's, not identical to them |
| `now`, `state`, `evidence`, `views`, `ended`, `timers` | the time, `self.state` (use `snapshot()` for what a capture keeps), the evidence records, the views emitted as `(format, sync, data)`, an `Ended` (`outcome`, `reason`, `time`) or `None`, and the pending timers by wire name (`name` or `name/key`) |
| `waiting` | what the component waits for after the last call: `None`, `"timers"` (`ctx.wake_on_timers`), or the `frozenset` of the request ids (`Sent.id`) whose replies it waits for (`ctx.wake_on_replies`) |
| `component` | the component instance, read-only (the driver owns it). With `check_restore=True` the instance is replaced after every batch: hold no reference to `d.component` across batches, read `d.component` again |
| `tasks` | the open tasks of coroutine handlers and the queued triggers, as `TaskView`s |
| `close()` | release the driver, its own working directory and the drivers that `restored` made; it is also a context manager |

## Driver coverage

The Driver captures declared snapshot and output directories after the
component capture. Restore installs them over fresh working data before
component restore, including in the after-each-batch check.

With `check_restore=True`, comparison distinguishes `true`, `1` and `1.0`
even inside outputs or evidence. Object positions and bytes must also agree.
`Driver.tasks` reports open tasks (`id`, `handler`, `trigger`, `waiting`)
and queued triggers (`queued`).

| Modelled | Not modelled |
|---|---|
| one instance, called through the host's engine; a batch per distinct time, with the due timers and the inputs of that time in seeded sender order (`seed=0` by default, microstep zero, optional `priority` senders first, injection order within a sender); `wake_on` holds, released into the batch of the reply or timer that ends the wait (S4 4.5.2); the SDK's completion steps (`after=`); every value encoded and decoded through its schema; capture and restore through the [state format](../sdk-state.md), files included; data parts copied to their mounts | other instances and connections; safe time, bounds, lookahead and the eager-advance policies; retries and failure classes; object transport (objects stay in memory); credential variation; the conformance checks |
