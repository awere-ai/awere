# Time in components

Set the delay before a message arrives. Choose whether time in the experiment depends on how long your code takes to run.

## React, then return

Act inside calls. Save inputs in state if you need them later and set
timers for future work. Keep component decisions independent of elapsed wall time, paths, credentials,
execution IDs and input IDs.

Pass `after` explicitly. It defaults to zero even with positive lookahead.
The SDK rounds a delay such as `"1/4"` up to ticks. See the [delay rules](../../reference/api/components.md#handler-signatures).

For example, a component with `lookahead = "1/100"` can answer an input explicitly:

```python
class Echo(sdk.Component[Config, None]):
    lookahead = "1/100"
    incoming = sdk.In(Text)
    outgoing = sdk.Out(Text)

    def initialize(self, ctx: sdk.Context, config: Config) -> None:
        return None

    @incoming.handler
    def on_input(self, ctx: sdk.Context, input: sdk.Input[Text]) -> None:
        ctx.emit(self.outgoing, input.value, after="1/100")
```

An input effective at 2 s then produces an output at 2.01 s. Omitting `after` would
produce it at 2 s and fail with `output_below_lower_bound`. A task that has already
slept to 2.01 s or later can instead emit with the default `after=0`.

## Simultaneous messages

To model precedence at the [same position](index.md#order-within-a-batch),
set `options.same_instant_order` in the [run spec](../projects/run-specs.md).
For example, process messages from `primary` before those from `backup`
at every receiver. Other senders follow in shuffled order.

```json title="Run spec excerpt"
{
  "options": {
    "same_instant_order": {
      "default": {"kind": "priority", "senders": ["primary", "backup"]}
    }
  }
}
```

To apply the rule only at `collector`, use this value instead. Other
receivers keep the default order.

```json title="Value of options.same_instant_order"
{
  "receivers": {
    "collector": {"kind": "priority", "senders": ["primary", "backup"]}
  }
}
```

A priority cannot move a later message ahead of an earlier one.
Use a delay to model a difference in arrival time.

## Randomness

Set `options.seed` to repeat AWERE’s ordering. For randomness inside a component, put a seed in the
component’s settings and use a local `random.Random`. For a sequence
of draws across calls, save the generator’s state or the position in
the sequence so a restore picks up at the next draw.

## Blocking on the real world

With declared durations, a provider call, subprocess or file read can
block without advancing logical time. Set the delay from the model or
configuration. Keep retries and backoff within the call time limit
(`watchdog.advance`, one hour by default). A retry in
your handler is separate from framework recovery.

Save any result needed after restore. An external service may give
a different answer next time, so leave `deterministic = False` unless
you can reproduce its inputs and replies. By default AWERE then leaves automatic call retry disabled. See [blocking calls and determinism](../../reference/api/components.md#blocking-calls-and-determinism).

Specification — [S4 Time and scheduling](../../spec/S4-time-and-scheduling.md)
