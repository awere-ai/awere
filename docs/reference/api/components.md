---
description: Look up the component methods and context objects used during a turn.
---

# Components and context

## Component lifecycle

::: awere_sdk
    options:
      heading_level: 3
      members:
        - Component
        - Batch
        - TimerEvent
        - Input
        - Pending
        - Reply
        - Requested
        - Fail
        - Refuse
        - AuthorError

## Handler contexts

::: awere_sdk
    options:
      heading_level: 3
      members:
        - Context
        - TaskContext

## Lookahead and output delays

`ctx.emit`, `ctx.request`, `ctx.reply` and task `ctx.call` default
`after` to zero. At an input's effective time, its output floor is that
time plus the component's lookahead. Timers keep their inherited floor, and
a batch uses the minimum of its items' floors. Pass an `after` delay of at
least `max(0, floor - ctx.now)`. A task that has waited past the floor may
use the default zero. A reply is a new input with its own floor.

For example, with `lookahead = "1/100"`, use
`ctx.emit(self.out, value, after="1/100")` to react to an input effective
at 2 seconds with an output at 2.01 seconds. The default delay would stamp
that output at 2 seconds and violate the floor. `ctx.end` is exempt from
lookahead and also defaults to zero delay. Setting a timer requires an
`after` or `at` time. See [S4 §4.4.1](../../spec/S4-time-and-scheduling.md#441-lookahead-and-floors).

For a class with `duration_source = "measured"`, the SDK implements delayed
work with completion timers. The framework measures the call and assigns
its end and output positions. See [S4 §4.8](../../spec/S4-time-and-scheduling.md#48-measured-components).
The SDK uses the `~step-` prefix for completion timer ids.

## Handler signatures

| Declaration | Handler |
|---|---|
| `In[T]` | `(self, ctx: sdk.Context, input: sdk.Input[T]) -> None` |
| `Request[Q, R]` | `(self, ctx, reply: sdk.Reply[R]) -> None`; `reply.request` is the `sdk.Pending` it answers, with its `tag` |
| `Serve[Q, R]` | `(self, ctx, request: sdk.Requested[Q, R]) -> None`; answer it with `ctx.reply(request, value)` |
| `Timer` | `(self, ctx, event: sdk.TimerEvent) -> None`; `event.timer`, `event.key` and `event.time` |

`sdk.Input[T]` has `value`, `port`, `sender`, `id`, `stamp` and `effective`.
`sender` is the sending instance's name or dynamic instance ID. For an
injected input it is `awere`. `stamp` is the message timestamp and
`effective` is the delivery time, both in logical seconds.

| Method | When |
|---|---|
| `initialize(ctx, config) -> State` | the run starts (required). Return the initial state. Set zero or more timers. Initialization emits no outputs. An input may trigger the first call. `config` is an instance of the config schema class |
| the handlers, or `advance(ctx, batch)` | a batch: the due timers and the inputs |
| `restore(ctx, config, state, *, previous) -> State` | a run continues from a snapshot; see [SDK state](../sdk-state.md) |
| `snapshot() -> State` | a capture: return the state to keep (default `self.state`); free of side effects, see [SDK state](../sdk-state.md) |
| `close(reason)` | the instance is closed; release what it holds |

Use either declaration handlers or a custom `advance(ctx, batch)`. Keep
persistent author state in `self.state` and rebuild transient attributes on
initialize or restore. The SDK rounds author durations up to ticks, stops
work at the bound, returns on an output or end, and reasserts the pending
`wake_on` on return.

For cross-field validation, implement a pure `Component.check_config(config)`
hook. It receives the decoded current configuration, without a context, before
initialization or before the SDK writes snapshot files on restore. Raise
`sdk.Invalid(pointer, message)` with a JSON pointer. Initialization reports
`component_error` with code `config_check_failed` and a diagnosis with the
pointer and message. Restore returns a refusal with the message.

Use bound declarations such as `self.port` and `self.timer` with `ctx`.
Initialization, advance and restore can read the clock, instance, directories,
network bindings and granted credentials.

- Initialization can set timers and cancel timers it just set.
- Advance can use all the effects below, including outputs, waits and evidence.
- Restore resumes the timers held by the checkpoint. Use the hook to rebuild
  state. The SDK discards timer changes and other reactions from this hook.
  Evidence and views require an advance.

| Call | Effect |
|---|---|
| `ctx.emit(self.port, value, after=0, to=None)` | send a value on an output port, `after` seconds from now; with `to`, [only to that receiver](#directed-outputs) |
| `ctx.request(self.port, value, tag=None, after=0)` | send a request. A tag containing a granted credential raises `sdk.AuthorError` before the SDK assigns an ID. The call returns an `sdk.Pending`, which the state may keep. The reply reaches the `Request`'s handler |
| `ctx.reply(request, value, after=0)` | answer a request that a `Serve` handler received |
| `ctx.set_timer(self.timer, after=...)` or `at=...` | set a timer; setting it again replaces it. `key="..."` sets one keyed instance of the timer (its wire id is `name/key`), so one declaration serves many timers |
| `ctx.cancel_timer(self.timer, key=None)` | cancel a timer |
| `ctx.wake_on_replies(*pending)`, `ctx.wake_on_timers()`, `ctx.wake_on_any()` | hold other inputs until a reply arrives, or until the next timer batch; `wake_on_any` ends the wait. The SDK declares the protocol feature `wake_on`. `wake_on_timers` ends when one of your own timers fires, but held inputs are also released with a batch that only the SDK's completion timers (for `after=` outputs) make due, so you may receive inputs while the wait is set |
| `ctx.end(outcome, reason="", after=0)` | end this component. A component that the run spec marks `run_ending` ends the run |
| `ctx.evidence(record)` | write an evidence record; see [evidence records](../evidence-records.md#evidence) |
| `ctx.view(patch, format=, sync=True)` | emit a view of a declared format; see [view formats](../evidence-records.md#view-formats) |
| `ctx.insecure_credential(self.need)` | the plaintext value of a declared need of the use `insecure_plaintext`, granted by the run spec |
| `ctx.fetch(method, url, headers=None, body=None)` | a blocking, marked, untagged HTTP exchange in a synchronous handler, returning `sdk.Fetched`; in a coroutine handler, `await ctx.fetch(...)` takes a tagged reply. See [network clients](network.md) |
| `ctx.now` | the logical time of this call, in seconds. A handler may block on the real world (a provider call with retries, a subprocess); wall time does not move it under declared durations |
| `ctx.instance` | this instance's name in the run spec (a dynamic instance's `<group>-N`). It is causal (it feeds the tie shuffle, so renaming an instance can change a run), and the same after a restore or a derive |
| `ctx.scratch` | the attempt's working directory, private to the instance; it holds the data mounts |
| `ctx.workspace` | the workspace directories granted to the component, by name |

## Directed outputs

`to` is an instance name, or a dynamic instance id as `DynamicInstanceAdded.instance` and `Input.sender` give it. Any
plain output port may be directed; a request, a reply and a dynamic-instance port may not. Time and order
do not change: a directed input has the position, id and batch order it has under fan-out, and a
dynamic instance with no input is simply not called.

- A receiver with no connection from the port fails the call as a protocol violation
  (`output_receiver_unknown`). So does `to=input.sender` on an injection, whose sender is `awere`: a
  handler that can be injected checks `sender`.
- A dynamic instance of a connected group that is not active at the output's position does not receive
  it, as under fan-out. An id that never comes to exist stays silent: the output record holds
  `receiver` and no delivery.
- `max_messages` counts one per output, so one broadcast replaced by N directed outputs counts N.
- A parallel tap on the port sees undirected outputs and those addressed to it, nothing more: a
  monitor that guards the port gets its own emit or its own port. Evaluators read the export,
  which holds every output.

## Handler errors

| Exception | Meaning |
|---|---|
| `sdk.Fail(message, code=None, diagnosis=None)` | fail the call on purpose, with a stable code and your own diagnosis |
| `sdk.Refuse(reason)` | raised by `restore`: refuse the snapshot; a normal answer |
| `sdk.AuthorError` | the component broke the SDK's contract (a missing handler, a port of another component) |
| `sdk.SchemaError` | a value does not conform to its schema, or a schema class has no form in the schema language; a subclass of `AuthorError` |

## Blocking calls and determinism

With declared durations, a handler may block on something outside the run, such as a provider call with its retry
backoff, a subprocess, a file.
The clock stands still while the handler runs, however many seconds of wall time it
takes, and the component's reaction takes the logical time that it declares with `after=`.
So:

* **Durations come from the model or the configuration.** Take the time a reaction
  takes in the model from the configuration (for example a `latency` member of the
  config) or from the model of what is simulated, never from a wall clock read inside
  the handler: the wall time of one execution is not the same in the next, and a result
  must not depend on it.
* **Determinism depends on how it reaches the outside.** Replies that arrive through a declared
  route count as inputs, so a component whose requests all use routes can declare `deterministic = True`.
  Anything else from outside, such as a clock, a direct connection or a program whose output can vary, makes it
  nondeterministic (`deterministic = False`, the default). Re-executing the journaled inputs
  then asks the real world again, which may answer differently, so the determinism check and
  the comparison of results do not apply to it (the snapshot checks still do; see
  [conformance](../conformance-scenarios.md), which also says how to state that the component is
  deterministic on a scenario). A component that is not deterministic also gets no automatic catch-up or
  retry (S2 2.3).
* **Keep the wait bounded.** The call is still a call: the instance's `watchdog` limit
  for `advance` (one hour by default) ends a handler that never returns, and the failure
  is reported at the component's boundary. Retry and backoff inside the handler belong to
  the component and are not the framework's `retry`.
* **Keep what you need in the state.** Nothing that the handler learned from the real
  world lives outside the snapshot: a restored component continues from its state, and
  the World it called is not restored with it.

## Task context

A coroutine handler or a method declared with `@sdk.task` receives an `sdk.TaskContext`: every member of `sdk.Context` except the
waits `wake_on_replies`, `wake_on_timers` and `wake_on_any`, which a task expresses with
`await`, and these:

| Member | Meaning |
|---|---|
| `await ctx.call(port, value, after=0)` | send a request and wait for its reply value |
| `await ctx.sleep(duration)` | wait `duration` logical seconds, exactly (in ticks) |
| `ctx.spawn(self.method, value)` | Start a task on this instance. Declare the method with [`@sdk.task`](declarations.md#spawned-tasks). Its trigger is a value in the state format without file or directory references. |
| `ctx.now` | the batch time of the segment that is running: the time of the trigger, or of the await that resumed the task |
| `await ctx.fetch(method, url, headers=None, body=None)` | send a marked, tagged HTTP request and take its reply as `sdk.Fetched`; synchronous `sdk.Context.fetch` blocks and is untagged |

Tasks run on the SDK's own event loop, an `asyncio` loop without a selector, so asyncio
library code works: `asyncio.gather`, `TaskGroup`, `timeout` and `wait_for`, anyio on its
asyncio backend, and httpx with a custom transport.

- **Logical time.** `loop.time()` is the logical time of the running segment, in float
  seconds. It is exact in ticks up to 2^53 ticks: about 104 logical days at the nanosecond
  timebase; beyond that `call_later` rounds to the nearest tick, deterministically, while
  `ctx.sleep` stays exact.
- **Timers.** `asyncio.sleep`, `timeout`, `wait_for` and anyio's `sleep` and `fail_after` set
  timers of the task. A timer still pending at the end of an item becomes a timer of the
  framework (`~task-<task>-<number>`), so it enters safe time and is journaled; it changes the
  trajectory only if it fires. A timer set and cancelled within one item stays local. Timers
  due at one tick fire as asyncio fires them, in the order they were set: by task, then by
  number (`~task-1-2` before `~task-1-10`).
- **Only asyncio and anyio timers wait.** An httpx client's timeout is enforced by its
  transport, so behind a custom transport it never fires, logically or otherwise. Use
  `asyncio.timeout` (or `anyio.fail_after`) around the await instead.
- **A cancelled call.** When the await of a `call` is cancelled (a timeout), the request has
  been sent and its reply still comes. The SDK drops that reply by its request id: it is not
  logged and not an error.
- **Deadlock.** A task that, after an item, waits for nothing the SDK can deliver (no pending
  call or timer) fails the call: `task N of on_x waits for nothing that can arrive`.

## Task scheduling

- `tasks="serial"`, the default: at most one task is open. A trigger that arrives while one
  is open waits in the SDK state, in order, and starts when the open task returns, at that
  batch time. A spawned task waits in the same queue. Sync handlers are never queued.
- `tasks="concurrent"`: each trigger starts its task at once, and tasks interleave at their
  awaits.

A subclass that does not name the mode keeps its component base's. The mode is no attribute
of the class, so a port or an attribute may be named `tasks`.

Tasks are independent in both modes. A task is a tree of asyncio tasks, the handler's
coroutine and what it creates, and it is woken only by its own awaits: an `asyncio.Event`,
`Lock`, `Queue` or future shared between tasks, or set by a sync handler, is refused with
`sdk.AuthorError` ("tasks are independent"). Coordinate through `self.state` and handlers, or
make the component serial. When a handler returns, the asyncio tasks it left running are
cancelled within the same item, in the order they were created; what their cleanup does is
checked like the rest of the item.

Serial tasks start queued triggers in arrival order at the logical time
the previous task finishes. Spawns enter the same queue in issue order.
A chain of immediate completions or spawns uses a bounded Python stack.
Keep long-lived state as data. The SDK restores an open task by replaying
the trigger and recorded replies, checking effects against the saved prefix
without sending those effects again. Task replay emits no views. Use
[task recovery checks](../sdk-state.md#task-recovery-checks) to test this
behaviour, and continue-as-new to keep long task histories bounded.

## Task loop restrictions

The SDK refuses what it can see, with `sdk.AuthorError`:

- I/O on the loop: sockets, `create_connection`, servers, name resolution, pipes,
  subprocesses and signal handlers ("a task does no I/O: use ctx");
- threads: a thread started while the loop runs, and `call_soon_threadsafe` from another
  thread ("a task uses no threads"). `run_in_executor`, and so `asyncio.to_thread`, runs the
  function inline at once, which is deterministic;
- waking another task.

A blocking process call from a task, such as `subprocess.run` or `Popen.communicate`, is
allowed, since a component may start processes in its own sandbox under [S9 §9.4.3](../../spec/S9-containment.md#943-level-independence-and-the-component-environment); what is refused is
asyncio's subprocess and pipe APIs on the loop (`asyncio.create_subprocess_exec`,
`create_subprocess_shell`, `connect_read_pipe`, `connect_write_pipe`).
