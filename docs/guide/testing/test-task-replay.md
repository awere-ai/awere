# Run and test an agent task

Check that an agent can pick up where it left off after AWERE saves an experiment and restarts it.

## A pydantic-ai agent as a task

A model client works on the task loop when every exchange is a call. The transport of an
`httpx` client awaits `ctx.call` for each request. Disable the OpenAI client's own retries
(`max_retries=0`: they back off with random jitter and read the wall clock). The pydantic-ai hook below runs its sync tools and functions inline instead of in worker threads
(`pydantic_ai._utils.disable_threads()`, the hook of its own Temporal integration):

```{.python}
--8<-- "docs/_snippets/guides/gateway_agent.py:transport"
```

```{.python}
--8<-- "docs/_snippets/guides/gateway_agent.py:pilot"
```

[Transport and handler fragments](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/gateway_agent.py)

To use the fragments, import `httpx`, `awere_sdk as sdk`, `pydantic_ai`,
`AsyncOpenAI`, `Agent`, `OpenAIChatModel` and `OpenAIProvider`. Supply the
port schemas (`HttpRequest`, `HttpResponse`, `Task`, `Result`), `PilotConfig`,
a `PilotState` with `turns` initialized to zero, and the `GATEWAY`, `MODEL`
and `TOOLS` settings.

pydantic-ai gives a tool call without an id from the model a random substitute id, which
reaches the next request: give the model's tool calls ids, or make the substitute
deterministic before it enters the next request.

### Faults of a custom transport, and task groups

Derive a transport fault that must end the task from `BaseException`.
The OpenAI client can wrap an ordinary exception as `APIConnectionError`
and retry it. Task groups in anyio and pydantic-ai can wrap a child’s
exception in a group. Re-raise SDK refusals, cancellations, divergence when running a task again and your own transport faults unchanged.

```python
from collections.abc import Iterator

import awere_sdk as sdk


class GatewayFault(BaseException):
    """A fault of the gateway that must end the task (not an Exception: openai would
    wrap it as a connection error)."""


def _leaves(group: BaseExceptionGroup) -> Iterator[BaseException]:
    for error in group.exceptions:
        if isinstance(error, BaseExceptionGroup):
            yield from _leaves(error)
        else:
            yield error


async def run_agent(agent, prompt):
    try:
        return await agent.run(prompt)
    except BaseExceptionGroup as group:
        for error in _leaves(group):
            # Not an Exception: cancellation, a divergence, GatewayFault; or an SDK refusal.
            if not isinstance(error, Exception) or isinstance(error, sdk.AuthorError):
                raise error from None
        raise
```

## Testing

Enable [`check_restore=True`](test-routed-code.md#tasks) to compare
each restored batch with an uninterrupted instance. Inspect `Driver.tasks`
for open tasks and queued triggers. See [comparison rules](../../reference/api/testing.md#driver-coverage).

`awere component check` needs nothing new: its captures at every boundary and its restore
points run open tasks again. A component whose tasks span many boundaries is better checked
with a larger `--restore-points`.

Specification — [S2 Component model](../../spec/S2-component-model.md), [S7 Persistence](../../spec/S7-persistence.md), [SDK state format](../../reference/sdk-state.md)
