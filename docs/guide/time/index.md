---
seo_title: Logical time in runs
description: Use logical time to reason about how AWERE orders messages, timers and simultaneous inputs.
---

# Logical time

Every run has its own clock. **Logical time** starts at 0, is measured in
seconds and advances only where the model says that time passes. Unless a study
[measures real durations](#durations), it does not depend on the wall clock, and
a slow provider or a busy computer cannot change the order of events.

Messages, timers, checkpoints, evidence and the end of a run all carry logical
times.

## Positions and batches

An event is a timer that fires or a message that takes effect at a component.
Between events the clock jumps.

Each event has a **position** (*t*, *m*): a logical time and a **microstep**.
Microsteps keep cause before effect when no time passes. A component that
handles an event at (*t*, *m*) and answers without delay produces a message at
(*t*, *m* + 1). Components see the time, but not the microstep.

Everything a component receives at one position forms a **batch** and is
delivered in a single call.

<div class="awere-figure" role="img" aria-labelledby="logical-time-desc">
--8<-- "docs/assets/diagrams/logical-time.svg"
</div>

## Durations

A connection adds no delay. Time passes only through these sources:

| Source | Duration |
|---|---|
| Output | The `after` value the component passes, 0 by default |
| Timer | The time the component sets |
| Network request | Set by the route: a constant, a value from the service or a latency model, or the measured time |
| Measured component | The real time of each call |

Declared durations belong to the model and are the same on every computer.
Measured durations bring hardware and provider load into the result. A run that
uses them can be replayed from its record, but executing it again may give a
different result. Use them only when speed is the subject of the study.

## Order within a batch

AWERE orders the inputs in a batch by their original positions. For a tie
between senders it normally sorts them by a hash of the run seed, the receiver,
the original position and the sender’s name. The order is repeatable and stays
the same for the remaining senders when one is added or removed.
`options.same_instant_order` can put listed senders first.

Results should not depend on this order. If it matters who comes first, model a
delay. If the rules of the study give someone precedence, set an explicit
[priority](time.md#simultaneous-messages).

## Scheduling

The scheduler is conservative. It calls a component for an event only when no
earlier input can still reach that component. This limit is the component’s
**safe time**, computed from the pending events, the connections and the
lookaheads. All components whose next event lies before their safe time can run
in parallel.

The alternative is to run ahead and roll back when an earlier input arrives.
AWERE does not do this, because agents act on the outside world, and a paid model
request cannot be rolled back.

**Lookahead** is a component’s guarantee that an input at *t* causes no output
before *t* + *L*. A larger value allows more parallel work. The default is 0.
AWERE refuses an output that breaks the guarantee. Lookahead limits how fast a
component can react, so it is part of the model as well as a performance
setting.

## Rules for components

- Use a timer for anything that happens later in the model. Do not sleep or read
  the wall clock to decide it.
- A handler may wait for real work, such as a model request. With declared
  durations, the length of that wait has no effect on logical time.
- Take random choices from a seed in the component’s settings. The run seed only
  orders simultaneous messages.

## Precision

Logical times are exact rational numbers, stored as integer ticks. Set
`options.timebase` to choose the number of ticks per second. Otherwise
AWERE starts from 10⁹ and uses a finer grid if needed for declared durations.
Values off the grid round up to the next tick.

## Related ideas

AWERE is a [discrete-event simulator](https://en.wikipedia.org/wiki/Discrete-event_simulation)
whose components happen to be real programs. Safe time and lookahead come from
conservative parallel simulation, and running ahead with rollback is the
optimistic approach known as Time Warp. Fujimoto’s
[survey](https://doi.org/10.1145/84537.84545) covers both. A position is a tag
in [superdense time](https://www.lf-lang.org/docs/writing-reactors/superdense-time/),
as in Lingua Franca and Ptolemy II.

Logical time here is a simulated clock. It is unrelated to
[Lamport timestamps](https://en.wikipedia.org/wiki/Lamport_timestamp), which
order events in a distributed system without measuring durations.

## See also

- [Runs, attempts and checkpoints](../runs/index.md): a checkpoint is a consistent cut at one
  logical time.
- [The lock](../projects/lock.md) fixes the seed, the tick, the lookaheads and the route
  durations.
- [Reproducibility](../reproducibility/index.md): what declared time makes possible.
- [Time in components](time.md) and
  [Set logical durations for network exchanges](network-time.md): how to use it.
- [S4 Time and scheduling](../../spec/S4-time-and-scheduling.md): the exact rules.
