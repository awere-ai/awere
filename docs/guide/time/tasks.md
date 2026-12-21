# Tasks: the coroutine style

Write an `async def` handler to ask for a decision, wait for the reply
and act on it in one function.

```python title="src/chess/task_agent.py"
import asyncio

import awere_sdk as sdk
from chess.schemas import AgentConfig, Answer, Ask, Board, Move, Observation


class Agent(sdk.Component[AgentConfig, None]):
    lookahead = "1/100"
    observation = sdk.In(Observation)
    ask = sdk.Request(Ask, Answer)
    move = sdk.Out(Move)

    def initialize(self, ctx: sdk.Context, config: AgentConfig) -> None:
        return None

    @observation.handler
    async def on_observation(
        self, ctx: sdk.TaskContext, input: sdk.Input[Observation]
    ) -> None:
        if not isinstance(input.value, Board):
            return
        answer = await ctx.call(
            self.ask, Ask(prompt=f"turn {input.value.turn}"), after="1/100"
        )
        try:
            async with asyncio.timeout(30):  # logical seconds
                check = await ctx.call(
                    self.ask, Ask(prompt="check " + answer.text), after="1/100"
                )
        except TimeoutError:
            check = None
        if check is None or check.text == answer.text:
            text = answer.text
            ctx.emit(self.move, Move(source=text[:2], target=text[2:4]), after="1/100")
```

This agent uses the [chess schemas](../components/schemas-and-config.md#schema-classes).
Its requests and output each satisfy the [lookahead rule](time.md#react-then-return).

A trigger is an input on the handler's port, a firing of its timer, or a `ctx.spawn`. The
task's progress lives in the coroutine; what the component remembers between tasks stays in
`self.state`. While the instance lives, the coroutine stays suspended in memory and nothing is
run again. The `turn-based` example has the agent in both styles
(`TurnBasedAgent` and `TurnBasedTaskAgent`).

## The task context

Use `await ctx.call(...)` for a reply, `await ctx.sleep(...)` for an exact
logical delay and `ctx.spawn(...)` to start another task.

`ctx.spawn` starts only a method marked with `@sdk.task`: an `async def` method
that takes the context and one value. A port or timer handler cannot be spawned.

```python
@observation.handler
async def on_observation(
    self, ctx: sdk.TaskContext, input: sdk.Input[Observation]
) -> None:
    if isinstance(input.value, Board):
        ctx.spawn(self.note, input.value.turn)


@sdk.task
async def note(self, ctx: sdk.TaskContext, turn: int) -> None:
    await ctx.sleep(1)
    ctx.evidence({"turn": turn})
```

Use `sdk.httpx_transport(ctx)` with `httpx.AsyncClient` in a coroutine handler, and
`sdk.httpx_sync_transport(ctx)` with `httpx.Client` in a synchronous handler. Both
transports turn `sdk.NetworkError` into `httpx.ProxyError` caused by it. The
[network guide](../sandbox/routes-and-credentials.md) describes the charging and recording rules of each style.

Handlers are registered as before, with `@port.handler` and `@timer.handler`; a sync method
and an `async def` method are both accepted, and one component may have both.
See [request handlers](../components/component-handlers.md) for a port used
with both `ctx.request` and `ctx.call`.

An exception that leaves a task fails the call in which it surfaced, as a sync handler's does,
and `sdk.Fail` keeps its code and diagnosis. `initialize` and `restore` stay synchronous and
start no task: a task that should start at t0 is started by a timer that `initialize` sets. A
component with a coroutine handler does not override `advance` (the SDK's dispatcher runs the
tasks) and does not use `ctx.wake_on_*`: holding inputs while a task waits could hold its
reply as well.

## Time and waiting

Wrap requests in `asyncio.timeout` or `anyio.fail_after`. A client timeout
cannot fire behind a custom transport. Cancelling an await leaves the
request sent, and the SDK drops the eventual reply.

Leave a pending call or timer whenever the task suspends. Otherwise the
SDK has no way to wake it and fails the call. See [task context and
timer order](../../reference/api/components.md#task-context).

- [Schedule concurrent tasks and save their state](schedule-tasks.md)

Specification — [S2 Component model](../../spec/S2-component-model.md), [S4 Time and scheduling](../../spec/S4-time-and-scheduling.md), [SDK state format](../../reference/sdk-state.md)
