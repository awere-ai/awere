# Failures and holds

AWERE is strict about validity and forgiving about engineering. Every refusal and
every failure has one of two classes:

- **Validity**: if AWERE went on, a conclusion drawn from the run could be wrong
  or impossible to reproduce. It is never retried or overridden by resuming.
- **Engineering**: everything else, such as a crash, a missing sandbox or a full
  disk. The experiment itself is sound and can often go on once the cause is
  fixed.

<div class="awere-figure" role="img" aria-labelledby="validity-desc">
--8<-- "docs/assets/diagrams/validity.svg"
</div>

## Refusals

A **refusal** is an operation that AWERE does not carry out. It says what was
stopped, why, and what would fix it, and it has a stable code and a class. Most
refusals happen at planning, before anything has started. A refused command leaves
a live run as it was.

## Failures

A **failure** is a call, a process or a framework operation that did not complete
as required.

| Class | What was observed |
|---|---|
| `component_error` | The component reported an error |
| `watchdog_timeout` | A call exceeded its real-time limit |
| `host_lost` | The process disappeared |
| `launch_failure` | The process could not be started |
| `protocol_violation` | The component broke a rule, for example with an output that does not fit its schema |

A protocol violation is a validity failure, and so is a package whose digest does
not match. The others are engineering failures. The result of a failed call is
never committed, so other components never see part of it. Its failure record and
any evidence it wrote are kept.

The class says where a failure was seen. AWERE does not decide whose fault it was:
a timeout may come from a slow provider, a bug or an agent that stalls on purpose.

Some things that look like failures are results. A bad move by an agent, a denied
or failed network request and a halt by a monitor are events in the run, and the
components deal with them. If a component raises an error because of such an event,
that is a failure.

## What happens next

The run spec’s `failure_preset` decides:

| Preset | Engineering failure | Validity failure |
|---|---|---|
| `hold` (default) | Retry if allowed, then hold | Hold |
| `unattended` | Retry if allowed, then hold for 15 minutes, then end as failed | End as failed |
| `strict` | End as failed | End as failed |

A `recording_miss` ends the attempt as failed under every preset. It creates no
retry, hold or failure-boundary checkpoint.

## Retries

For repeats of a provider request inside a handler, see
[retries and backoff in a handler](../time/time.md#blocking-on-the-real-world).

A retry starts a new process for the failed component, brings it back to its last
committed call, and repeats the failed call. Only that component is touched. To
bring it back, AWERE restores its last snapshot, or starts it afresh if it has
none, and runs its subsequent calls again with the inputs recorded since then. If the results differ from the
record, the component is not deterministic after all, and the run holds.

A call is retried automatically up to three times. There is no automatic retry

- for a component that does not declare `deterministic`;
- if its `retry` is `none`, or it can reach the outside without AWERE’s mediator
  under a grant in the lock;
- after a validity failure;
- if the retry would send a request again that the failed call had already sent:
  the request was sent and its answer never arrived, the answer came only after
  the call had failed, or the recording keeps only a digest of it. Whether the
  route has side effects makes no difference.

The last rule keeps a model from being asked twice. A retry gets the answers the
failed call had already received from the record. If it would have to ask again,
its answer would be a new sample, and replacing failed calls with new samples could
drop long or difficult answers from the results. Such a call holds instead, and the
hold says why. Retries are counted, and the run is tagged with
their number. Use `strict` if a study must not contain any.

## Holds

A **hold** is a pause with a reason and a suggested fix. Nothing committed is
lost. You can

- **resume**, if the hold allows it, after fixing the cause;
- **restore** from a checkpoint, possibly with a repaired component, or
  **derive**;
- **stop**.

Resuming repeats the failed call on your order. It is refused after a validity
failure, and also for a component that does not declare `deterministic`, since its
state cannot be rebuilt reliably. An agent that calls a language model through its
routes can [declare it](../time/time.md#blocking-on-the-real-world). Schedule [checkpoints](index.md#checkpoints) in a long run, so
that there is a point to restore from.

By default a hold waits for a person. If the console that started the run is gone, the
attempt ends as failed instead. Choose `unattended` or `strict` for scripts.

## Related ideas

Refusing early is the behaviour of a
[fail-fast system](https://en.wikipedia.org/wiki/Fail-fast_system). AWERE applies
it to validity and adds the hold for the rest.

Erlang’s [supervisors](https://www.erlang.org/doc/system/sup_princ.html) restart
failed processes and give up when restarts become too frequent.
[Temporal](https://docs.temporal.io/encyclopedia/retry-policies) retries a failed
activity by default, because the aim is to complete it. In an experiment the call
may be the object of study, so AWERE retries less and records each retry.

## See also

- [Control a live run](control.md#failures-and-holds) explains when you can resume a hold.
- [Troubleshooting](../../reference/troubleshooting.md) and
  [Refusal codes](../../reference/refusal-codes.md): look up a message.
- [S10 Run control](../../spec/S10-run-control.md) and
  [S7 §7.13](../../spec/S7-persistence.md#713-failures-and-recovery): the exact
  rules.
