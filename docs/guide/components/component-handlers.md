---
description: Implement the handlers that initialise a component, receive inputs and respond to timers.
---

# Implement component handlers

Register methods to handle messages and timers separately, or process a whole batch in one call.

## Handlers

Use `@declaration.handler` on the method for each port or timer.
Choose the [signature](../../reference/api/components.md#handler-signatures) for its declaration.

A handler may also be `async def`, with an `sdk.TaskContext`: each of its calls is a
[task](../time/tasks.md) that can `await ctx.call(...)`, `ctx.sleep(...)` and asyncio timeouts across
calls, instead of a state machine.

Every `In`, `Request`, `Serve` and `Timer` has exactly one handler (a `Request` used
only with `ctx.call` in a task needs none). An input carries `value`,
`port`, `sender` (the sending instance), `id`, `stamp` and `effective` (when it took effect, in
seconds). A batch runs the handlers of its timers first, then those of its inputs, in the
batch's order.

A component that needs the whole batch overrides `advance(self, ctx, batch: sdk.Batch)`
instead, and registers no handler. `batch.timers` and `batch.inputs` hold the events, and
`self.port.matches(item)` tells which declaration an item belongs to (it narrows the item's
type):

```python
def advance(self, ctx: sdk.Context, batch: sdk.Batch) -> None:
    for event in batch.timers:
        if self.flush.matches(event):
            ctx.emit(self.total, self.state.sum)
    for input in batch.inputs:
        if self.numbers.matches(input):
            self.state.sum += input.value
```

## Use the context

Use `ctx` for actions and values that vary by call, and read a declared data
directory's path from the declaration because it is fixed for the attempt.

Return the initial state from `initialize`. Set a timer there if the component
must act first, since it cannot emit until the first batch. Release resources
in `close(reason)`.

Pass bound declarations such as `self.port` to `ctx.emit`. A class attribute
or another component’s declaration fails the ownership check.
Follow the [lookahead rule](../time/time.md#react-then-return) when sending.
Give timers an explicit `after` or `at`.

Use framework identifiers such as the run ID only in logs and evidence. A run id changes between
runs, so including it in a prompt can change the model’s answer. Before renaming
an instance, check the [order of simultaneous messages](../time/time.md#simultaneous-messages).

## Fail a call

Raise `sdk.Fail(message, code=..., diagnosis=...)` to report a component error
with your own stable code and plain-data diagnosis. For other exceptions, AWERE
reports the exception type and text. See [handler errors](../../reference/api/components.md#handler-errors).

Specification — [S2 Component model](../../spec/S2-component-model.md), [S3 Ports and compatibility](../../spec/S3-ports-and-compatibility.md)
