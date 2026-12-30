# Test routes and tasks in process

Give your code predictable replies from a fake service and inspect the requests it sends, all inside a Python test.

## Replace the network in a test

Pass `network=handler` to handle blocking and awaited `ctx.fetch` calls, including calls
from the httpx and httpx2 transports. The synchronous handler receives an `sdk.FetchRequest`
with the URL's host as `route`, an uppercase `method`, a `path` including any query string,
ordered `headers` after any credential placeholder placement, and a byte `body`. It returns an `sdk.Fetched`
or raises `sdk.NetworkError(code, status, network=None, *, resolved=None)`
to simulate a marked condition. Pass `resolved` by keyword.

```{.python}
--8<-- "docs/_snippets/guides/route_fake.py"
```

[Full tested example](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/route_fake.py)

The driver starts no mediator. Without a network handler, `ctx.fetch` uses the proxy named
by `HTTP_PROXY` or `http_proxy` and raises `ConnectionError` if neither is set.
Both the uninterrupted and the restored instance call the same handler
with `Driver(check_restore=True)`. A fake that pops its only reply will run
out on the second call. Make it return the same
answer for requests repeated during the comparison or when the SDK runs an open task again.

### Tasks

A component with [coroutine handlers](../time/tasks.md) runs in the driver unchanged: a `ctx.call`
appears in `requests` as a `Sent`, and `reply` answers it. The SDK's timers of tasks are not
among `timers`; `tasks` shows them instead. Each `TaskView` has `id`, `handler`, `trigger` (a
summary: `("input", port, input id, time)`, `("timer", name, key, time)` or `("spawned",)`) and
`waiting`, what an open task waits for (`("call", port, request id)`, `("timer", time)`); a
trigger that waits for the open task of a serial component is `queued`, with `id` `None`. The
reply to a call whose await was cancelled is not waited for: `reply` still accepts it, and the
SDK drops it.

Use the [coroutine chess agent](../time/tasks.md) in `chess.task_agent`.
This test answers both requests and checks the move.

```python title="tests/test_task_agent.py"
from awere_sdk.testing import Driver
from chess.schemas import AgentConfig, Answer, Ask, Board, Move
from chess.task_agent import Agent


def test_agent_asks_twice_and_moves() -> None:
    with Driver(Agent, config=AgentConfig(), check_restore=True) as d:
        d.inject(Agent.observation, Board(turn=0), at=0)
        d.run_until(1)
        (task,) = d.tasks
        (sent,) = d.requests(Agent.ask)
        assert task.waiting == (("call", "ask", sent.id),)
        d.reply(sent, Answer(text="e2e4"), at=1)
        d.run_until(2)
        (check,) = (
            request for request in d.requests(Agent.ask) if request.id != sent.id
        )
        assert check.value == Ask(prompt="check e2e4")
        d.reply(check, Answer(text="e2e4"), at=2)
        d.run_until(3)
        assert [out.value for out in d.outputs(Agent.move)] == [
            Move(source="e2", target="e4")
        ]
```

Enable `check_restore=True` to restore after every batch and compare
the effects with an uninterrupted instance. This catches changes that
become visible only after a task resumes.

- The component instance is replaced after every batch. A reference taken from `d.component`
  before a batch points to the discarded instance afterwards; read `d.component` again.
  `d.snapshot()` returns a decoded copy, so compare it with `==`, not with `is`.
- Each batch runs twice: on the restored instance and on the uninterrupted twin. A test double
  must answer a repeated batch the same way: no one-shot mocks, no counters that advance per
  call (a double that returns "first" once and "second" afterwards makes the twin differ).
- It compares effects and outputs (outputs, timers, end, waits and evidence), not author
  state. A nondeterministic value that stays in settled state, such as a timestamp or an id
  that no output, request or evidence record ever carries, passes: the comparison never sees
  it. Keep such values out of what the component sends, or compare `snapshot()` yourself.

See [driver coverage](../../reference/api/testing.md#driver-coverage) for what needs a full run.

- [Test a component through AWERE](integration-fixtures.md)
- [Test a credentialed route offline](offline-route-fixture.md)
- [Type-check component code](type-check-a-component.md)

Specification — [S2 §2.13](../../spec/S2-component-model.md#213-sdks-and-conformance), [S5 Host protocol](../../spec/S5-host-protocol.md), [S9 Containment](../../spec/S9-containment.md)
