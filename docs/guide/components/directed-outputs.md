# Send directed outputs

Send each player a private message, such as a hand of cards, while keeping the other players' hands hidden.

## One observation per instance

Pass `to=` to `ctx.emit` for each intended recipient.

```python
@tick.handler
def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
    for instance in self.state.instances:  # from `DynamicInstanceAdded.instance`
        ctx.emit(self.observation, self.view_of(instance), to=instance)


@action.handler
def on_action(self, ctx: sdk.Context, input: sdk.Input[Action]) -> None:
    ctx.emit(self.result, self.apply(input.value), to=input.sender)
```

Use an instance name or a dynamic id from `DynamicInstanceAdded.instance`
or `Input.sender`. Direct only plain outputs. Check the sender before replying
to an injected input, because the injector `awere` has no return connection.

Each directed output counts as one message against the run's `max_messages`
limit. Replacing a broadcast with N directed outputs counts N. A monitor needs its own
emit or port to see the same data. The export still contains every output.
See [delivery and refusal rules](../../reference/api/components.md#directed-outputs).

Specification — [S2 Component model](../../spec/S2-component-model.md), [S3 Ports and compatibility](../../spec/S3-ports-and-compatibility.md)
