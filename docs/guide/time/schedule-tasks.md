# Schedule concurrent tasks and save their state

Choose whether triggers queue or start concurrent tasks. Keep state
changes safe to repeat after restore.

## Serial and concurrent tasks

The class keyword `tasks` says how tasks run:

```python
class Agent(sdk.Component[AgentConfig, AgentState], tasks="concurrent"):
    observation = sdk.In(Board)
```

By default one task runs at a time and new triggers queue. With
`tasks="concurrent"`, tasks start as they are triggered and interleave at
their awaits. See the [scheduling rules](../../reference/api/components.md#task-scheduling).

Coordinate through `self.state` and handlers. Sharing an asyncio lock,
event, queue or future across tasks raises `sdk.AuthorError`. The SDK
cancels any child tasks still running when the handler returns.
See [scheduling and cleanup](../../reference/api/components.md#task-scheduling).

## State

Read shared values at the start and write them after the last await.
A restore runs the completed part again against the captured state and
files. Incrementing a counter or appending to a file before an await
would apply twice. Even assigning a computed value can overwrite a newer
write by another task. Repeat assignments only to fields or files you
alone write while the task is open.

Running the task again must leave the restored state and files unchanged. The SDK
can detect a changed result but cannot check every dependency of a read.
Use serial mode when another handler could change a value you rely on.

```python
    @observation.handler
    async def observe(self, ctx: sdk.TaskContext, input: sdk.Input[Observation]) -> None:
        count = self.state.count + 1  # read at the start
        await ctx.sleep("1/4")
        ctx.emit(self.action, Action(action=count, observed=input.value.turn))
        self.state.count = count  # written at the end
```

## Configuration

Read settings through `self.config`. A derive can change configuration
while a task is waiting. The SDK runs the earlier steps again with the settings they had. A local variable keeps its old value across the await. A fresh
read sees the new configuration.

While a task is open or a trigger queued, `restore()` must preserve the state
class, values and file contents. Otherwise local variables could silently
change. To change state, derive between tasks. See the [configuration
and restore checks](../../reference/sdk-state.md#task-configuration).

```python
    @task.handler
    async def on_task(self, ctx: sdk.TaskContext, input: sdk.Input[Task]) -> None:
        model = self.config.model  # kept: this task asks the same model throughout
        first = await ctx.call(self.ask, Ask(model=model, prompt=input.value.prompt))
        # After a derive that changed the timeout, this await uses the new one.
        async with asyncio.timeout(self.config.timeout):
            check = await ctx.call(self.ask, Ask(model=model, prompt=first.text))
```

See [Tasks: restore and pitfalls](task-replay.md) to diagnose a restore that diverges.

Specification — [S2 Component model](../../spec/S2-component-model.md), [S4 Time and scheduling](../../spec/S4-time-and-scheduling.md), [SDK state format](../../reference/sdk-state.md)
