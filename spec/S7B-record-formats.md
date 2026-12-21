# S7B. Annex: journal records and framework state

This annex defines journal payloads, the journal chain, framework state,
the scheduling spec and metadata read by verification. [S7](S7-persistence.md)
defines persistence and replay. [S4](S4-time-and-scheduling.md) defines
scheduling semantics. The [format index](formats.md#journal-payloads) groups
journal types by kind.

## 7B.1 Common forms and registry

A position is `[t, m]`, two integers; `null` means no position or no bound. Times and
durations are integer ticks of the run's timebase unless another unit is stated. A Digest
is the S1 digest string. CitedObject is the reference of [S7A 7A.2](S7A-export-formats.md#7a2-run-export-awererun-export-1).

An input id is `in:T.M:SENDER:EMISSION:RECEIVER:PORT`: the output's position, sender,
emission index in its result, receiving instance and port ([S5 5.7.2](S5-host-protocol.md#572-advance-and-advanced)). Framework inputs
use sender `awere` and a name instead of the index: `injection-I` for a planned injection,
where I = 0, 1, … numbers the planned injections placed at one position, in the order of
the spec's `injections` (it restarts at 0 at every position, so it is not the index in that
list); `change-N` for the N-th derive injection of the run, N = 0, 1, … (the state's
`changes` before it); and `dynamic-instance-E` for the reply to the dynamic-instance request
at emission index E of its result. The position in that reply's id is its activation position, one microstep after
the request.

An execution id is `ATTEMPT:exec:INSTANCE:T.M` for a batch call, or
`ATTEMPT:exec:INSTANCE:eager:T.M:N` for an eager call from τ = (T, M), N = 0, 1, …
counting the eager calls of the instance from that τ (the Component's `eager_from`, 7B.5).
Here ATTEMPT is the run-qualified attempt id. Retry k appends `/retry-k` to the base id.

A carried value uses member `value`. Non-empty `object_pointers` lists the JSON pointers
of its object references in code-point order without repeats; an empty list is omitted.
Under digest recording an ordinary output carries `value_digest` (Digest) instead.
Exactly one of `value` and `value_digest` is present. Hash every original value
in full, including a map whose only key is `awere.digest`.
Dynamic-instance request and reply ports retain full values because the framework reads
them. Refused results follow the same recording rule (7B.3).

Encode payloads as canonical `awere-json-1` (S1). Dispatch on the journal
header's `record_type` and `record_version` (7B.6). Payloads have no separate
`format` or `version` member. The payload format identifier is `awere.`
followed by the record type with underscores replaced by hyphens, for example
`awere.run.attempt-started`.

A reader MUST refuse unknown types and unsupported versions
([S0 0.4](S0-versioning.md#04-reader-policy)). For normative payload forms,
refuse members undefined for that version.
When a refusal vector's payload has several faults, a reader may name any of
them when it refuses the payload.

The [journal payload registry](formats.md#journal-payloads) gives each type's
kind and header version. Causal forms are in 7B.3. Consequence, control and
network evidence forms and their effects are in 7B.4. The version-1 control
record `run.recording_selected` updates the recording cursor under 7B.5.
The tables distinguish **decision** (input to the fold), **checked**
(computed and compared by the fold or replay verification), and **fact**
(decoded for the named reader without a replay comparison). Replay also
reads the start and initialization records to construct its initial state.
Causal records are written at every recording level
([S7 7.6.1](S7-persistence.md#761-recording-levels)).

## 7B.2 The chain (`awere.journal-chain` 1)

The **chain head** of a stream is computed from `chain_start(stream_id)` = the SHA-256 digest of the canonical encoding of `{format: "awere.journal-chain", version: 1, stream_id}`, then for each record in sequence `digest = SHA-256(canonical({format, version: 1, prior: <previous digest>, record: {stream_id, sequence, record_type, record_version, payload_digest}}))`. The creation time and the payload are not covered but the payload digest is.

In the link document, `format` is `awere.journal-chain`. Digests use the S1 string
form, including `sha256:`. The initial digest is also the head of an empty stream.
The stream id is `journal:RUN_ID:attempt-N`. Sequences start at 1 without gaps.
The payload digest covers the canonical payload bytes. Wall-clock creation
time is transport metadata. Logical positions belong in the payload.

On a working-store read, check the type, version and stored-byte payload
digest of every scanned record. A reader may skip decoding unused payloads.
Apply 7B.1 and 7B.6 to decoded payloads and refuse noncanonical encoding.
Export, run-export verification and store inspection MUST also recompute
the chain. See the [JournalLine](S7A-export-formats.md#rows) for the export form.

## 7B.3 Causal records

Unless stated optional, every listed member is written, including members whose value
is `null` or an empty collection. Every version here is an integer header version.

| Type and version | Member | Form | Class and current use |
|---|---|---|---|
| `run.attempt_started` 1 | `start` | `{kind: "fresh"}`, or `{kind, checkpoint, name, content_digest}` for `restored` or `derived`; checkpoint is CitedObject | decision: replay loads the start checkpoint |
| | `state_digest` | Digest, absent for fresh | checked against the starting state |
| | `run_id`, `attempt`, `lock_digest` | text, text, Digest | fact: run and attempt identity, compared under 7B.9.1 |
| | `framework_version`, `framework_digest`, `sources`, `engineering`, `recording`, `durability`, `failure_preset`, `component_versions`, `containment`, `acknowledged_effects`, `substitution_checks`, `views` | attempt conditions compared under 7B.9.1; `containment.network.upstream_trust` holds the loaded trust roots digest or null whenever there is a network object | fact: inspection of attempt conditions (7B.9, [S9 9.16.2](S9-containment.md#9162-effective-containment-record)) |
| | `acknowledged_effects` | list of `{attempt: text, network: positive integer, route: text, execution: nullable text, outcome: nullable text, uncertain: boolean, package?: text}` | fact: acknowledged external effects ([S7 7.13.5](S7-persistence.md#7135-multi-step-recovery-is-a-new-attempt), [S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain)); `package` identifies a network package's open or unconsumed request |
| `run.initialized` 1 | `timers` | `{instance: [{id, at}, ...]}`, each static instance | decision: replay constructs the fresh state from initialize results |
| | `state_digest` | Digest | checked |
| `run.called` 1 | `execution` | execution id | decision |
| | `instance` | text | decision: scheduler choice |
| | `eager` | boolean | decision |
| | `bound` | position or `null`; null for measured calls | decision: the reference fold also checks call legality and the resulting bound ([S4 4.5.3](S4-time-and-scheduling.md#453-what-a-call-carries)) |
| | `elapsed` | `{instance: nonnegative integer w}` | decision: published measured-call progress ([S4 4.6.2](S4-time-and-scheduling.md#462-measured-components-in-flight)); live controller publishes progress rounded down to ticks, from dispatch fully written to answer arrival. The map is the progress as it stands just before the record's own operation: it names only measured instances with a call in flight at that moment, so a call's own instance is not in its `run.called.elapsed` unless an earlier call of it is still in flight, and a commit's instance may be in its `run.committed.elapsed`, its call being in flight until that commit |
| | `t` | integer, the call's supplied time | checked against the call’s supplied time |
| | `batch` | position, or `null` for eager | checked: next batch position |
| | `timers` | timer ids in ascending order | checked |
| | `inputs` | input ids in [S4 4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch) order | checked |
| `run.committed` 1 | `execution`, `instance` | text | decision: a matching base execution MUST be in flight |
| | `result` | Result below | decision: external result |
| | `measured_duration` | integer d, or `null` for declared duration | decision |
| | `charge` | positive integer or null; null means zero | checked by replay verification against the execution's settlements ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge) item 7, [S7 7.8.4](S7-persistence.md#784-replay)); passed to fold acceptance |
| | `elapsed` | as for called | decision; live controller publishes progress rounded down to ticks, from dispatch fully written to answer arrival |
| | `position`, `tau` | positions | checked ([S4 4.5.4](S4-time-and-scheduling.md#454-what-a-result-carries)) |
| | `deliveries` | one list of input ids per output, in result order; the rule of "Deliveries" below | checked |
| | `added` | list of added instance ids | checked against the instances added by acceptance |
| | `result_digest` | Digest of the full Result | checked under full recording; fact under digest recording: recorded identity of the unavailable full Result. Catch-up compares decoded results, not this member |
| | `round_trip` | nonnegative integer nanoseconds or null | fact: for a measured call, the minimum observed interval from a fully written request to a fully received answer on its connection. Metadata only, with no effect on the measured duration or fold |
| | `task_steps` | list of text or null when the host did not report task steps | fact: read by checkpoint replay-list construction ([S7 7.12.5](S7-persistence.md#7125-replay-lists)) |
| `run.rejected` 1 | `execution`, `instance`, `result`, `measured_duration` | as for committed; values follow the recording level | decision: failed acceptance, call stays in flight |
| | `violation` | text: the first failure identifier in [S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return) order | checked: the result fails that check and passes every check before it |
| | `detail` | text | fact: diagnostic for record inspection |
| `run.violation` 1 | `instance` | text | decision: count one violation for this instance |
| | `execution`, `kind`, `detail` | execution id or `null`, text, text | fact: host-connection diagnostic; no state effect beyond the instance's count |
| `run.instance_initialized` 1 | `instance` | instance id | decision: instance MUST be initializing |
| | `timers` | `[{id, at}, ...]` | decision |
| | `group`, `name`, `config`, `add_time` | text, text, portable value, integer ticks | checked against the pending add computed from the committed dynamic-instance request |
| `run.framework_event` 1 | `kind` | `checkpoint`, `injection`, `end_time`, `quiescence`, `all_ended`, a draining condition of [S4 4.12](S4-time-and-scheduling.md#412-end-of-a-run), or `settle` | checked except settle, which requests settling directly |
| | `position` | position or `null`; null for a settle | checked |
| | `elapsed` | as for called | decision; live controller publishes progress rounded down to ticks, from dispatch fully written to answer arrival |
| | `cut` | Cut below for a checkpoint event, otherwise null | checked against the computed checkpoint cut; live checkpoint capture also reads it |
| | `removed` | list of instance ids, empty outside a settle | decision: instances whose committed removal position has been reached |
| | `released` | list of input ids, empty outside a settle | decision: parked inputs to unpark, delivered or dropped using the sender's committed removal position |
| `run.stopped` 1 | `kind` | `user_stop` or `failure` | decision |
| | `component`, `outcome` | text, only with failure | decision: failed participant and outcome (failure class, `hold_expired` or `hold_abandoned`) |
| | `excluded` | list of execution ids | decision: open calls excluded at a failure-boundary cut |

Initialization records use version 1 and the timer objects of Result.

Each record type has one version. A result output names its receiver or writes
`receiver: null`. A refused result uses the same recording level as a committed result.

A `settle` writes null for both `position` and `cut`. Its lists are empty
when it publishes elapsed progress without removals or parked releases.
Ids in each list MUST be distinct. A released id MUST be parked. A removed id
MUST name an instance with a committed removal, no call in flight, and no next
input or timer before its removal position; an already ended instance can also
be removed. Releases are applied before removals. A released input after its
sender's committed removal position is dropped as `sender_removed`; otherwise
it is placed at its receiver. Closing a parked reply also closes its request.
The live scheduler chooses the lists using [S4 4.6](S4-time-and-scheduling.md#46-safe-time). Replay applies them without
recomputing safe times or removal bounds, and checks the resulting consequences.
Trajectory verification checks that no input before a live instance's removal
position arrived after it was removed; an already ended instance can be retired
immediately ([S7 7.8.4](S7-persistence.md#784-replay)).

A rejected record has neither `elapsed` nor `charge`. A record without `elapsed`
settles with an empty map on both the live and replay paths. A refusal therefore
publishes no progress, even if the controller supplied an elapsed map to the offer.

The `result_digest` classification is deliberate: full replay recomputes and compares
it; digest replay cannot recover the full Result and retains it as an inspection fact.
There is no catch-up reader of this member. No new reader is introduced for it.

**Deliveries.** The list of an output holds the id of every input that its commit creates,
in this order: one per connection of the sender's port in the spec's `connections` order;
then one per connection that a dynamic instance's add made, in the order the instances were
added; then one per retired id of a group the port feeds (7B.5 rule 5), by group in the
spec's order and by N ascending. A directed output (`receiver`) takes only the connections
to its receiver; a reply only those to the requester. An input that is dropped at once as
`receiver_ended` or `receiver_removed` is in the list, and so is one that is parked; an
input dropped as `before_activation` (its position lies before the receiver's `added_at`)
is not. A broadcast therefore reaches every minted id of a connected group: retained
instances as inputs, retired ids as `receiver_removed` drops. A directed output to an id of a
connected group that is not minted yet delivers nothing and enters the feed with its
`receiver`. Outputs that the feed later delivers to a newly added instance are inputs of
that add's commit and appear in no earlier record's `deliveries`. A dynamic-instance request
goes to the framework, not over connections: its list holds only the id of its reply to the
requester (empty when the requester declares no reply port); a reply to a dynamic
instance request is the reply variant of `awere.dynamic-instances` 1.0 ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)):
`{kind: "added", instance, name}` (`name` the request's, or `""`),
`{kind: "removed", instance}` or `{kind: "refused", request: "add" or "remove", reason}`,
with the request's `reference` when it had one.

**Return checks.** Apply [S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return)
to the saved fields. Journaled results carry no host stamp. Replay uses the
full dynamic-instance value even at digest recording level (7B.1).

A batchless commit's `position` equals its resulting τ, including when
unchanged. For a busy call
(measured or with positive charge), clamp the effective positions of inputs
released from held to at least the resulting τ, before any cut or next call.

### Result and Output

| Form | Member | Content |
|---|---|---|
| Result | `t_end` | integer ticks, or `null` for measured duration |
| | `outputs` | list of Output, in emission order |
| | `timers` | `{set: [{id, at}, ...], cancel: [id, ...]}`; ids are text, at is integer ticks; list order is retained |
| | `wake_on` | `null`, `{kind: "timers"}`, or `{kind: "replies", ids: [text, ...]}` with sorted ids |
| | `end` | `null` or `{outcome: text, reason: text}` |
| Output | `port`, `value` or `value_digest` | text and portable value or Digest as described in 7B.1 |
| | `object_pointers` | optional non-empty sorted list of JSON pointers, retained also under digest recording |
| | `request_id`, `reply_to` | optional text; omitted when absent |
| | `receiver` | directed receiver or null |

### Cut

This is a scheduling cut, distinct from the full framework-state document. Its
members are used in checkpoint events and in published checkpoints.

| Form | Member | Content |
|---|---|---|
| Cut | `time` | integer ticks for a scheduled cut |
| | `components` | `{instance: ComponentCut}`, by instance name |
| ComponentCut | `status`, `tau`, `busy_until` | status text, position, integer ticks or `null` |
| | `timers` | `[[id, at, position, floor], ...]` |
| | `pending`, `held` | `[[input_id, effective_position], ...]` |
| | `wake_on` | `null`, `"timers"` or `"replies:"` followed by sorted ids joined with commas |

A **checkpoint cut** is the cut of a published checkpoint: the `cut` of the checkpoint
document (7B.9), which `run.checkpoint_published.cut` copies and an origin's `cut` (7B.7)
repeats. It is not a scheduling Cut, and it has exactly these members:

| Form | Member | Content |
|---|---|---|
| Checkpoint cut | `kind` | `single` for a checkpoint of kind `scheduled`, every component at one time; `mixed` for kinds `on_demand` and `failure_boundary`, each component at its own τ. A `derived_start` checkpoint repeats the cut of its source checkpoint |
| | `time` | integer ticks T of the scheduled checkpoint for `single`; `null` exactly for `mixed` |
| | `components` | `{instance: CutComponent}` for every instance in the state at the cut, static and dynamic, by name |
| CutComponent | `tau` | the instance's τ, a position |
| | `busy_until` | for `single`: integer ticks τ.t when the instance's τ lies after (T, 0), the end of a busy call that spans the cut, otherwise `null`; for `mixed`: `null` |
| | `status` | `live`, `initializing`, `ended` or `removed` |

The ComponentCut of a scheduled Cut above carries more members; a checkpoint cut keeps
only `tau`, `busy_until` and `status` of it.

## 7B.4 Consequences, control records read by verification, and network settlements

Every member of a consequence payload is **checked**: `apply` compares the canonical
payload with the consequence computed from the preceding causal operation.

| Type and version | Members | Content |
|---|---|---|
| `run.dropped` 1 | `id`, `receiver`, `effective`, `reason` | input id, receiver, position; reason is `receiver_ended`, `receiver_removed`, `sender_removed` or `before_activation` |
| `run.dynamic_instance` 1 | `requester`, `position`, `emission`, `kind`, `group`, `instance`, `outcome`, `reason` | text, position, integer index, `add` or `remove`, nullable group and instance ids, outcome text, nullable reason text |
| `run.pending_end` 1 | `condition`, `position`, `component`, `outcome`, `reason` | end condition, position or `null`, and nullable component, outcome and reason text |
| `run.ended` 1 | `ends` | list of pending-end documents; the first is the reason that ended the run. For pending ends: every pending end at the end position, sorted by condition in the order `end`, `max_messages`, `component_max_messages`, `max_microsteps_per_instant`, `end_time`, then by `component`. Otherwise one document: `end_time` at (T_end, 0); `quiescence` at `last_event`; `all_ended` at `latest_end`; `user_stop` and `failure` (with `component` and the `run.stopped` outcome) at position `null` |
| | `held`, `unanswered`, `pending` | each `{instance: [id, ...]}`, holding only the instances with a nonempty list: held input ids, the request ids of `outstanding`, pending input ids; each list ascending by id text |
| | `violations`, `final_tau` | `{instance: integer count}` for the instances with a nonzero count; `{instance: position}`, the τ of every instance in the state |
| | `ran_past` | for a draining end at a non-null position p, the names of the instances whose final τ is strictly after p, in ascending name order; `[]` otherwise |
| | `after_end` | for a draining end at a non-null position p, the output keys `[[sender, position, emission], ...]` defined below; `[]` otherwise |

**The draining ends and `after_end`.** The draining conditions are `end`, `max_messages`,
`component_max_messages`, `max_microsteps_per_instant` and `end_time`; p is the position of the
first member of `ends`.

1. **Selected commits.** They are the `run.committed` records of the ending attempt before the end.
    For a restored attempt they include the records of the attempt that published its starting
    checkpoint, from that attempt's beginning up to its `run.checkpoint_published` record for the
    selected checkpoint, and the same rule applies again to that attempt's starting checkpoint. The
    history stops at a fresh start or at a checkpoint of kind `derived_start`.
2. **Keys of committed outputs.** Each selected commit whose `position` is strictly greater than p
    gives one key `[sender, position, emission]` for each output of its Result: the sender is the
    commit's `instance`, the position its `position`, and the emission the output's zero-based index
    in `result.outputs`, which is also the index of its entry in `deliveries`. Outputs with empty
    delivery lists, requests, replies and the outputs of dynamic instances count. An output that
    settled, or was flushed from memory, before the end counts as any other committed output does.
3. **Keys still unsettled.** Each `[position, sender, emission]` entry of the folded `unsettled`
    state (7B.5) at the end decision, after settlement for that operation, whose position is
    strictly greater than p, gives the key `[sender, position, emission]`. This covers the keys
    inherited in a starting checkpoint; a derived attempt takes its retained unsettled keys from its
    starting state.
4. **The list.** `after_end` is the set of these keys without duplicates, ascending by sender in
    code-point order, then by position in numeric `(ticks, microstep)` order, then by numeric
    emission index.
    Consequences follow their causal operation in this order: drops, dynamic-instance
    outcomes, pending ends and the end record.
    `apply` MUST refuse a different, missing or extra consequence. The end of a journal
    with consequences still expected is refused. Control and evidence records do not
    consume an expected consequence; checkpoint publication requires none outstanding.

`run.checkpoint_published` is control, version 1. It changes no state but replay
checks its state digest.

| Member | Form | Class and reader |
|---|---|---|
| `name`, `kind` | text | fact: checkpoint inventory and history cut selection |
| `checkpoint` | CitedObject of the checkpoint document | fact: checkpoint reads and export closure |
| `content_digest` | Digest of that document | fact: checkpoint identity checks |
| `state_digest` | Digest | checked against the folded state |
| `cut` | checkpoint cut (7B.3), equal to the checkpoint document's `cut` | fact: checkpoint inspection and capture |
| `excluded` | execution ids | decision for verification: rebuild without those open calls |

An exclusion names a call: an entry of `excluded` in `run.stopped`, or the `execution` of a
`run.called` payload in a checkpoint document's `excluded` (whose publication lists those
ids), matches the call whose `run.called` has the same base execution id (7B.1), whether
the entry is the base id or the id of a retry (`BASE/retry-k`). A call's `run.called`
always holds its base id; `run.failed` and `run.retried` of it are control records, which
the rebuild folds unchanged.

With non-empty `excluded`, the publication's `state_digest` is that of a rebuilt state:
the state without the excluded open calls. Its base is the attempt's start state (the
fresh state of 7B.5 or the start checkpoint's state), replaced by the folded state at every
earlier `run.checkpoint_published` of the attempt whose `excluded` is empty and at which no
call is in flight. From the base, the rebuild folds every record after it up to this
publication, with three differences: a `run.called` whose call is excluded is left
out; a `run.rejected` whose execution has the base id of an excluded execution only counts
one violation for its instance; and every `run.checkpoint_published` is skipped, because
its excluded set can differ from the cut being reconstructed. The rebuilt state does not
replace the fold's state: ordinary replay continues with the calls in flight. A
`run.stopped` with non-empty `excluded` ends the run at such a cut, and the fold continues
from the state rebuilt in the same way. The reader MUST refuse the publication if the records after the base are
unavailable.

### Failures, retries and catch-up

`run.failed`, `run.retried` and `run.caught_up` are control records, version 1: `apply`
leaves the state unchanged. Recording consumption (7B.5) and replay verification
([S7 7.8.4](S7-persistence.md#784-replay)) read the members marked **read**; the others are facts for failure and recovery
inspection ([S7 7.13.2](S7-persistence.md#7132-failure-records), [S10 10.5](S10-run-control.md#105-retries), 10.6). Every member is written unless marked optional.

| Type | Member | Form | Class and reader |
|---|---|---|---|
| `run.failed` 1 | `failure` | text, the failure id `ATTEMPT:failure-N`, N counting the attempt's failures from 1 | read: the id that `run.retried.failure` names |
| | `instance` | text | fact: the failed participant |
| | `class` | text, a failure class of [S5 5.12](S5-host-protocol.md#512-failures) | fact |
| | `finder`, `phase` | text; `phase` is `call`, `launch`, `initialize`, `restore`, `capture` or `catch_up` | fact |
| | `validity`, `uncertain`, `repeats` | booleans: `uncertain`, a request of uncertain outcome on a `side_effects: true` route ([S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain) item 2); `repeats`, a retry would send again a request that the failed execution had sent ([S10 10.5](S10-run-control.md#105-retries) item 3) | fact |
| | `code` | text or `null` | fact |
| | `message` | text | fact |
| | `detail`, `diagnosis` | portable values | fact |
| | `inputs` | input ids of the failed call's batch; empty when no call failed | fact |
| | `position` | `{failed_execution, batch?, last_commit?}`: `failed_execution` an execution id or `null`, required; `batch` the failed call's batch position or `null`, present exactly when a call failed; `last_commit` the instance's τ when the failure was recorded, or `null` for an instance not in the state, optional | read: `failed_execution` |
| | `log` | CitedObject required for a nonempty captured host standard-error tail, omitted otherwise. Its private object has `stderr_tail` (credential-redacted lines under [S5 5.12](S5-host-protocol.md#512-failures)) and `exit_status` (integer or null, including null when the framework ended the host) | fact; the record owns it as role `log` |
| `run.retried` 1 | `execution` | execution id of the retry: the failed execution's base id followed by `/retry-k` (7B.1) | read: the call in flight continues under this id |
| | `failed` | execution id of the failed execution | read: [S7 7.8.4](S7-persistence.md#784-replay) item 4 |
| | `retry` | integer k ≥ 1 | fact |
| | `failure` | text, the `failure` of a preceding `run.failed` | read: [S7 7.8.4](S7-persistence.md#784-replay) item 4 |
| | `backoff` | number ≥ 0, the seconds waited before the retry ([S10 10.5](S10-run-control.md#105-retries)) | fact |
| `run.caught_up` 1 | `phase` | `started`, `finished`, `failed` or `diverged` | read: the catch-up interval below |
| | `instance` | text | read |
| | `tag` | `"caught_up"` | fact |
| | `snapshot`, `attempts`, `calls` | phase `started` only, all three required there: checkpoint name or `null`; attempt ids; integer ≥ 0 | fact: the start of catch-up ([S10 10.6](S10-run-control.md#106-catch-up-after-a-failure)) |
| | `executions` | every other phase only, required there: the execution ids repeated so far, in order | fact |
| | `execution`, `differs` | phase `diverged` only, both required there: the execution id whose repetition differed, or `null` when initialization differed; text naming what differed | fact; a `diverged` record contradicts `deterministic_components` ([S7 7.9](S7-persistence.md#79-reproducibility-layers)) |

**Catch-up interval.** For one instance, the interval begins at its
`run.caught_up` with phase `started` and ends at its next `run.caught_up`, or
at the end of the journal. Settlements of that source repeat committed calls
under their original ids ([S7 7.12.5](S7-persistence.md#7125-replay-lists)).
Exclude them from charge and fence checks. These replies make no new recording
selection (7B.5). Other sources are ordinary during the interval.

**Failed execution.** Apply [S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)
to void earlier charges for a non-null `run.failed.position.failed_execution`.
Recording selection has already advanced its cursor (7B.5). The call continues
under the id of the `run.retried` that names the failure. Its commit uses the
retry id and the retry's settlements.

### Network records

`run.network` version 1 is evidence. Use the `Network` schema type (7B.6).
It leaves the folded state unchanged. [S4 4.5.6–7](S4-time-and-scheduling.md#456-network-requests-and-the-charge)
defines the charge and critical path. Apply the lock, execution and stream
checks in 7B.9.1, including its catch-up and prefix exceptions.

Every phase carries `network` (the request number within the attempt),
`phase` (`intent`, `segment` or `settled`), `source` (instance or package),
nullable `execution`, nullable `t` and nullable `route`. Time is the
execution's batch time, or the last committed time for a package's own
request. Out-of-execution denials have null execution and time.

A segment carries `offset` (sum of earlier segment sizes), positive `size`
and the SHA-256 `digest` of its bytes. The first segment alone carries a
`response` head with status and ordered headers. Segments carry no charge
and count as no separate exchange. See 7B.9.1 for byte and order checks.

Intents and settlements carry the following exchange members. An intent
uses `source_mode: live` and null `source_execution`, `outcome`, `code`,
`resolved` and `response`. Its response byte count is zero and it has no charge.
A settlement
has a Boolean `resolved` and `source_mode` of `live`, `recorded` or `cached`.

| Field | Rule |
|---|---|
| `recording_entry` | On a settlement, null or the zero-based index of a preceding `run.recording_selected` with the same execution, route and request number. A package cache hit can have a null execution. |
| `source_execution` | Null for live requests. On a served settlement, carry the execution that first received the reply through any further serving. The entry used to order a recording identifies its own source execution instead ([S7 §7.12.3](S7-persistence.md#7123-matching-replies)). |
| `source`, `code` | Source identifies the instance or package. Codes `outside_execution` and `open_at_advanced` for that source contradict `deterministic_components` ([S7 7.9](S7-persistence.md#79-reproducibility-layers)). |
| `authority`, `credential`, `address` | Canonical authority separate from the route key, selected credential identity without its value, and connected address for live upstream access. Each is null when absent. |
| `visibility`, `detail` | `full` for mediated HTTP. Optional diagnostic text in `detail`. |
| `request`, `response`, `bytes` | The effective request and sanitised response are nullable. Use the closed heads below. `bytes` gives nonnegative `request` and `response` body byte counts. |
| `wall` | Intent `[start_ns, null]`, settlement `[start_ns, end_ns]` on the mediator's monotonic clock, with integer times and end ≥ start. Check the same start in both phases. |
| `order_interval`, `interval` | Optional settlement intervals in monotonic nanoseconds. `order_interval` starts at mediator arrival and ends at reply release or, if unreleased, settlement. Preserve the source interval when serving a stored reply. If the charge carries no upstream interval, `interval` holds the measured first-write to last-read interval when available for later use on a measured route. |
| `resolved`, `condition_resolved` | `resolved` gives the external outcome ([S9 §9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain)). A stored reply's new settlement is resolved. Optional Boolean `condition_resolved` on a settlement preserves the original client condition. Use the settlement's `resolved` when absent. |
| `charge` | Required on settlements. Forms are null, `{duration}`, `{duration, by}` or `{interval: [start_ns, end_ns]}`. The measured charge takes the interval in this member. A null charge contributes no exchange. |
| `charge.duration` | Canonical [Duration](S6A-run-spec-format.md#a2-value-types) in seconds. Use digits for a nonnegative integer (including `0`), otherwise a reduced `n/d` with d ≥ 2. Refuse noncanonical spellings. |
| `task` | For a tagged request with an execution, `{id, sent, taken}` holds the task ID and integer send and take sequences. `taken` is null until taken or if never taken. This feeds the task-clock calculation ([S4 4.5.7](S4-time-and-scheduling.md#457-network-time-the-upstream-interval-and-the-critical-path)). |

**HTTP heads.** Use the fields of `Request` and `Response` in the
[replay list schema](schema/awere/schemas/replay-list-1.0.json).
The request carries `digest`, `method`, `target`, `headers` and `body`.
The optional `match` is the request digest after omissions.
The response carries `status` (an integer from 100 to 999), `headers` and
`body`. It can also carry `segments` offsets. Headers are ordered pairs
of Latin-1 strings. Use `[]` for no headers and `null` for an empty body.
Body references and digests follow [S9 §9.10.2](S9-containment.md#9102-rules)
and §9.10.3.

See [S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)
for transient settlements. The settlement outcomes are `ok`, `denied`,
`failed`, `timeout`, `not_delivered` and
`mediator_lost`. `code` is the network condition code or null
([S9 9.10.6](S9-containment.md#9106-failures-at-the-network-boundary)).

**Charge forms.** A settlement's `charge` agrees with its route R (the lock's
`network.routes[route]`) and its record, in this order of cases:

1. `null` when the settlement has no `execution` or no `t` (a network package's own
    request, a request outside an execution, a restore served from its list), when `route`
    is `null`, or when R's target is `deny`;
2. otherwise `{interval: [a, b]}` when R's `duration_source` is `measured`, whatever the
    outcome;
3. otherwise, R being `declared`: `null` when the settlement is transient; `{duration: D}` with D the route's constant `duration` when
    R has one; `{duration: D, by}` when R's duration is computed (`from: "package"` or a
    latency `model`), with `by` the identity of the package or model and D not checked
    against it ([S4 4.5.7](S4-time-and-scheduling.md#457-network-time-the-upstream-interval-and-the-critical-path) item 3).

### Other control and evidence forms

The schema types `Held`, `HoldExpired`, `Paused`, `Resumed`, `AttemptEnded`,
`HostStarted` and `OutputsCaptured` describe the remaining control payloads
(7B.6). The exact forms for `run.hold_expired`, `run.paused`,
`run.host_started` and `run.outputs_captured` apply to writers.
Readers require object payloads and check any members used by verification
or ownership. The reader comparisons for `run.held`, `run.resumed`,
`run.attempt_ended` and `run.host_started` are in 7B.9.1. A host start
records the implementation name and version claimed in hello
([S5 5.15](S5-host-protocol.md#515-implementation-versions)). Output
capture (`run.outputs_captured`, version 1) carries `instance`, `reason`
(`terminated` if the framework ended the host), and two maps keyed by
directory name. `directories` holds tree references under role
`directory_tree` and `refused` holds `{code, message}`. The record owns the
trees and their files ([S7 7.11.1](S7-persistence.md#7111-composition)).
Applying it leaves framework state unchanged.

`run.evidence` is evidence, version 1. Its members are facts for evidence inspection
and object ownership ([S7 7.5.1](S7-persistence.md#751-journal), [S2 2.8](S2-component-model.md#28-evidence)); they do not change framework state.

| Member | Form |
|---|---|
| `instance`, `execution`, `sequence` | source instance text, nullable execution text, positive integer evidence sequence |
| `tag` | text or `null`; ordinary live evidence has `null`, catch-up evidence has `"caught_up"` |
| `record`, `object_pointers` | CitedObject of the evidence value and its sorted, distinct object pointers |

## 7B.5 The framework state (`awere.framework-state` 1)

The framework state is a function of the journal and the attempt's scheduling spec
(`awere.schedule-spec`, 7B.8), not of the trajectory alone. The attempt record supplies
that spec (7B.9); it is a function of the attempt's lock (7B.8.1). τ, `eager_from`,
`last_event`, `unsettled`, and the contents of pending inputs can differ between runs with
the same trajectory. Consequently their state digests need not match.

Every framework state is version 1 and includes `dynamic_instances` and
`dynamic_instance_counts`, including when there are no dynamic instances or directed
feed entries.

| Member | Content |
|---|---|
| `format`, `version` | `"awere.framework-state"`, integer version |
| `components` | `{instance: Component}`, static and retained dynamic instances, by name |
| `dynamic_instances` | retained dynamic instance ids in add order; settled removed instances are absent |
| `dynamic_instance_counts` | `{group: integer}`, last minted number for each group |
| `checkpoints` | remaining scheduled checkpoint times, ascending |
| `injections` | indices of planned injections not yet made, in planned order |
| `changes` | number of derive injections placed |
| `pending_ends` | pending-end documents, in the order they arose |
| `limit_counts` | `{"*" or instance: integer}`, outputs counted per message limit; −1 once reached |
| `unsettled` | `[[position, sender, emission], ...]`, outputs not yet below the frontier, ascending by that tuple |
| `feed` | list of FeedOutput, grouped by ascending `(sender, port)`, retaining commit order within each group: the committed outputs that an instance added later may still receive (rule 6) |
| `last_event` | position or `null`: the latest of the batch positions of calls, the positions of commits that emitted at least one output, and the origin positions of derive injections and of `replace_pending` changes with a time (a value-only replacement leaves it); the position of a `quiescence` end |
| `latest_end` | position or `null`: the latest position of a component `end` (an instance's end, run-ending or not); the position of an `all_ended` end |
| `recording_positions` | optional map from a reply list cursor to its consumed prefix length. If entries beyond the prefix were served, the value is a list of the prefix length followed by their zero-based indices in ascending order. Cache cursors always hold integers |

Before releasing an answer from a recording, the framework writes
`run.recording_selected` with fields `network` (the request number),
`route`, `execution`, and `entry` (the selected index). Include both
`cursor` and `position`, or omit both.
An ordered recording target uses the route key as its cursor and the selected index as
its position. A real route selection also gives `cursor` and `position`. Its cursor is
the route key, a slash, and the canonical digest of the locked selector. A cache
appends a slash and the request content digest. Its position counts prior entries
of that content in the list. The fold marks the index served and advances the consumed prefix wherever possible.
The verifier checks eligibility and first matching content against earlier
selections and the locked list using [S7 7.12.3](S7-persistence.md#7123-matching-replies).
Cache selections advance by one. A miss is recorded as `run.failed` with code
`recording_miss`. The next record is `run.stopped` with that outcome and the failed
execution excluded.
A selection advances its cursor when journaled, even if the call subsequently
fails. Serving a reply from retry, catch-up or open-task restore lists makes
no new selection. Restore and derive
continue from this checkpoint state. A rerun starts with an empty map.

### The fresh state

A fresh attempt (`run.attempt_started` with start `fresh`, followed by `run.initialized`)
starts from the state below, constructed from the attempt's scheduling spec S (7B.8) and
the `timers` of `run.initialized`; t0 is S's `start_time`. Its digest is the
`run.initialized.state_digest`, which the fold checks (rule 3 below). Nothing in it
depends on the lock beyond S.

| Member | Fresh value |
|---|---|
| `format`, `version` | `"awere.framework-state"`, 1 |
| `components` | one Component per Declaration of S's `instances`, by its `name`; no dynamic instance |
| `dynamic_instances` | `[]` |
| `dynamic_instance_counts` | `{id: 0}` for every group of S's `dynamic_instances` |
| `checkpoints` | S's `checkpoints`, ascending without repeats |
| `injections` | every index 0 … n − 1 of S's n `injections`, ordered by the injection's `position` and then by index |
| `changes` | 0 |
| `pending_ends`, `unsettled`, `feed` | `[]` |
| `limit_counts` | `{}` |
| `last_event`, `latest_end` | `null` |
| `recording_positions` | absent |

A fresh Component uses the defaults below with `status: live` and
`tau: [t0, 0]`. For each timer in `run.initialized.timers`, write
`{id, at, position: [at, 0], floor: at}`, sorted by id. Refuse repeated timer
ids for one instance or a timer with `at < t0`. The timer map covers exactly
the static instances. The state starts settled, with no outputs to settle.

### Component, Timer, Input and FeedOutput

| Form | Member | Content |
|---|---|---|
| Component | `status`, `tau` | `live`, `initializing`, `ended` or `removed`; position |
| | `timers` | Timer list sorted by id, initially empty except when initialized |
| | `pending`, `held` | Input lists sorted by `(effective position, id)`, initially empty |
| | `parked` | Input list, present only when nonempty. Initially absent. Holds outputs awaiting their removal bound |
| | `wake_on` | same form as Result.wake_on, initially null |
| | `delivered_requests` | Initially empty map `{input_id: [requester, request_id]}` of requests handed to this instance (as replier) in a call and not yet answered; an entry is added when a request input is in a call's batch and removed when this instance commits the reply that names its input id in `reply_to` |
| | `outstanding` | Initially empty map `{request_id: position}` of requests this instance sent whose reply is not yet committed, at the request's output position. An entry is added at the request's commit and removed at the commit of the reply, unless that reply is parked, when it is removed at the reply's release. The request stays open for [S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return) item 7 until its reply input has been handed over in a call: while the reply is pending or held at the requester, its id cannot be reused |
| | `group` | group id, initially null unless added dynamically |
| | `added_at`, `removal_at` | positions, initially null except `added_at` on a dynamic add |
| | `violations` | integer count, initially zero |
| | `eager_from` | `null` or `[τ, N]`: τ at the instance's latest eager call and N, the number of that call among the eager calls from that τ (0 for the first; the N of its execution id, 7B.1). An eager call from the same τ sets N + 1; one from another τ sets `[τ, 0]`. A batch call leaves it unchanged; `null` before the first eager call |
| Timer | `id`, `at`, `position`, `floor` | text, integer ticks, position, integer ticks |
| Input | `id`, `receiver`, `port`, `sender` | text |
| | `emission` | `[kind, index]`, used for input ordering ([S4 4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch) item 4): kind 0 for an output (index: its emission index in its result) and for a planned injection (index: the I of its id, 7B.1); kind 1 for a dynamic-instance reply (index: the request's emission index); kind 2 for a derive injection (index: its N). For `awere` at one origin, sort by kind in order 0, 2, 1, then ascending index |
| | `origin`, `stamp`, `effective` | origin position, integer timestamp ticks, effective position |
| | `value` or `value_digest`, `object_pointers` | exact portable value in checkpoints, or a Digest in replay, with optional non-empty pointer list (7B.1) |
| | `reply_to`, `request_id` | text or `null`; both members are written. A request input has `request_id` = the request's `request_id` and `reply_to` `null`; a reply input has `reply_to` = the `request_id` of the request it answers (not the input id that the reply Output's `reply_to` names) and `request_id` `null`; every other input has both `null` |
| FeedOutput | `sender`, `port`, `position`, `emission` | text, text, position, integer output index |
| | `value` or `value_digest`, `object_pointers` | exact portable value in checkpoints, or a Digest in replay, with optional non-empty pointer list (7B.1) |
| | `request_id` | text or `null` |
| | `receiver` | optional directed receiver; omitted when absent |

1. A persisted state is taken only with no call in flight. The `flights`
    form is diagnostic only. A checkpoint reader refuses it.
2. The state is stored as its canonical `awere-json-1` bytes.
3. Under full recording, the **state digest** is the digest of those bytes. Under
    digest recording, replace each `value` in `pending`, `held`, `parked` and `feed`
    by the sibling member `value_digest` holding its S1 Digest, preserving all other
    members. A replay queue or feed already carrying `value_digest` retains it.
    The two forms are exclusive. Persisted checkpoints always carry exact `value`.
4. The lists' order is part of the state document and its digest. Arrival order is not an input
    of batch ordering ([S4 4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch)), reply matching, wake conditions, limits or cuts.
    New-run drops of pending and held inputs use the same combined order.
5. Once a removed instance has no parked outputs or outputs awaiting its message
    limit decision, its Component, id, connections
    and per-instance message-limit count leave the state. Its history, including
    violations, remains in journal records; end summaries cover retained components.
    An instance that still owns parked outputs remains only until those outputs
    settle. No per-retired-instance tombstone is stored. The per-group mint counter
    and retained ids identify retired ids: a valid `<group>-N` at or below the counter
    and absent from the retained components is retired. The group's declaration
    supplies its ports and sampling for late `receiver_removed` drops, including
    replies and directed outputs. Later remove requests for those ids are refused
    as `unknown_instance`; later adds continue from the counter. This rule also
    retires an instance that ended before its manager removed it: the earlier end
    remains in the journal, and later inputs to its retired id use `receiver_removed`.
6. **Feed.** An output enters the feed at its commit when its `(sender, port)` has a
    connection to `$instance` of some group and it is a broadcast, or directed to an id that
    is neither in the state nor retired. Whenever the state settles (after every causal
    operation) and whenever it is taken, the feed of `(sender, port)` keeps exactly the
    outputs whose position is at or after h, where h is the earliest τ among the managers
    that are `live` of the groups that `(sender, port)` feeds; when none of them is live, it
    keeps none. A later add activates after its manager's τ, so no earlier output can reach
    a new instance. At an add, the feed outputs of each connection into the new instance at
    or after its activation, broadcast or directed to it, are delivered to it, on message and
    request ports only.
7. **An added dynamic instance.** Refuse an add with `max_instances` if
    the group already has that many instances that are neither `removed` nor
    have a `removal_at`. Otherwise an add at p increments the mint counter,
    appends the new `<group>-N` to `dynamic_instances`, and expands group
    connections by replacing `$instance`. Use the Component defaults with
    `status: initializing`, its group id, and `tau` and `added_at` both set
    to activation a = (p.t, p.m + 1). `run.instance_initialized` sets its
    status to `live` and places each timer at `[at, 0]`, or at a if
    `at = p.t`, with floor `at` in either case.

Settling is part of the fold ([S7 7.8.1](S7-persistence.md#781-apply)). Dynamic-instance removals and releases of
parked outputs happen only at a `settle` event that names them. Busy dynamic
calls park their routed outputs unconditionally, so recording the decision to
release them removes every state dependence on safe-time paths. The live scheduler
uses [S4 4.6](S4-time-and-scheduling.md#46-safe-time) to choose the lists; replay reads them. Message limits stay computed:
the frontier uses the framework position and start terms and needs no paths.

## 7B.6 Vectors

The [fold and payload vectors](vectors/README.md) define accepted
and refused inputs. In `fold-1-1.json` through `fold-1-6.json`, each record
is `{record_type, record_version, payload}`. The `lock` input is the compact
scheduling fixture in the vectors README. A restored start supplies
`start_state`. Expect `{digest, state}` or `{error}`. Cases with
`verification: true` supply `lock.timebase` in ticks per second and apply
replay checks in addition to folding. File 6 checks ordered and cache selections
as the selections are journaled (7B.5).
[`records-1.json`](vectors/records-1.json) tests payloads and chain heads
independently of replay. The [export fixtures](vectors/README.md#export-fixtures)
carry journal lines, payload digests and chain heads.

In [`journal-record-1.0.json`](schema/awere/schemas/journal-record-1.0.json),
validate the header and each normative payload form for its `record_type`
and supported `record_version`. To get the version-1 type name, remove `run.` and change
snake_case to CamelCase. Also apply the conditional and comparison rules of
this annex. In particular, readers MUST validate `run.attempt_ended`,
`run.held` and `run.resumed` against their versioned payload forms.
`run.attempt_ended.checkpoint` is required and may be null.
[`framework-state-1.0.json`](schema/awere/schemas/framework-state-1.0.json)
describes the state. Only the diagnostic form can carry `flights` (7B.5).

## 7B.7 Origin (`awere.origin` 1)

The origin is in a derived run's run record ([S7 7.3.5](S7-persistence.md#735-checkpoint-identity-and-origin)), with exactly the members below.
The run owns the version-1 source checkpoint through role `checkpoint`; that document
owns its framework state, snapshots, directory trees, replay lists and package records
through the existing checkpoint roles. Collection and run export follow this closure.
Each derive carries one level of source, without its source run's origin or journal.

| Member | Form |
|---|---|
| `format`, `version` | `awere.origin`, integer 1 |
| `source_checkpoint` | Digest of the source checkpoint document |
| `source_checkpoint_object` | Required CitedObject of that document; its digest MUST equal `source_checkpoint` |
| `source_run_id`, `source_lock_digest`, `cut` | Source run id, lock Digest and checkpoint cut |
| `change_set` | Ordered list of checked, defaulted changes ([S10 10.8.1](S10-run-control.md#1081-document-form)); times are seconds. Every `inject` has `at`: the time the derive placed it at, also when the author gave none ([S4 4.11.3](S4-time-and-scheduling.md#4113-changes-applied-to-a-checkpoint-state) item 4); a `replace_pending` has `at` only when it moves the input. Every `set_config` has `config`: the merged whole configuration, also when the author gave `set`. Every `rebind` records `component` with the resolved `package_digest` and `manifest` digests. Values are the checked values |
| `source_export_root` | Digest of the source run export, or `null` |
| `start_checkpoint` | `{content_digest, name}` of the derived run's starting checkpoint |

Run-export verification checks [S7 7.11.6](S7-persistence.md#7116-derivation) item 4, including the starting state against
`change(source state, change set)`. A checkpoint file cites the origin's
source document in `external_objects`, without embedding it ([S7A 7A.3](S7A-export-formats.md#7a3-checkpoint-file-awerecheckpoint-file-1)).

The normative vectors [`derive-1.json`](vectors/derive-1.json) pin `change`: empty and
non-placement change sets, injections with and without a time, time rounding,
`replace_pending` position and value (including `null`), ordered changes and refusals.
The function does not mutate its input state.

## 7B.8 The scheduling spec (`awere.schedule-spec` 1)

The scheduling spec is the fold's input beside the journal: `apply` and replay
verification ([S7 7.8.1](S7-persistence.md#781-apply), 7.8.4) take every timing declaration, connection, dynamic group,
same-instant order, framework-scheduled event and limit from it, and none from a lock or a
manifest. Each attempt record holds the spec of its attempt as `spec` (7B.9). It is a
function of the attempt's lock (7B.8.1): a reader that holds the lock recomputes the spec
and compares the canonical encodings. The schema is
[`schedule-spec-1.0.json`](schema/awere/schemas/schedule-spec-1.0.json); this section is
normative where they differ.

The document is a portable value in its canonical `awere-json-1` encoding. Every member
below is written, including `null` values and empty lists, except `concurrency_limit` and `recording_routes`.
A reader refuses another `format`, an unsupported `version`, a missing member and a member
that the version does not define ([S0 0.4](S0-versioning.md#04-reader-policy)). Times and durations are integer ticks of the
lock's timebase. A lock with a `real_time` clock has no scheduling spec:
the reference does not run it ([S4 4.3](S4-time-and-scheduling.md#43-clock-modes)), so no attempt record holds such a lock, and every
attempt record's `spec` is a document of this section.

| Member | Form | Use in the fold |
|---|---|---|
| `format`, `version` | `"awere.schedule-spec"`, `1` | |
| `instances` | list of Declaration, one per static instance, ascending by `name` (code points) | the static instances and their timing ([S4 4.4](S4-time-and-scheduling.md#44-component-timing-declarations)) |
| `connections` | list of Connection | the connections between static instances ([S3 3.3](S3-ports-and-compatibility.md#33-connections)): fan-out of outputs, the receiver check of [S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return) item 8, request routes ([S3 3.4](S3-ports-and-compatibility.md#34-requests-and-replies)) |
| `dynamic_instances` | list of Group, ascending by `id` | the dynamic groups ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)) |
| `same_instant_order` | Order | the run's order within a batch ([S4 4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch)) |
| `end_time` | integer ≥ 0, or `null` | the logical end time, a framework event ([S4 4.12.1](S4-time-and-scheduling.md#4121-conditions)) |
| `checkpoints` | list of integers ≥ 0, ascending | the scheduled checkpoint times ([S4 4.11.1](S4-time-and-scheduling.md#4111-scheduled-checkpoints)) |
| `injections` | list of Injection | the planned injections ([S10 10.9](S10-run-control.md#109-injections)); the zero-based index of an injection in this list is what the state's `injections` holds. Injections are placed in the order of (position, index); the I of an injection's input id `injection-I` counts only the injections at its position (7B.1) |
| `max_messages` | integer ≥ 1, or `null` | the run's message limit ([S4 4.12.4](S4-time-and-scheduling.md#4124-message-limits)), counted under the key `"*"` of `limit_counts` |
| `max_microsteps_per_instant` | integer ≥ 1, or `null` | the end condition of [S4 4.12.1](S4-time-and-scheduling.md#4121-conditions) on microsteps within one instant |
| `start_time` | integer, 0 for every run that the reference implementation writes | t0: the time of `initialize` and of the fresh τ (7B.5) |

| Form | Member | Content and use |
|---|---|---|
| Declaration | `name` | the instance name; in a Group, the text `$instance`, replaced by the dynamic instance id `<group>-N` when the instance is added |
| | `lookahead` | integer ≥ 0, L_j ([S4 4.4.1](S4-time-and-scheduling.md#441-lookahead-and-floors)): floors and lower bounds |
| | `duration` | `declared` or `measured` ([S4 4.4.2](S4-time-and-scheduling.md#442-duration-source)): a measured call has no bound and its commit a non-null `measured_duration` ([S4 4.8](S4-time-and-scheduling.md#48-measured-components)) |
| | `sampled` | integer > 0, the sampling period p_j, or `null` for continuous acceptance: e_j of [S4 4.6.1](S4-time-and-scheduling.md#461-definition) and 4.9 |
| | `run_ending` | boolean: whether the instance's `end` can end the run ([S4 4.12](S4-time-and-scheduling.md#412-end-of-a-run)) |
| | `routes` | boolean: whether the instance has network routes. An instance with routes gets the tightest bound and no eager call, and its commits may carry `charge` ([S4 4.5.3](S4-time-and-scheduling.md#453-what-a-call-carries) item 2, 4.5.6, 4.13) |
| | `concurrency_limit` | optional integer ≥ 1, written only when set, only for `measured`: the locked limit of [S4 4.8](S4-time-and-scheduling.md#48-measured-components) item 7. It constrains when the scheduler calls, so a fold that does not check call legality does not read it |
| | `recording_routes` | optional sorted unique nonempty list of recording route keys the declaration grants, omitted when empty (S4 4.5.2) |
| | `ports` | map port name to `request`, `reply`, `dynamic_instance_request` or `dynamic_instance_reply`: the ports that are not plain message ports. A port not listed is a message port. The kind decides the checks on an output ([S3 3.4](S3-ports-and-compatibility.md#34-requests-and-replies), 3.8; [S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return) items 7 and 8) and, for `dynamic_instance_reply`, the input port at which a manager receives the framework's replies |
| | `max_messages` | integer ≥ 1 or `null`: the per-instance message limit ([S4 4.12.4](S4-time-and-scheduling.md#4124-message-limits)), counted under the instance's name in `limit_counts` |
| | `same_instant_order` | Order or `null`: the order for inputs to this receiver, overriding the run's ([S4 4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch) item 1) |
| Connection | | `[sender, output port, receiver, input port]`, four texts. In a Group's `connections` the new dynamic instance is `$instance`, on exactly one side |
| Group | `id` | the group id: dynamic instances are `<id>-N` ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)) |
| | `instance` | the Declaration that every dynamic instance of the group takes |
| | `connections` | list of Connection, each with `$instance` on one side |
| | `max_instances` | integer ≥ 1 ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances) item 3) |
| | `managers` | list of exactly one static instance name, the group's manager |
| Order | `kind`, `seed` | `{kind: "seeded_shuffle", seed}` or `{kind: "priority", senders, seed}`: `senders` the priority list of distinct names in the author's order, `seed` an integer ≥ 0, the run's shuffle seed ([S4 4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch) item 3) |
| Injection | `position`, `instance`, `port`, `value` | the position `[at, 0]` of planned injection time `at`, the receiving instance and input port, and the portable value |

A spec is invalid, and a fold refuses to start from it, when a Declaration name repeats or
is `awere`, `instance` or `$instance`, a Connection of `connections` names an instance that `instances` does not
declare, a Group's `managers` does not hold exactly one name, that manager
declares no `dynamic_instance_request` or no `dynamic_instance_reply` port, a priority
list repeats a sender (default or override), or an injection names no static instance.
Require distinct connections between different instances in each list. Each group
connection joins a declared static endpoint and the group's `$instance` template.
Check that priority names and receiver overrides in the lock refer to static instances,
including overrides which would otherwise disappear in projection (S6A A.3).

Before replay check even unused connections ([S3 3.4](S3-ports-and-compatibility.md#34-requests-and-replies)).
For each request output sum static destinations and the `max_instances` of each destination
template across the whole graph. Refuse a sum above one. Count template senders per member.
Within the static connections and separately within each group, require equal numbers of
requests and reverse replies per ordered pair, including pairs with zero requests.
The reply output ports for that pair must be distinct.

### 7B.8.1 The spec as a function of the lock

For a lock L of version 1 the spec is a function of L alone; [S6B B.2](S6B-lock-format.md#b2-members) records every member
it needs. The spec of an attempt is computed from the lock of that attempt (its attempt
record's `lock`, 7B.9):

| Spec member | From L |
|---|---|
| `instances` | for each key n of `L.instances`, ascending: the Declaration below with `name` n |
| `connections` | for each `{from, to}` of `L.connections`, in L's order: `from` and `to` split at their first `.` into instance and port |
| `dynamic_instances` | for each Dynamic group g of `L.dynamic_instances`, in L's order: `id`, `max_instances` and `managers` of g; `connections` from g's `connections` as above, the end `instance` written `$instance`; `instance` the group Declaration below |
| `same_instant_order` | `L.same_instant_order.default` with `seed` `L.same_instant_order.seed` (`senders` for `priority`) |
| `end_time` | `L.end.logical_end.ticks`, or `null` without `logical_end` |
| `checkpoints` | the `ticks` of `L.checkpoints`, in L's order |
| `injections` | for each item of `L.injections`, in L's order: `position` `[at.ticks, 0]`, `instance`, `port`, `value` |
| `max_messages` | `L.end.max_messages.total`, or `null` |
| `max_microsteps_per_instant` | `L.end.max_microsteps_per_instant`, or `null` |
| `start_time` | 0 |

| Declaration member | Static instance i = `L.instances[n]` | Dynamic group g |
|---|---|---|
| `name` | n | `$instance` |
| `lookahead` | `i.lookahead.ticks` | `g.lookahead.ticks` |
| `duration` | `i.duration_source.kind` | `g.duration_source.kind` |
| `sampled` | `i.input_acceptance.period.ticks` for `sampled`, `null` for `continuous` | `null` |
| `run_ending` | `i.run_ending` | `false` |
| `routes` | whether `i.network` is nonempty | whether `g.network` is nonempty |
| `recording_routes` | sorted intersection of `i.network` with the lock's recorded routes, omitted when empty | same using `g.network` |
| `concurrency_limit` | `i.duration_source.concurrency_limit`, only when L has it | absent |
| `ports` | `i.port_kinds` | `g.port_kinds` |
| `max_messages` | `L.end.max_messages.per_instance`, or `null` | the same |
| `same_instant_order` | `L.same_instant_order.receivers[n]` with `seed` `L.same_instant_order.seed`, or `null` when n has no override | `null` |

A route is recorded for this projection if its definition in
`L.network.routes` has `recording` or its target is a recording.

The vectors [`lock-1-resolution.json`](vectors/lock-1-resolution.json) give, for every
case that plans with a logical clock, the lock and its `schedule_spec`; the case
`dynamic-group-port-kinds-and-timing` has port kinds of every kind, a dynamic group, a
sampled instance, a per-receiver order, a priority order and a checkpoint.

## 7B.9 Run record, attempt record and checkpoint document

A run export carries the run record and the attempt records as the payloads of its
metadata lines ([S7A 7A.2](S7A-export-formats.md#7a2-run-export-awererun-export-1), MetadataLine: kind `run` with identity `RUN`, kind `attempt` with
identity `RUN:attempt-N`; `record_version` 1 for run and 1 for attempt). The run record does not hold the run id: it
is the `identity` of the run's metadata line, which equals the root's `run.run_id`. A checkpoint document (`awere.checkpoint` 1) is an object of the run, owned through role `checkpoint` ([S7 7.4.4](S7-persistence.md#744-run-export)). The members below
are those that verification reads; their forms are normative. Every listed member is
written. Other members are descriptive except for the comparisons in 7B.9.1.
See [S7 7.3.5](S7-persistence.md#735-checkpoint-identity-and-origin)
and [S7 7.11.1](S7-persistence.md#7111-composition) for checkpoint identity
and contents.

The run's `refused_restores` lists refusals after selecting a restore checkpoint.
Each entry holds its digest in `checkpoint` and the refusal documents in
`refusals`. The new attempt of a successful restore records `superseded`.
Count committed calls after the selected checkpoint's publication in its
attempt (from sequence zero for a derived start), plus all committed calls
in later attempts.

An attempt writer records the authored input in the descriptive member `input`.
It is `null` when the invocation supplies no document.
An input has `kind` (`run_spec` or `change_set`), `digest` (SHA-256 of the
original bytes), and `text` (the original UTF-8 text). It also has `source` for
a supplied file's basename or a named document. In-memory inputs omit `source`.
The stored input does not participate in planning,
replay or dependency resolution. It is carried as part of the attempt payload and
has the payload's protection when the export is sealed. Before starting the attempt,
the writer refuses with `input_too_large` if the canonical JSON encoding of the
`input` object exceeds 32 MiB or the initial metadata line exceeds the 64 MiB limit
of [S7A 7A.1](S7A-export-formats.md#7a1-rules-of-all-containers).

On restore, the attempt's `effects` map records `package_requests_lost` and
`package_requests_unconsumed` from the cut's open and possibly unread
package requests. Readers derive the corresponding count tags for positive
counts ([S9 §9.6.9](S9-containment.md#969-network-packages)).

| Record | Member | Form | Reader |
|---|---|---|---|
| run (`kind: run`) | `lock` | CitedObject of the lock of the run's first attempt | identity of the run's lock; the root's `run.lock_digest` is its digest ([S7A 7A.2](S7A-export-formats.md#7a2-run-export-awererun-export-1)) |
| | `protect_data` | boolean | effective run protection recorded by starts (S9 9.9) |
| | `origin` | `null`, or the origin of a derived run (7B.7) | derive and lineage checks ([S7 7.11.6](S7-persistence.md#7116-derivation)) |
| | `tags` | list of tag texts without repeats, in the order the run gained them | `no_side_doors` ([S7 7.9](S7-persistence.md#79-reproducibility-layers)) reads `insecure_plaintext` and `code changed during a run`; the debug-mode tag "developer debug mode — no containment" repeats the containment levels and is not read |
| | `notices` | list of objects; a `bundle_modified` notice is `{code: "bundle_modified", attempt, package_digest, paths}`. See the bundle check below | `no_side_doors` |
| | `credential_recipients` | list of `{instance, need, credential_id}` with three text fields for all plaintext recipients, including dynamic instances, deduplicated across attempts | [S9 9.8](S9-containment.md#98-credentials) |
| attempt (`kind: attempt`) | `run_id` | text, equal to the run metadata line's `identity` and the root's `content.run.run_id` | |
| | `number` | integer N ≥ 1; the attempt id is `RUN:attempt-N` | the attempt's identity and order |
| | `journal_stream_id` | `journal:RUN:attempt-N` | the attempt's journal stream ([S7 7.5.1](S7-persistence.md#751-journal)) |
| | `lock` | CitedObject of the attempt's lock | the lock whose function the `spec` is (7B.8.1); its digest equals `run.attempt_started.lock_digest` |
| | `spec` | `awere.schedule-spec` document (7B.8), never `null` | the fold's input for the attempt's journal |
| | `state` | `starting`, `running`, `paused`, `held`, `interrupted`, `succeeded`, `failed` or `stopped` | an attempt has a journal stream unless its state is `starting` or `interrupted`, the states of an attempt that may have ended before its first record (7B.9.1); `succeeded`, `failed` and `stopped` are terminal, and the journal of a terminal attempt holds its `run.attempt_ended` |
| | `start` | as `run.attempt_started.start` (7B.3) | the start of the fold: the fresh state (7B.5) or the framework state of the named checkpoint; repeated by the journal's first record |
| | `change_set` | the recorded list of changes of a restore or derive ([S10 10.8.1](S10-run-control.md#1081-document-form)), `[]` for a fresh attempt | use the recorded change forms in [7B.7](#7b7-origin-awereorigin-1) |
| | `recording` | `{messages, fidelity}`: `messages` `full` or `digest`; `fidelity` `{instance: {port: fidelity}}` with `exact` implicit. `delivered_as_recorded` means the stored bytes match the delivered bytes. `approximate` is insufficient for exact replay. The 0.9 writer emits `{}` | the `approximate` streams of [S7 7.9](S7-persistence.md#79-reproducibility-layers) rule 2 |
| checkpoint document | `format`, `version` | `"awere.checkpoint"`, 1 | |
| | `run_id`, `attempt_id` | text: the run and the attempt that took it | which attempt published it |
| | `name` | text: `cp-A-N` for the N-th checkpoint that attempt number A published, `start` for a derived start | the name that `start` and publications cite |
| | `kind` | `scheduled`, `on_demand`, `failure_boundary` or `derived_start` | restore sources; a derived start is the derived run's start ([S7 7.3.5](S7-persistence.md#735-checkpoint-identity-and-origin)) |
| | `lock_digest` | Digest of the lock it was taken under | |
| | `cut` | the checkpoint cut (7B.3) | copied by `run.checkpoint_published.cut` |
| | `framework_state` | CitedObject of the `awere.framework-state` document | the state a restore or derive starts from |
| | `state_digest` | Digest: the state digest of that document (7B.5 rule 3) | equals `run.checkpoint_published.state_digest` and `run.attempt_started.state_digest` |
| | `components` | `{instance: {capture, snapshot, entries, directories, network}}`: `capture` is `author` or `none`, `snapshot` a CitedObject of an `awere.snapshot` or `null` | `complete_snapshots` ([S7 7.9](S7-persistence.md#79-reproducibility-layers)): which instances an author snapshot covers |
| | `excluded` | list of the `run.called` payloads of the calls open at a failure-boundary cut, `[]` otherwise | the failure-boundary rebuild (7B.4) |

At the end of a debug attempt, a change to the unpacked bundle adds a
`bundle_modified` notice and the run tag "code changed during a run". The
run outcome stays intact. The notice lists sorted paths of additions,
removals and changes to bytes, type or executable bits. Use `.` for an
unreadable code root. Receiving a plaintext credential adds the run tag
`insecure_plaintext`.

The checkpoint document's other members (`recording`, `packages`) are
descriptive here. Its content digest, which `start`, `run.checkpoint_published` and the
origin cite, is the digest of its canonical encoding.

### 7B.9.1 Cross-record checks on a run export

Compare canonical values, including types. Require each comparison even when
the scheduler ignores the field. For every attempt, check its scheduling
spec against its own cited lock and its start reference against its
checkpoint or origin as applicable, even without a journal start. Compare
with the authorities in the table and refuse contradictions.

Use the [committed prefix](S7-persistence.md#744-run-export) of one store
snapshot. A cut can precede initialization, fall between advances or between
evidence and its answer, or leave catch-up open. Require all fields of any
record present. Evidence precedes the commit of its own execution, and
`run.attempt_ended` closes the stream. An object staged before publication
does not establish the journal record or enter its closure.

Only attempt 1 can be fresh or derived. A run can precede its first attempt,
and in a derive the origin already owns the source checkpoint. Check that
checkpoint's digest, run id, lock and cut. The first attempt establishes the
derived start checkpoint and its state. A fresh start before initialization
has an empty trajectory with no end. If the attempt or journal start is
missing, report verification as incomplete. Withhold claims that lack
evidence and explain why.

Check the versioned payloads before comparing across records.
A `run.held` with `while_held: false` sets the active hold. A resume from
hold repeats the active, resumable hold in `hold` and adds the ordered
`operator_reissues`.

| Fact | Authority | Comparison and exceptions |
|---|---|---|
| Run, origin and attempt identity | Run metadata and numbered attempts | Compare root, first lock, origin, stream id, chain, first and only start and its lock and start reference at inventory and journal verification (7A.2, 7B.7). A starting or interrupted attempt may lack a journal. Only the first start repeats the run's framework version and digest. |
| Scheduling and policy | Attempt lock | Compare the scheduling spec (7B.8.1), durability, failure preset and recording messages with attempt metadata and the start. Compare the lock inventory with the lock, including recording. |
| Component versions | Each locked `component` | Compare the launch package digest for every instance and group. Both `component_versions` maps contain exactly the static instances and their package and manifest digests. Dynamic members use the group declaration. |
| Other start conditions | Attempt metadata | Compare start `sources` (one live source per static instance), `engineering`, recording fidelity, `views` (default `all`), `substitution_checks` (default empty map) and `acknowledged_effects` (`effects.acknowledged`, default empty list). |
| Containment | Locked instances and group ids, requested isolation and launcher | Compare start `containment.instances` for exact coverage and level (S9 9.16.2). A conformance `peer` launcher has level `peer`, otherwise the level equals isolation. At L2 require image, profile and probe suite digests, named backend and profile probe result. For a GPU grant require `devices` in grant order with the locked GPU count and `gpu_mounts_digest` as in S9 9.16.2. Refuse either member without a grant. A failed probe cannot support a containment claim. Require the proxy record when any declaration has network grants. Evaluate current levels independently of inherited debug tags. |
| Result values | Locked message level and port kind | Check every commit and rejection against 7B.1, including full dynamic request and reply values. Recompute the full result digest on full commits. |
| Checkpoint and start state | Owned checkpoint and folded cut | Compare publication identity, cut, exclusions, lock, name, state digest and reference against the document, and compare the stored and folded state digests. A restore cites an earlier publication or derived start. A publication's document names its journal attempt and a preceding sequence. A derived start uses its own lock and repeats the origin's change set (7B.7). A fresh attempt has no changes. |
| Snapshot coverage | Checkpoint cut | Require one entry per live or initializing instance and no others. An author capture has a snapshot reference and a capture of `none` has null. |
| Host identity | Locked static instances and folded dynamic lifetimes | Check each `run.host_started.instance` at that sequence. Static launches may precede initialization. Dynamic launches may follow acceptance of an add or use a retained member of the start state. No launch after removal or end. Recovery may relaunch an instance. |
| Execution and retry | Scheduled call, then its most recent retry | Check the execution id, instance, failure reference and consecutive retry suffix and number at call, failure, retry and answer. A failed execution admits no more live evidence or commit. A retry continues the same batch with fresh evidence and charge. A catch-up failure can name the proposed next retry before it starts and does not count as a retry. On resume of a hold require `hold.operator_reissues`, a list in instance order of the failed executions held for reissue, including failures held while another hold was active. A held failure cannot be retried before that resume. Merge the orders for this hold with any still outstanding from earlier resumes. Reject duplicate orders for an execution and consume each order at its own retry with zero backoff. All other retries are automatic, at most three per original call across resumes. Check deterministic declaration, non-strict preset, call phase and absence of validity failure or uncertainty for either kind, and for automatic retries require the instance or group’s resolved `retry` to be `single_step` and the failure's `repeats` to be false (S10 10.5). |
| Evidence | Open advance of the source (S5 5.7.3) | Check live `instance`, `execution` and null tag before the answer or failure. A nullable id can only omit the identity of the unique open advance of that instance. Check `sequence` from 1 without gaps per execution. During that instance's catch-up require `caught_up`, original committed ids and a fresh sequence per repeated call. Check completed repetitions in commit order against the stated attempts and closing list. Evidence and network phases share one cursor per instance. A change of repeated execution must advance strictly in commit order. Only the last unfinished repetition may be absent from a failure or divergence list. A divergence's non-null `execution` identifies that last call and cannot be a completed one. |
| Network request | Attempt lock grants, route source choice and open execution | Check each phase's source, granted route (absent routes grant none), execution and call time. Bind phases by attempt and network number, with one settlement, contiguous segment offsets and a matching prior live intent where 7.7.1 requires it. Check `route_sources` against all non-deny targets and 7.12.3, even unused ones. Compare intent and settlement request identity and source mode. For live requests check destination and identity as below. A package target can stream without a live intent. An unresolved `mediator_lost` without intent requires earlier segments of that number on a package target. The settlement includes the released byte count and offsets. A retry may serve a recorded reply from its failed call. Package requests have no execution and can span component fences. Restore lists and outside-execution denials can have null execution and time. Catch-up uses the repeated id, with no new live dispatch, charge or recording consumption. |
| Charge and fence | Settlements and locked duration source | Apply [S7 7.8.4](S7-persistence.md#784-replay) and the charge forms in 7B.4. The execution fence also applies at failure and stop. An open intent or stream requires an incomplete prefix. |
| Terminal state | Folded `run.ended` consequence | A single `run.attempt_ended` must be last. Compare its condition with the first folded end, its violations with the fold and its state with the condition (`failure` means failed, `user_stop` stopped, otherwise succeeded). Before initialization a failure or stop may have null condition and end and empty violations. Success always requires an end. Compare terminal attempt metadata `state`, entire `end`, `violations` and `tags` with the journal. A non-null final `checkpoint` names a failure boundary published in the attempt. Compare final `not_deterministic` with the sorted set of instances whose catch-up diverged and with the attempt list (default empty). Interrupted cuts may precede the metadata update. |
| Retry totals | Count of `run.retried` records | Compare final record and finalized attempt `retried` with the count, and run `retried_executions` with the sum for finalized attempts. In each finalized attempt and run the tag `includes N retried executions` occurs exactly for a positive total N. An attempt whose final journal record precedes its terminal metadata update still contributes nothing. Between the terminal attempt update and the separate run update, the run count **and** tag may both still give exactly the sum before the last attempt. Treat this observable lag as incomplete verification of the run summary, withhold claims and reconcile it before creating another attempt. No partial increment or other discrepancy is allowed. |
| Export summaries and owned bytes | Journal cuts, metadata, lock and object closure | Recompute coverage, completeness, counts, warnings, protection and manifest references at export verification (7A.2). Content hashes cover bytes independently of these comparisons. |

#### Streamed replies

Use the phase forms of §7B.4. A live settlement with `response.segments`
requires preceding segment records.

| Settlement | Required comparison |
|---|---|
| Closes journaled segments | Check positive sizes and contiguous offsets from zero. Match the first segment's status and ordered headers to the settlement. Match the offsets to `response.segments`. The byte count equals the sum of the segment sizes, except that an `ok` final chunk released after settlement adds its size and one offset. A `not_delivered` settlement may include an undelivered tail in the count without an extra offset. |
| Recorded or cached hit with offsets and no journaled segments | Require a nonempty list of offsets starting at zero, strictly increasing and below the body length (`bytes.response` for digest-only bodies). For `ok` with a stored body, `bytes.response` equals its length. |

With segment records and a stored response body, check its length against
`bytes.response` and each segment's digest over the specified byte range.
If digest recording leaves only a body digest, compare it directly when one
segment covers the whole body. A journal interrupted before settlement can
have no published body to compare.

#### Live destination and identity

For a live intent or non-denied live settlement, require the canonical `scheme://host:port` of the selected route (S9 9.6.2).
Require the host syntax of S9 9.6.2 item 1, default HTTPS and the scheme's default
port unless overridden. A pin never replaces this authority. A literal requires its exact
canonical private address key and `private: true` (IPv6 without brackets in this record).
`*` covers only a valid non-literal host without a named route in the table, with HTTP
on 80 or HTTPS on 443. A route listing credentials requires a mediated identity in
that list and in the source's grants, scoped to the route host and paths, over HTTPS.
Otherwise require null credential. A denial may lack a route or record a rejected
authority or credential and proves no dispatch. A lost package stream may have null
authority because only the response head and segments were recorded.
