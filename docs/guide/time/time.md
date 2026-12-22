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
configuration.

AWERE passes upstream HTTP 429 and 5xx replies to the handler without retrying
the request. Put any retries and backoff in the handler. With declared time,
a wall-clock wait in the handler uses no logical time. The exchanges themselves
follow the [network duration rules](network-time.md). Keep the whole call,
including all waits, within `watchdog.advance` (one hour by default).
For framework recovery after a failed component call, see
[Failures and holds](../runs/failures.md#retries).

AWERE journals each request attempt as a separate exchange. With full message
recording, matching repeated requests can consume separate recorded replies in
order. Each admitted live attempt uses one request from the per-source, per-route
limit for the run, including across attempts. Live request and reply bodies count
toward the byte limit. Replay and recorded replies use neither quota.
See [network limits](../../reference/network-limits.md#limits).

Save any result needed after restore.

A component that reaches services only through its declared routes can declare
`deterministic = True`, also when it calls a model: AWERE records each reply and
treats it as an input. Keep wall-clock times and the length of a wait out of its
outputs and state. Leave `deterministic = False` if its results depend on anything
else from outside, such as a clock, a direct connection or a program whose output
can vary. AWERE then does not retry a failed call. See
[blocking calls and determinism](../../reference/api/components.md#blocking-calls-and-determinism).

Specification — [S4 Time and scheduling](../../spec/S4-time-and-scheduling.md)
