# Tasks: restore and pitfalls

Diagnose a task that diverges on restore and limit how much work it
must repeat at the next checkpoint.

## How an open task is restored

On restore the SDK runs each open task again. The SDK answers completed awaits
from the log and compares effects by digest without sending them again.
The task then waits for its pending calls and timers.

For `task_diverged`, use the handler, effect index and field pointer in
the refusal to find the first difference. For state mismatches, check
writes before awaits and changes made in `restore()`. See the [task recovery checks](../../reference/sdk-state.md#task-recovery-checks).

With a rebind, the SDK runs the open tasks again using the new code.
If it reproduces the log, the snapshot is accepted and the change takes effect from the pending
await on. If it diverges, the snapshot is refused: restore with the code that made the
checkpoint, or **derive from a checkpoint between tasks** (for an agent, between turns) when the
change affects a task's executed part. A changed configuration needs neither: see
[configuration](schedule-tasks.md#configuration).

## The rules of a task

Use the context for I/O. Avoid threads, asyncio subprocesses and
cross-task wakeups. A blocking process call inside the sandbox is allowed.
See the [task loop restrictions](../../reference/api/components.md#task-loop-restrictions).

Running the task again catches only differences that change an effect before its pending await. A
value that differs later is accepted at the restore and then makes the run continue
differently. So these are the rules authors keep, and [the test
driver](../testing/test-routed-code.md#tasks) and conformance find their violations:

- no wall clock (`time.time`, `datetime.now`) and no global `random`: seed a local
  `random.Random` from the configuration or the trigger;
- no `uuid.uuid4`, `uuid7` or `os.urandom` in what the task sends;
- no library retries with jitter: retries belong to a gateway, or to author code with a seeded
  `Random`;
- no iteration over sets ordered by `id()`, such as the `done` set of `asyncio.wait`;
- no module globals that change between calls;
- no blocking I/O in code that runs inline (`run_in_executor`): it cannot be refused.

## Continue-as-new

A long task's log grows with every await. **Continue-as-new** is `ctx.spawn(self.loop, carry)`
followed by `return`: the old task closes and its log is dropped, and a new task starts with
`carry` as its trigger. When the SDK runs the task again, it checks the recorded
`spawn` effect and skips sending it again. Declare `loop` with `@sdk.task`
so the SDK can start it from `ctx.spawn` and resume it from a snapshot.

```python
    @sdk.task
    async def loop(self, ctx: sdk.TaskContext, carry: Progress) -> None:
        for _ in range(100):
            carry = step(carry, await ctx.call(self.ask, next_question(carry)))
        ctx.spawn(self.loop, carry)  # continue as new: a log of at most 100 replies
```

- [Run and test an agent task](../testing/test-task-replay.md)

Specification — [S2 Component model](../../spec/S2-component-model.md), [S7 Persistence](../../spec/S7-persistence.md), [SDK state format](../../reference/sdk-state.md)
