---
description: Follow a study through its runs, attempts and checkpoints to decide where to continue or branch.
---

# Runs, attempts and checkpoints

| Term | Meaning |
|---|---|
| **Experiment** | A directory with installed components, saved copies of run specs and change sets, and runs |
| **Run** | One execution of a [lock](../projects/lock.md), from a defined start. It has one id and one course of events |
| **Attempt** | One uninterrupted stretch of a run. The first starts fresh or at a derivation checkpoint. Each restore adds another |
| **Checkpoint** | The state of the whole run at one cut, from which it can continue |

## Attempts

Restore from a checkpoint after a crash or to revisit an earlier decision.
This starts a new attempt in the same run. Pausing and resuming keeps the current attempt.

Only the latest attempt counts from the checkpoint onward. Later records from
the previous attempt are **superseded**. They stay on disk but no longer count
toward the result when you [count evidence](../evidence/index.md).

## Checkpoints

AWERE takes checkpoints between calls. Each holds AWERE’s state, including
pending messages and timers, and one [capture entry](../state/index.md) per
live component. AWERE holds all undelivered messages, so none can be lost in
transit. Taking a checkpoint affects the run only if it
[measures real time](../time/index.md#durations).

A checkpoint marks [logical time](../time/index.md) in the simulated world,
independent of the wall clock. A scheduled checkpoint includes all events
strictly before that time. A restore resumes at that time.

Schedule checkpoints under `options` with `"checkpoints": ["15/4", "8"]`.
Each string gives a logical time in seconds from the start, as a whole
number or a fraction; a decimal such as `"3.75"` is refused. The listing
shows seconds, and the JSON form shows ticks, which are seconds times
`options.timebase`. At 10⁹ ticks per second these three values name the
same moment.

| Run spec | `awere read checkpoints RUN` | `cut.time` in the checkpoint JSON |
| --- | --- | --- |
| `"15/4"` | `3.75 s` | `3750000000` ticks |

`cp-2-3` means attempt 2, third numbered checkpoint of that attempt.

A **scheduled** checkpoint has one logical time for all components. One you
request during the run is taken at once, and components may then stand at
different times. Both are consistent: if a message has been received, it has also
been sent.

A checkpoint does not hold component code or images, which the lock names by
digest. It also cannot hold the state of live services. An entry for a component
without snapshot support reads `capture: none`. You can inspect the checkpoint.
Restore and derive refuse it with `snapshot_unavailable`.

Checkpoints are optional. A run without one can still be read, exported and
rerun.

## Restore, derive and rerun

<div class="awere-figure" role="img" aria-labelledby="run-timeline-desc">
--8<-- "docs/assets/diagrams/run-timeline.svg"
</div>

| | Restore | Derive | Rerun |
|---|---|---|---|
| Starts from | A checkpoint | A checkpoint | The beginning |
| Result | New attempt, same run | New run | New run |
| May change | Route sources, engineering settings or a repaired version of a component | Route sources, components, configuration and pending messages, and may inject messages | Route sources |
| Earlier continuation | Superseded | Stays valid | Stays valid |
| Records | The change set | Its origin: source run, checkpoint and change set | The run it repeats |

Use restore to continue after an interruption, derive to compare alternatives from
one point, and rerun to start from the lock again. An imported run can be derived from
or rerun, but not restored.

You can pause, checkpoint or stop a live run, but you cannot send it a message or
change its configuration. Make such a change in a new run. Derive
records it, and leaves the original for comparison.

Restore and derive check live requests with possible side effects after the
checkpoint, even when the new continuation uses recorded replies. They also
check package requests that may repeat at startup. Review any listed effects
before you [acknowledge them](../sandbox/recorded-replies.md#external-effects).
Each attempt's lock records its route sources. Rerun and derive default to live access
for real routes. Restore keeps the checkpoint's sources unless you
[change a route’s mode](restore-derive-rerun.md#replay-without-new-charges). A cached route goes live
on a miss. A recorded route stops the run on a miss.

## How a run ends

A run ends when the first of these happens:

- an instance marked `run_ending` ends;
- every instance has ended;
- nothing is left to do: no call is running and no message or timer is due;
- a limit in the lock is reached, such as a logical end time or a number of
  messages;
- you stop it.

The end record names the reason. If nothing was left to do, it also lists requests
that never got a reply, which often point to a deadlock in the model. Planning
gives a notice if a run has no limit and no instance that can end it. An attempt
can also end because of a [failure](failures.md).

## Related ideas

A checkpoint is a consistent global state in the sense of
[Chandy and Lamport](https://en.wikipedia.org/wiki/Chandy%E2%80%93Lamport_algorithm).
Their algorithm sends markers through the channels to find the messages in
transit. AWERE needs none, because every message passes through it.

Two runs derived from one checkpoint share their whole past. This reduces chance
differences between the arms, as
[common random numbers](https://en.wikipedia.org/wiki/Variance_reduction#Common_Random_Numbers_(CRN))
do in simulation. It is not the same method. After the checkpoint the arms share
random draws only if the components keep a seeded generator in their state and
use it alike. Replies of a live model are drawn anew, so compare several runs for
each arm.

## See also

- [Plan and run](plan-and-run.md), [Control a live run](control.md) and
  [Restore, derive and rerun](restore-derive-rerun.md): how to do it.
- [Apply a change set](apply-a-change-set.md): the changes each operation allows.
- [Watch a run in progress](watch-a-run.md) or inspect the result in [Read a run](../evidence/read-a-run.md).
- [Drive runs from Python](python.md) to automate a study.
- [Clean up an experiment](clean-up.md) to reclaim disk space.
- [S7 Persistence](../../spec/S7-persistence.md#73-identities),
  [S10 Run control](../../spec/S10-run-control.md) and
  [S4 §§4.11–4.12](../../spec/S4-time-and-scheduling.md#411-checkpoints): the
  exact rules.
