# S4. Time and scheduling

This chapter specifies logical time, call placement, safe scheduling and the
trajectory for framework contract 1.0.

## 4.1 Terminology

| Term | Definition |
|---|---|
| **Logical time** | The study’s own clock, in exact rational seconds. In a logical run it is independent of wall time. |
| **Timebase R** | The number of ticks per second of a run (4.2). |
| **Position** | A pair (t, m) of a nonnegative logical time t and a nonnegative integer microstep m, ordered lexicographically. Every event of a run has a position. |
| **Event** | A timer firing or an input taking effect at a component. |
| **Item** | A pending input or timer of a component. Each item has a position and a floor. |
| **Batch** | All of a component's items at one position. A call hands over one batch (4.5.3). |
| **Floor** | The earliest time at which an item permits an output (4.4.1). |
| **Stamp** | The logical time of an output: the time at which it was produced. A continuous receiver gets it at that time; a sampled receiver gets it at its effective time. |
| **Effective position** | The position at which an input takes effect at its receiver: the output's position; for a sampled receiver the next sample point (4.9); for an input held by `wake_on` its release position (4.5.2); for an input that falls inside a busy call, that component's τ after the call (4.5.4). |
| **Call** | One framework→component `advance` call and its result. One call is one execution. |
| **τ_j** | The position up to which component j's state is valid (4.5.4). It never decreases. |
| **N_j** | j's next known event: the earliest position among j's items, excluding inputs held by `wake_on` (4.5.2). It is ∞ if there are none. |
| **L_j** | j's declared lookahead (4.4). |
| **S_j** | j's safe time, a position (4.6). |
| **Bound B** | The position up to which a declared-duration component may advance in a call (4.5.3). Components see its time B.t. |
| **Declared-duration component** | A component with `duration_source: declared`, which reports its own `t_end` (4.4.2). |
| **Instance with routes** | An instance or dynamic instance whose lock lists at least one network route ([S9 9.6.2](S9-containment.md#962-routes)). |
| **Reported `t_end`** r | The `t_end` a declared-duration component returns (4.5.4). |
| **Charge** C | The logical time of a call's network requests (4.5.6). |
| **Charged end** t_e | The end of a call: r + C for a declared-duration call (r when C = 0), and the end of 4.8 item 3 for a measured call. |
| **Busy call** | A measured call, or a call with C > 0. Inputs and timers that fall inside it take effect at τ_j after it (4.5.4). |
| **Run-ending component** | A component that the lock authorizes to end the run (4.12). |
| **Quiescence** | No call is in flight, N_j = ∞ for every component, and no framework-scheduled event other than the logical end time is pending (4.12.1). |

## 4.2 Time representation

1. Logical time is a nonnegative exact rational number of seconds. An implementation MUST NOT use floating-point arithmetic for scheduling, safe time, stamps or timers.
2. Within a run, times are stored as nonnegative integer ticks over the run's timebase R.

    - The default R is 10⁹.
    - The lock extends R to the least common multiple of R and the denominators of every logical duration it declares, such as lookaheads, sampling periods and the end time. A run spec MAY set R explicitly instead.
    - Unless the run spec gives R explicitly, planning refuses an R whose tick range, 2⁶⁴/R seconds, is shorter than the logical end time, or shorter than 365 days when no end time is set (`timebase_range`, engineering).
    - A logical duration that cannot fit in unsigned 64-bit ticks at the chosen timebase is refused with `timebase_overflow` (engineering).
    - R is fixed for the life of a run and of every run derived from it.

3. **Rounding.** Values off the tick grid are rounded up to the next tick, once. Rounding up never moves an event earlier, so it cannot break the guarantees of 4.6.

    - The wire carries ticks only (S5). An SDK converts the author's rational durations of runtime values, such as declared durations and timer times, to ticks.
    - Durations in the manifest and the lock are rounded at planning, and the lock records both values. Route durations are the exception: the lock keeps them exact, and a call's charge, their sum, is rounded once (4.5.6).

4. Positions order events. Two events at the same logical time are ordered by microstep. Microsteps are framework-internal: components see times, not microsteps. One batch per call (4.5.3) makes this sufficient.
5. Field names distinguish the clocks:

    - `logical` is logical time, in ticks;
    - `monotonic` is a host-local monotonic clock, used only for durations;
    - `utc` is calendar time.

    A field MUST NOT carry monotonic time under a name that suggests calendar time.

## 4.3 Clock modes

The lock fixes one clock mode. In `logical` mode (the default), logical time
advances through component and route durations. An attempt runs only
advance-driven components. Planning refuses a live real component with
`real_component_in_logical_run` (validity). An advance-driven component can
represent it using recorded inputs or simulation.

In 0.9, requests to plan or execute a runnable `real_time` run are refused
with `real_time_unsupported` (engineering). See [4.10](#410-real-time-runs)
for declaration and lock planning.

## 4.4 Component timing declarations

Each component declares the following in its manifest; the values are fixed in the lock (S6).

| Declaration | Values | Default | Meaning |
|---|---|---|---|
| `driving` | `advance` \| `real` | `advance` | how the component is driven |
| `duration_source` | `declared` \| `measured` | `declared` | who determines how far a call advances (4.5, 4.8). The `hello` of the host protocol spells `declared` as `model` |
| `lookahead` | duration ≥ 0 | 0 | the promise of 4.4.1 |

The lock declares per instance:

| Setting | Values | Default |
|---|---|---|
| `input_acceptance` | `continuous` \| `sampled(p)`, p > 0 | `continuous` |
| `run_ending` | bool | false |

An instance's `duration_source` must agree with the manifest
(`duration_source_mismatch`, validity).

### 4.4.1 Lookahead and floors

1. **The promise.** The lookahead L_j is a promise: an output that an input causes is stamped no earlier than the input's effective time plus L_j. The framework enforces it through floors.
2. L_j = 0 means that j makes no promise. Zero is the default and is always allowed.
3. **Floors.** Every item has a floor, a time:

    - an input that takes effect at j at time t has floor t + L_j;
    - a timer at time T has floor max(T, f, t_p), where f is the floor of
      the call that set it and t_p is its effective time (4.5.4);
    - an input moved to τ_j has floor τ_j.t + L_j. A timer moved there keeps
      the later of its previous floor and τ_j.t.

    The floor of a call is the floor of its batch: the minimum floor over the batch's items. For a call without a batch (eager advance, 4.13) it is the minimum floor over j's items at dispatch, or the timer's own time if there are none. `initialize` counts as a call with floor t0; for an added dynamic instance, t0 is the add time ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)). Lookahead therefore delays only reactions to inputs. A step that crosses the bound and becomes a completion timer (4.5.3) keeps the floor of the activation that started it, and can emit at its completion time.

4. **Lower bound.** For an item or batch x at position (t, m) with floor f:

    ```
    lb(x) = (t, m + 1)   if f = t
            (f, 0)       if f > t
    ```

    A below-bound output is a `protocol_violation` with detail kind
    `output_below_lower_bound`. The detail gives the port, output time, lower
    bound, the input-effective-time plus lookahead calculation and the fix to
    give enough output delay or declare a smaller lookahead.

    The outputs of a call are never earlier than lb of its batch (4.5.5). The same function starts the path terms of safe time (4.6.1).

5. **`end` ignores lookahead.** A run-ending component MAY end at the activation that decides it (4.12). A monitor's L governs only its messages.
6. The framework enforces a declared L_j > 0 at the port (4.5.5). An implementation MUST NOT trust it without checking.
7. A measured component's L_j is its declared minimum (usually 0). The scheduler additionally uses the elapsed wall time of the call in flight (4.8).

### 4.4.2 Duration source

- **`declared`** (spelled `model` in the host protocol): the component reports `t_end` in logical time, from its own declared durations. The framework never measures the component. A call of an instance with routes adds the charge of its network requests (4.5.6).
- **`measured`:** the component reports no time at all. The framework measures each call (4.8).
- A network route states one of the same two sources for its requests (4.5.6, [S9 9.6.2](S9-containment.md#962-routes)). There is no third.

## 4.5 The `advance` call, scheduler side

S5 defines the message encoding and S2 the author-facing contract. This section defines the timing semantics.

### 4.5.1 Rules on components

The scheduler relies on R1–R3 of
[S2 2.5](S2-component-model.md#25-obligations-during-advance). It checks
outputs against their floors and the returned end time (4.5.5). The mediator
enforces the network restriction on activity outside a batch
([S9 9.6.8](S9-containment.md#968-what-the-mediator-does-with-a-request)).

### 4.5.2 When a component is called

1. Before each scheduling decision the framework computes N_j and S_j (4.6) for every advance-driven component j.
2. **Call condition.** j is called when N_j < S_j. A component whose next event is not before its safe time is not called. Also not called:

    - a component with N_j = ∞;
    - an ended component.

3. **`wake_on`.** A result MAY set `wake_on`: either replies to given request ids, satisfied by a reply to any one of them, or timers only.

    - Inputs that do not satisfy it are **held**. They stay in the framework and do not count for N_j. Timers always count.
    - Held inputs are released as follows:

        1. A matching reply releases the held inputs into the reply's batch: their effective position is the reply's position.
        2. Under `wake_on: timers`, held inputs are released into the next timer batch.

        - **A held input never takes effect before its own effective position.** A reply or timer batch releases into itself only the held inputs at or before its position; the others become pending at their own positions.

        3. While j waits under `wake_on: replies`, its timers still activate it. Held inputs stay held through such a call if its result sets the same `wake_on`.
        4. A call whose result changes or drops `wake_on` releases every held input that the new `wake_on` would not hold, at the later of (t_b, m_b + 1) and the input's own effective position, where (t_b, m_b) is that call's batch position. This covers dropping, narrowing and widening.

    - While j holds inputs that the batch does not release, they count for its bound (4.5.3) as one item at (t_b, m_b + 1), so a call cannot advance past the position at which item 4 would release them. When the batch satisfies `wake_on` (items 1 and 2), the held inputs at or before the batch join it and do not count, and those after it count as items at their own effective positions.
    - The journal records each released input's stamp and effective position.

4. **Measured components** are called when N_j < S_j, without a bound (4.8).
5. **Eager advance** MAY call a component with no event before S_j, but only under the policy of 4.13. The default policy is `never`. Eager advance never calls a component whose `wake_on` is unmet, nor an instance with routes.

**Shared recording routes.** For a callable instance j granted a recording route,
dispatch also requires, for every other live instance i granted that route, that i
has no call in flight and `(min(N_i, S_i), name_i) > (N_j, name_j)`. Compare
positions by tick and microstep and treat an absent position as infinity.
Use the sampled and measured bounds of 4.6. An initializing instance can first
run at the microstep after its add. The same lower bound applies to each possible
virtual instance from its manager's earliest add output in the safe-time graph.
If a virtual instance's name is still unknown, require its earliest position to
be strictly later. An instance granted a recording route cannot advance eagerly.

An instance in flight finishes before another user of the route dispatches.
If no call is in flight, perform all due framework events and initializations.
The least pending batch in the graph by position and name can then advance:
every other input bound lies strictly after that position, because an emission
from a pending batch advances at least one microstep, sampling never moves it
earlier, and the framework has settled earlier events. A virtual instance starts
strictly after its manager's possible batch. Hence no other recording user can
block this least batch. Any recordable position that competes with j is either
already known or bounded below by the relevant safe time or virtual add. Thus
the rule serializes the requests of each route in logical order, with no timer
or dependency between calls waiting on a reply.

### 4.5.3 What a call carries

1. **One batch per call.** A call hands over exactly one batch: every non-held input and every timer of j at the position N_j = (t_b, m_b), and nothing else.

    - Inputs and timers handed over are consumed. There is no per-input disposition. A component that wants to act on an input later keeps it in its own state.
    - The order of inputs within the batch follows 4.7.2.

2. **Bound.** The bound is

    ```
    B = min(S_j, the position of j's next item after the batch)
    ```

    - The scheduler MAY pass any B′ with (t_b, m_b + 1) ≤ B′ ≤ B. The bound used is journaled (S7).
    - The timers of a batch are handed over in ascending order of their ids.
    - A measured component gets no bound. A declared-duration call with S_j = ∞ and no later item also has no bound, except for an instance with routes. "No bound" has an explicit encoding (S5).
    - **An instance with routes**: every call with a batch of a declared-duration instance with routes has the tightest bound, B = (t_b, m_b + 1), whatever S_j is. The scheduler MUST NOT pass another. Its charged end may pass B; that is sound by the busy rule (4.5.4).

3. **The request carries:**

    - `t`: the time of τ_j;
    - the bound time B.t, or "no bound";
    - the batch: its timers, each with its id and time, and its inputs, each with its stamp and effective time.

    Microsteps are not sent.

4. **Within a call**, a declared-duration component processes the batch at t_b. It then MAY continue with its own activity in time order: internal timers, step completions and outputs delayed by lookahead, at times T > t_b only when T < B.t. Anything at or beyond B.t is returned as a timer. The component returns `t_end ≤ B.t`.

### 4.5.4 What a result carries

- `t_end`, for declared-duration components (the reported `t_end` r):

    - with t_b ≤ t_end ≤ B.t;
    - if the call emitted or ended, the time of the event that produced the outputs or the end (R3);
    - otherwise any time in that range. A component with nothing left to do SHOULD return B.t, or t_b when the call has no bound.

    The exact choice does not change results (4.14).

- `outputs`: all share the reported end before charging. The framework stamps them at the final end.
- `timers`: timers to set, each with a component-chosen id and a time, and timer ids to cancel.
- `wake_on`: optional (4.5.2).
- `end{outcome, reason}`: optional (4.12).

**Final positions.** In this table, E is the charged end t_e for a declared
call (4.5.6) or the measured end (4.8). Let b = (t_b, m_b) be the batch and
q = (E, m_b + 1) when E = t_b, or (E, 1) otherwise.

| What | Position |
|---|---|
| Outputs and `end` | q |
| τ_j after the call | q if there are outputs or E = t_b. Otherwise (E, 0), including a call that only ends |
| New timer at T > E | (T, 0) |
| New timer at T = E | τ_j after the call |
| New timer at T < E in a busy call | τ_j after the call |
| Pending timer that falls due inside a busy call | τ_j after the call |
| Input whose effective position is before τ_j after a busy call | τ_j after the call, whether the input arrives during the call or after its result |

A busy call is a measured call or a declared call with positive charge. The
scheduler records that it was busy. The checks on a new timer's original time
are in 4.5.5. A delay counts from the batch time in a busy call. Floors follow
the effective positions (4.4.1). If the result ends the instance, its pending
inputs are recorded as `receiver_ended` at their own positions.

- Timers returned by `initialize` take (T, 0). For an added dynamic instance, the add position is p, the position of the manager's `add` output ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)); the dynamic instance takes effect at (p.t, p.m + 1), and its initial timers at the add time take that position.
- A call without a batch (4.13) leaves τ_j unchanged if t_end = τ_j.t, and sets τ_j = (t_end, 0) otherwise.

**Timer table.** The component's pending timers are the framework's timer table for j. Timers and pending inputs are framework state.

1. Timer ids are strings, unique per instance.
2. Setting a timer with the id of a live timer replaces it.
3. Cancelling an unknown or already fired id is a journaled no-op.
4. Fired timers leave the table.
5. Within one result, the cancels apply before the timers set. A result that sets one id twice is refused (4.5.5).

### 4.5.5 Checks at return

The framework MUST check every result. A violation is a `protocol_violation` failure (S10), which is a validity failure: the result is not committed.

For a call with batch b at (t_b, m_b) and bound B, checks 1 to 4 use the
reported `t_end` r before the charge (4.5.6). Record the first failure as
`violation` in `run.rejected` ([S7B 7B.3](S7B-record-formats.md#7b3-causal-records)).

1. t_b ≤ `t_end` ≤ B.t.
2. Every output's stamp equals `t_end` (R3).
3. Every output's position (4.5.4) is at or after lb(b) (4.4.1) and at or before B. An output at `t_end` ≠ t_b additionally needs `t_end` < B.t. An `end` follows the same bound rule (it is at or before B, and needs `t_end` < B.t when `t_end` ≠ t_b) but not lb, because `end` ignores lookahead (4.4.1).
4. Every newly set timer has a time ≥ `t_end`, and no timer id is set twice in one result. For a measured component, which cannot know `t_end`, a timer needs only a time ≥ s, the batch time. See 4.5.4 for placement.
5. A call without a batch (eager advance, 4.13) produces no outputs and no `end`, and sets no timer before its previous N_j.
6. Inputs were consumed only from the batch handed over. The shape of the result guarantees this, because results do not name inputs.
7. A request's `request_id` is unique among the sender's open requests and within the result. A request is open until it is answered and the reply has been handed to the sender in a call ([S3 3.4](S3-ports-and-compatibility.md#34-requests-and-replies) item 1); after that its id MAY be reused. The framework state holds the requests whose reply is not yet committed (`outstanding`, [S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1)); a request whose reply is committed stays open while the reply input is pending or held at the sender.
8. An output that names a `receiver` ([S3 3.3](S3-ports-and-compatibility.md#33-connections) item 5) is on a plain port, else the result is the violation `output_receiver_not_allowed`. The receiver has a connection from the sender's port, or has the form `<group>-N`, with N a positive integer in plain decimal, for a group connected from that port, else the result is the violation `output_receiver_unknown`. The check reads only the connection graph, so it does not depend on the order of commits: whether a dynamic instance of a connected group exists yet is a fact of delivery, decided as for fan-out.

Apply the checks in this order:

1. `t_end_unexpected` for a measured result with `t_end`, or `t_end_missing`
   for a declared-duration result without it.
2. `t_end_before_batch`, then `t_end_beyond_bound` (check 1).
3. `stamp_not_t_end` (check 2, skipped in replay because stamps are absent).
4. For a call without a batch, `eager_output`, then `eager_end` (check 5).
   For a call with a batch, `output_below_lower_bound`, then
   `output_at_bound_time` (check 3).
5. For each timer in result order, `duplicate_timer_id`, `timer_before_t_end`,
   then `eager_timer_before_next_event` for an eager call. A missing previous
   N_j is infinity (checks 4 and 5).
6. For each output in result order, apply check 8, then the checks for its
   port kind:

    - Request: `request_without_id`, `request_id_reused` (check 7), then
      `reply_fields_on_message_port` if it supplies `reply_to`.
    - Reply: `reply_unknown_request` if `reply_to` is missing, names no
      delivered request, repeats a reply in this result, or the port has no
      unique route to the requester. Then `reply_fields_on_message_port` if
      it supplies `request_id`.
    - Dynamic-instance request: `dynamic_instance_request_invalid` unless
      the value is an object with `kind: add` and text `group`, or
      `kind: remove` and text `instance`. Optional `name` on add, `reason`
      on remove and `reference` on either must be text if present. Other
      members are checked by the port schema (S5).
    - Dynamic-instance reply: `output_on_framework_port`.
    - Plain message: `reply_fields_on_message_port` if it supplies
      `request_id` or `reply_to`.

The position rules make τ_j non-decreasing for every call that passes these checks.

### 4.5.6 Network requests and the charge

An execution's route durations use the same seconds as logical time. The
settlement format is in [S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements)
and replay-list matching is in [S7 7.12.5](S7-persistence.md#7125-replay-lists).

1. **Bound.** An instance with routes uses the tightest bound on each
    declared-duration call with a batch (4.5.3), so its reported r = t_b. Its
    published lower bound remains lb of the batch (4.6.1).
2. **Charge.** After the mediator fence
    ([S7 7.7.1](S7-persistence.md#771-network-records-and-the-fence)), select
    the `settled` records for the execution whose `charge` is present and
    non-null. Exclude catch-up repetitions as in
    [S7 7.8.4](S7-persistence.md#784-replay). For a declared-duration call,
    split the settlements into tagged and untagged exchanges. Compute:

    - **P**, the tagged critical path. For each task, start a clock at t_b.
      Process that task's sends and takes in sequence order
      ([S5 5.7.5](S5-host-protocol.md#575-network-in-an-execution)). At a send,
      its reply's arrival time is the task's clock plus the exact declared
      duration or measured interval length. At a take, move the clock to the
      later of its current time and that arrival. P is the latest final
      task clock or untaken reply arrival, minus t_b. With no tagged
      exchanges, P is zero. A task may not reuse a sequence number
      (`task_tag_repeated`).
    - **M**, the sum of all untagged declared durations, including concurrent
      requests.
    - **T**, the untagged measured time of item 3.

    C = P + M + T, rounded up once to the tick grid. The call's end is
    t_e = r + C. All outputs and the end share that stamp (4.5.4), including
    outputs produced before a later request. Without routes, C = 0.

3. **Interval groups.** Group measured intervals by `source_execution`,
    with a single live group for intervals with no source execution. Use
    the original interval for a recorded reply (4.5.7). Sum the lengths of
    the unions within each group. For a measured component, use this
    calculation over all its recorded settlements, tagged and untagged,
    excluding the live group, and round up once to obtain R in 4.8 item 3.
    A measured component with a declared route is refused at planning
    (`route_time_unprovable`, validity): its measured call time already
    includes live request time.
4. **Which exchanges carry a charge.** A settlement is transient if its
    outcome is other than `ok` or its response status is absent or 408, 429,
    502, 503 or 504. A declared route charges every other delivered reply,
    including 500. A transient
    declared settlement carries `charge: null`, takes zero logical time and
    invokes no duration source. A measured route still charges its
    interval, including a timeout. An unrouted name, a `deny` target and a
    network package's own requests cost nothing. The package's time is
    charged on the route that reached it
    ([S9 9.6.9](S9-containment.md#969-network-packages)). Failed executions
    contribute no charge. Compute a retry's charge from its own settlements,
    including any recorded exchanges it was served
    ([S10 10.5](S10-run-control.md#105-retries)).
5. **Scope.** The mediator permits execution requests only during an
    `advance` with a batch, and serves `restore` from its list only
    ([S9 9.6.8](S9-containment.md#968-what-the-mediator-does-with-a-request),
    [S7 7.12.5](S7-persistence.md#7125-replay-lists)). To use the network
    at startup, set a timer at t0. Initialization and restore have no charge.
6. **Busy placement.** Apply the final-position rules of
    [4.5.4](#454-what-a-result-carries).
7. **Records.** The framework computes the charge from settlements. It
    records r and C for a declared-duration commit, and R for a measured
    commit, with zero charge written as null. The fold uses these values
    without measuring again. Verification recomputes them from the journal
    ([S7 7.8.4](S7-persistence.md#784-replay)).
8. **Re-execution.** A measured route does not satisfy the `logical_time`
    hypothesis of [S7 7.9](S7-persistence.md#79-reproducibility-layers).

A declared call with routes has one bound partition. Its charge can only
move its output stamp later than the checked lower bound. Busy placement
depends on the final positions and therefore preserves that bound. The
[conformance vectors](#418-test-vectors) cover the bound, window crossings,
interval groups and task clocks in S4-V13 through S4-V17.

### 4.5.7 Network time: the upstream interval and the critical path

1. **Measured interval.** Use the live upstream socket's monotonic interval
    from the first byte written to the last byte read. Intent flush,
    credential placement, name resolution, connecting and release to the
    client are outside it. A fresh HTTPS connection starts writing with
    its TLS handshake. See [S9 9.6.8](S9-containment.md#968-what-the-mediator-does-with-a-request)
    for pooling. A reply served again uses its original interval.
2. **Tagged requests.** Compute the critical path by
    [4.5.6 item 2](#456-network-requests-and-the-charge).
3. **Declared duration.** The route supplies an exact constant, takes
    the duration from the target package (`from: "package"`) or uses a
    latency model (`model`) on any target
    ([S9 9.6.9](S9-containment.md#969-network-packages)). A computed
    duration is duration text of at most 64 characters, at most one day
    and a whole number of nanoseconds. Compute it at settlement only for
    non-transient exchanges and record it with the exchange. A real
    service's own duration header is never trusted.

    Replay uses the recorded settlement. Catch-up, retry and restore lists,
    recorded sources and recording targets keep a transient exchange void.
    For other replies they reuse a duration from the same package or model
    with the same parameters, and otherwise apply the route's duration
    source ([S9 9.10.3](S9-containment.md#9103-the-record-runnetwork)).
    If the duration cannot be computed, the exchange fails
    (`duration_invalid` or `latency_model_failed`), records what the client
    saw with no charge and reuses the recorded failure when serving it again.

## 4.6 Safe time

### 4.6.1 Definition

The **start** O_i of a component i is the earliest position at which i can emit. It is the minimum of lb(x) (4.4.1) over:

- i's items, excluding held inputs;
- while a call of i is in flight, that call's batch.

O_i = ∞ if there are none. Measured components in flight use 4.6.2. A declared-duration call of an instance with routes in flight publishes lb of its batch and never more, however long its network requests take (4.5.6).

An output at position q reaches its receiver k at k's effective position:

- e_k(q) = q for a continuous receiver;
- e_k(q) = (⌈q.t / p_k⌉ · p_k, 0) for a receiver sampled at period p_k, when q.t is not a sample point, and q itself when it is.

Use e_k both for delivery and for the path calculation below. The
journal records the original stamp and the effective time. Sampling is
enforced at delivery, and the bound still follows 4.5.3. Apply any later
deferral for `wake_on` (4.5.2) or a busy call (4.5.4).

An input that takes effect at k at position a lets k emit no earlier than lb_k(a): lb of an input of k at a, with floor a.t + L_k.

A **path into j** is a sequence i = k_0 → k_1 → … → k_n = j of connected components with n ≥ 1, where k_0 ≠ j and no k_r with r < n equals j. Its arrival position is:

```
a_1     = e_{k_1}( O_{k_0} )
a_{r+1} = e_{k_{r+1}}( lb_{k_r}(a_r) )        for r = 1 … n − 1
```

The **safe time** of j is

```
S_j = min( min over all paths P into j of a_n(P),
           F,
           X_j,
           R_j )
```

where:

- **F** is the earliest framework-scheduled event of the run: the logical end time, the next scheduled checkpoint (4.11), the next planned injection, or a pending end (4.12.3). A planned injection at time `at` in the lock (S6) takes the position (at, 0);
- **X_j** is the implicit run-end term of 4.12.2;
- **R_j** is the dynamic-instance removal term of 4.6.3. Once a `remove` of a dynamic instance m is committed, its removal position r caps S_m as well: S_m ≤ r.

The minimum over paths is a shortest-path computation over the connection graph, with the e and lb operators as monotone edge functions. Ended and removed components leave the graph. Paths through j itself are excluded. This exclusion is justified by R3: a reaction to j's own output can only arrive in a later call, at or after j's `t_end`.

### 4.6.2 Measured components in flight

For a measured call in flight with batch b = (s, m), the call contributes the following position to the minimum defining O_i, with the maximum taken in position order.

```
max(after(b), (s + max(w, L_i), 0))
```

Here after(b) = (s, m + 1). Before the request is fully written, w = 0. From then on w is elapsed wall time rounded down to the tick grid. It stops growing when `advanced` arrives (4.8).

Both positions are lower bounds. By 4.8 item 3 an output at s lands at after(b), even for d = 0, and any output at a later time follows it. Also w ≤ d and R ≥ 0, so s + max(w, L_i) ≤ s + max(d + R, L_i) = `t_end`. Live network time is already in w. Recorded intervals can only move the end later.

### 4.6.3 Dynamic-instance terms

Removal of a dynamic instance and release of its parked outputs happen only at
a `run.framework_event` of kind `settle`, naming `removed` instances and
`released` input ids. The live scheduler computes those decisions using the
terms below. Replay applies the lists and checks their consequences; trajectory
verification checks that no input before a live instance's removal position
arrived after removal. An already ended instance can be retired immediately.
Message limits remain computed from the frontier ([S7 7.8.1](S7-persistence.md#781-apply), [S7B 7B.3](S7B-record-formats.md#7b3-causal-records)).

Dynamic instances ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)) add two implicit terms.

1. **Virtual instances.** For each manager q of a group, a virtual instance v is a node of the graph. v has an edge from q and an edge to every receiver that the group connects dynamic instances to. An `add` output of q at position p takes effect at (p.t, p.m + 1), where v is activated. v's start is (p.t, p.m + 2): the dynamic instance's initial timers lie at (p.t, p.m + 1) with floor p.t (4.4.1), so its lookahead does not delay them.
2. **Removal.** A live dynamic instance m cannot advance past the point at which its manager could remove it. R_m is (u.t, u.m + 1), where u is the earliest emission of the group's manager q: the minimum of q's own start O_q and the emission lb_q(a) after every arrival a at q over a path that does not contain m (4.6.1). Unlike X, it starts from emissions, because a `remove` is an output. R_j = ∞ for components that are not dynamic instances.
3. **Delivery to dynamic instances.** Each group has exactly one manager ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)). A new dynamic instance receives every output of its group's connections at or after its activation, including outputs committed before its `add` was committed; outputs positioned before the activation never reach it. A live dynamic instance is removed once S_m reaches its removal position r: it has processed everything before r and no input before r can still reach it; inputs at or after r are journaled as "receiver removed". An instance that already ended is retired when its manager removes it, without another call or a live safe-time node. A later input to any retired id is journaled as `receiver_removed`, whether or not the instance ended first; the earlier end remains in the journal ([S7 7.8.1](S7-persistence.md#781-apply)). The removal also applies to later outputs of the same result. If removal is already pending when a busy call ends, retirement also covers inputs queued during that call; their drop reason is `receiver_removed`. A busy call of a dynamic instance (4.5.6, 4.8) may end past its removal position r: its outputs after r are kept and not delivered, journaled `sender_removed`.

A group whose dynamic instances connect only to the manager adds no path term, because paths back to the manager are excluded (4.6.1).

### 4.6.4 Guarantee

**Theorem.** If every component obeys R1–R3, no input with an effective position earlier than S_j can reach j after S_j has been computed.

*Sketch.*

- Every future input of j is the end of a causal chain.
- A chain that starts at another component i produces its first output no earlier than O_i. This holds by R1, the floors and the checks of 4.5.5, including for a call in flight.
- Each hop applies at least e_k and lb_k (R2, sampling).
- A chain that starts at j's own output starts at or after j's `t_end` (R3), and j has not advanced beyond that.
- Held inputs take effect at a release position that no call of j has passed (4.5.2).
- An input that falls inside a busy call takes effect at τ_j after it (4.5.4), which no call of j has passed. Paths through j keep lower bounds: a busy call publishes lb of its batch, or the position of 4.6.2 for a measured call.
- Framework-scheduled events are included through F, and changes of dynamic instances through 4.6.3.

### 4.6.5 Worked example

[S4-V1](vectors/scheduling-1-v1.json) gives the worked safe-time trace
for an A→B→C→A cycle with a measured component and a scheduled checkpoint.

## 4.7 Progress and same-instant order

### 4.7.1 Progress

When no call is in flight:

- If a framework-scheduled event at F is not after any N_j, the framework processes it first, then recomputes:

    - for a checkpoint at F, it captures (4.11);
    - for the logical end time, it ends the run;
    - for a planned injection, it makes the injected input pending at its target;
    - for a pending end, it ends the run (4.12.3).

    Several events at one position are processed in the order: pending end, checkpoint, logical end time, planned injection. A checkpoint at the logical end time is therefore taken before the run ends.

- Otherwise let j* be a component whose N is minimal. Then S_{j*} > N_{j*}:

    - every path term starts at some lb, which is after an N_i ≥ N_{j*};
    - X and R lie at least one microstep after an activation at or after N_{j*};
    - F is after N_{j*}.

So whenever no call is in flight, either a framework event is processed or at least one component can be called. The scheduler never deadlocks.

1. **Zero-lookahead cycles are allowed,** including the turn-based World↔Agent runs in which every reaction is instantaneous. Planning reports each zero-lookahead cycle as a notice and does not refuse it.
2. **Causal depth.** In zero-delay models, inputs that reach one receiver at one instant along different paths are ordered by causal depth, through their microsteps. Authors should model a delay where arrival order matters. Planning gives a notice for reconvergent zero-delay paths (S6).
3. **No progress guard.** An implementation MUST NOT end or fail a run because logical time does not advance. A run whose components keep acting at one instant without end is ended only by:

    - a lock end condition (4.12);
    - a user stop.

    A call that does not return is a matter for the watchdog (4.15).

### 4.7.2 Order within a batch

The inputs of one batch, which reach one receiver at the same effective position, are ordered by the lock setting `same_instant_order`, which is causal configuration:

| Setting | Order within a batch |
|---|---|
| `seeded_shuffle(seed)` (default) | a pseudorandom permutation determined by the seed, the receiver and the position |
| `priority(senders)` | inputs from the listed components first, in list order; the rest by `seeded_shuffle` |

1. The setting applies run-wide. Per-receiver overrides are allowed. Names
   in `priority` and `receivers` must name static instances of the run
   (`same_instant_order_instance_unknown`, validity).
2. **Shuffle key.** Each sender's key depends only on the seed, receiver, original position and sender name. This keeps the relative order of two senders unchanged when a derived run adds, removes or delays another sender. Instance names are causal ([S2 2.4](S2-component-model.md#24-lifecycle) item 6): renaming an instance can change its receivers' order and so the run. Run ids are not causal and do not enter the key.
3. **Permutation.**

    - A *tie group* is the set of inputs of one batch that share one original position q = (t, m) (item 5). In a batch that did not collapse, the whole batch is one tie group.
    - Let r be the receiver's lock instance name or `<group>-N`, and s a distinct sender name in the group (an instance name, `<group>-N` or `awere`).
    - Each sender s gets the key k_s = SHA-256 of the `awere-json-1` encoding ([S1 1.4](S1-data-model.md#14-canonical-encoding-awere-json-1)) of the list `[seed, r, t, m, s]`. seed, t (in ticks of the run's timebase R) and m are integers; r and s are strings.
    - The senders are ordered by ascending k_s, compared as unsigned byte strings. Each sender's inputs then keep that sender's emission order (item 4).
    - Under `priority(senders)`, the listed senders present in the group come first, in list order. The remaining senders are ordered by the rule above, using the run's shuffle seed, which planning chooses and records for `priority` as for `seeded_shuffle`.
    - Vectors: `spec/vectors/scheduling-1-order.json`.

4. Inputs from one sender keep that sender's emission order. For the framework sender `awere`, planned injections come first, then derive injections, then dynamic-instance replies, each in its own emission order.
5. **Collapsed batches.** When inputs from different original positions share one effective position (sampled, released by `wake_on`, or deferred by a busy call), they are ordered by original position first and shuffled only among ties.
6. When several components are callable at the same position, the order in which the framework calls them does not affect results: every input that reaches a receiver at one position is delivered in one batch, and callable components do not exchange inputs within that position. Calls MAY run in parallel.

## 4.8 Measured components

1. A measured component j is called when N_j < S_j, with no bound. The call hands over only the batch at N_j, and its logical start is s = N_j.t. The component performs one atomic step and returns.
2. **Measured duration.** The framework measures d on its own monotonic clock, from the moment the request is fully written to the moment the result is fully received.

    - Transport latency is part of d and MUST NOT be subtracted.
    - The framework records `round_trip` as metadata
      ([S7B 7B.3](S7B-record-formats.md#7b3-causal-records)).
    - d is rounded up to the tick grid; the in-flight w of 4.6.2 is rounded down.

3. `t_end = s + max(d + R, L_j)`, where R is the measured time of the call's requests served from records, the time T of 4.5.6 without the live group; live requests already lie inside d. A measured component takes `measured` routes only (4.5.6). All outputs are stamped `t_end`, at the position of 4.5.4: (t_end, 1), or (t_end, m_b + 1) when `t_end` = t_b.
4. **While the call is in flight,** its batch b contributes max(after(b), (s + max(w, L_j), 0)) to O_j (4.6.2). w stops growing when `advanced` arrives, so object transfer before commit does not extend it. When capacity is available, the scheduler can reconsider waiting batches at dispatch completion and as w grows. A wake only prompts a fresh check of N_j < S_j using observed progress. It supplies no input and advances no logical clock. Every w published for a call MUST be at most the d journaled for it. Verification checks it ([S7 7.8.4](S7-persistence.md#784-replay)).
5. **Placement.** Apply the busy-call rules of
   [4.5.4](#454-what-a-result-carries).

6. **Journaling.** d is journaled. Replay and catch-up use the journaled d and do not measure it again. Fresh calls in a restored or derived suffix measure their own durations; continuation equality requires `logical_time`, which measured components do not satisfy ([S7 7.9](S7-persistence.md#79-reproducibility-layers)).
7. **Experimental conditions.** Placement, hardware and concurrency
   affect d and are recorded (S6, S7). A candidate with a locked
   `concurrency_limit: n` can dispatch only while fewer than n measured
   calls are in flight. All measured calls count. A candidate with no
   limit has no check of its own.

8. **The component's side.** A measured component omits `t_end` ([S5 5.7.2](S5-host-protocol.md#572-advance-and-advanced)). A delay that it schedules becomes a timer at s plus the delay, placed by 4.5.4. The component conformance tests run a measured component, and an instance with routes, without the bound-partition test (4.14 item 3).

## 4.9 Sampled input acceptance

[4.6.1](#461-definition) defines the effective position for sampled input
acceptance. To act at its own step boundaries, a component can set a
completion timer and keep the intervening inputs in its own state.

## 4.10 Real-time runs

[4.3](#43-clock-modes) gives the refusal for runnable plans and execution.
[S6 6.4](S6-declarations-and-locks.md#64-causal-settings) defines clock
settings and [S6 6.6](S6-declarations-and-locks.md#66-planning-checks)
defines planning checks. See
[S6A A.3](S6A-run-spec-format.md#a3-objects) for the authored declaration and
[S6B B.2](S6B-lock-format.md#b2-members) for its lock encoding.
See the [deferred real-time design](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s4-time-and-scheduling).

See [S9 9.6.2](S9-containment.md#962-routes) for the network declaration check.

## 4.11 Checkpoints

### 4.11.1 Scheduled checkpoints

1. The lock MAY schedule checkpoints at logical times. The next scheduled checkpoint time T enters every safe time through F (4.6.1). No component therefore advances past T before the checkpoint is taken.
2. **When the framework captures.** The framework captures at T when no call is in flight and no component has a pending event at a position before (T, 0). The result is a single-time cut.

    - A call that started before T and ended after T, a measured call or a call whose charge crosses T (4.5.6), is recorded as "busy until t_e". Its outputs are channel state at their positions.

3. **Capture is always possible.** A component with `snapshot` MUST be capturable between any two calls. The framework never postpones a checkpoint because a component cannot be captured, and no `capturable` flag exists. Authoring styles that cannot meet this, such as suspended coroutines, are the SDK's business (S2).

### 4.11.2 On-demand checkpoints

1. A checkpoint that the user requests is an immediate mixed-time consistent cut. The framework stops dispatching new calls, lets the calls in flight complete, and captures.
2. Each component is captured at its own τ. Pending and held inputs are channel state. The checkpoint records each component's τ.
3. Single-time states come from scheduled checkpoints (4.11.1).

### 4.11.3 Changes applied to a checkpoint state

A derive ([S10 10.8](S10-run-control.md#108-change-sets)) may inject an input, or give a pending input a new position or value with `replace_pending`. Such a change is checked against the checkpoint's τ values.

1. **Placement.** The change becomes an item of its target at position q. A change at time t takes q = (t, m + 1), where m is the largest microstep at t among the positions of the state as it is when the change applies (the checkpoint's state with the earlier changes of the set applied, and, for a `replace_pending`, with the replaced input still at its old position, which therefore counts), or q = (t, 0) when no position lies at t. The positions that count are: every component's τ; every timer's position; the effective and the origin position of every pending and held input; the positions of the `unsettled` outputs; and the positions of the pending ends. Feed outputs, parked inputs, `last_event` and `latest_end` do not count. A `replace_pending` with a time is placed the same way; the input keeps its id and stamp and takes q as its origin and e(q) as its effective position. A `replace_pending` without a time keeps the input where it is, and the check of item 2 uses its current effective position: a held input whose effective position lies before τ_target cannot have its value replaced (`change_before_tau`, [S10 10.8.1](S10-run-control.md#1081-document-form)). A value-only replacement moves nothing and leaves `last_event` unchanged ([S7B 7B.5](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1)). For a sampled target the item lies at its effective position e(q) (4.9), and the check uses that position.
2. **Check.** The change is admissible only if:

    1. q ≥ τ_target;
    2. for every component k, every term of S_k that starts from the change is not earlier than τ_k. The change is treated as an item of the target at q, and the terms are the paths of 4.6.1, X_k (4.12.2) and the dynamic-instance terms of 4.6.3. Through X, an effect on a run-ending component r counts as an effect on every sender of r.

3. **Refusal.** Otherwise the derive refuses the change with a validity refusal ([S10 10.12](S10-run-control.md#1012-refusals)) that names the earliest acceptable time: the least time t ≥ the requested one at which the change, placed by item 1, passes item 2.
4. **An `inject` without a time** takes τ_target.t when the change placed there passes item 2, and otherwise the earliest acceptable time of item 3. Finding it needs the path terms of item 2.2. The derive therefore records the time it chose in the change set ([S7B 7B.7](S7B-record-formats.md#7b7-origin-awereorigin-1)), and a reader applies the recorded change without repeating item 2.

At a scheduled cut the recorded τ still governs the check for a busy
instance whose call crossed the cut (4.11.1). A change at the cut time
can therefore be refused.

## 4.12 End of a run

### 4.12.1 Conditions

A component's `end{outcome, reason}` ends that component only.

- The framework never calls it again.
- Inputs addressed to it are journaled as "receiver ended" and are not delivered, until a dynamic instance is retired by removal; later inputs to its retired id are journaled as `receiver_removed` (4.6.3).

A run ends when the first of the following happens:

1. a run-ending component (lock `run_ending: true`) returns `end`, which takes effect as a pending end (4.12.3);
2. every component has ended;
3. **quiescence:** no call in flight, N_j = ∞ for every component, and no framework-scheduled event other than the logical end time. Held inputs do not prevent quiescence; they are reported;
4. a lock end condition is reached:

    - a logical end time T_end, which enters F. Component events at or after
      (T_end, 0) are not processed. The framework event tie order is in 4.7.1;
    - `max_messages`, an optional per-component message limit, or an optional maximum number of microsteps within one instant (4.12.4). The microstep cap is like a delta-cycle limit and is off by default, because turn-based runs take many steps per instant;

5. the user stops the run (S10).

Planning refuses a checkpoint after the exact logical end (`checkpoint_after_end`)
or an injection at or after it (`injection_after_end`), both validity. It also
refuses otherwise earlier injections whose effective ticks reach or pass the
end after rounding and sampling (`injection_after_end`). This refusal lists
the affected destinations and authored times together and identifies the end
on the chosen time grid.

**Coverage.** Activity that sends no message is ended by the logical end time; same-instant loops by the microstep cap; hangs by the watchdog (4.15); cost by a run-ending budget component or the mediator (S9). When a run has no logical end time, no `max_messages` and no run-ending component, planning gives the notice "may not terminate" (S6).

**The end record states:**

- the condition that ended the run, and its position. For quiescence the position is the latest processed batch, committed output or origin of a timed change (S7B 7B.5); when every component has ended, it is the latest `end`;
- for an `end`, the component, its outcome and reason;
- each component's final τ;
- the components tagged under 4.12.3;
- for quiescence, the inputs held by `wake_on` and the requests that were never answered, so that a deadlock in the model can be seen;
- the protocol violations of the run, counted per component ([S10 10.7](S10-run-control.md#107-run-end-and-monitors)).

### 4.12.2 The run-end term X

The implicit term X_j bounds every component that sends to a run-ending component r.

- For each run-ending r and each component j with a connection j → r, r's earliest possible end is (a.t, a.m + 1), where a is the earliest of:

    - N_r;
    - the position of r's batch, while a call of r is in flight;
    - the arrival at r over every path into r (4.6.1) that does not start at j. A path may pass through j: it reaches j before r, so the path term of j is earlier than the end it gives, and S_j is the same as if such paths were excluded. One shortest-path computation per run-ending r then serves every j.

- X_j is the minimum of these ends over the run-ending components that j sends to, and ∞ for components that send to none.
- Floors do not apply, because `end` ignores lookahead (4.4.1).

Consequence: the components that r observes cannot advance past the moment at which r could end the run. Other components may run ahead.

### 4.12.3 Pending ends

The run end drains to the logically earliest `end`.

1. A returned `end` at position p (4.5.4) becomes a pending end, which enters F. The framework dispatches everything before p, lets the calls in flight complete, and then ends the run at p.

    - An earlier pending end supersedes a later one.
    - Events at exactly p are not processed: the end wins ties.

2. Outputs at p are committed and part of the trajectory, but their receivers do not process them. Outputs after p are kept, not delivered, and tagged "after run end". A busy call ends at t_e (4.5.6) whatever end is pending; the tag applies only at positions greater than p. An output at (T, 1) follows a logical end at (T, 0).
3. The run's result is its trajectory up to p: everything processed before p, and the outputs at p. A component that ran past p, because X does not bound it, is tagged: its state past p is not re-executable.
4. The final cut is consistent but not single-time. Pending inputs are its channel state, and the end record lists each component's final τ.

A user who needs a single-time end state schedules a logical end time instead.

### 4.12.4 Message limits

`max_messages` limits the committed outputs of a run or of one component.

1. **Counting.** It counts committed outputs on the sender side, one per output regardless of fan-out, so one broadcast replaced by N directed outputs counts N ([S3 3.3](S3-ports-and-compatibility.md#33-connections) item 5). Every output of a result counts, whatever its port: requests, replies and dynamic-instance requests included. Outputs replayed during catch-up never count. Outputs are ordered by (position, sender name, emission index).
2. **Reaching the limit.** The limit N is reached at the position q of the N-th output, and q becomes a pending end (4.12.3). All outputs at q count, so the total may exceed N.
3. **Frontier.** The framework determines q only from outputs below the frontier: the minimum of F and of every component's start O_i (4.6.1). Below it no further output can appear.
4. **Per-component limits** follow the same rule, counting that component's outputs.
5. **Microstep cap.** With a cap M, an output at a position (t, m) with m > M makes (t, M + 1) a pending end. Unlike the message limits, it is decided at the commit of that output, without the frontier: the output's position is final when it is committed, and the pending end it makes is the same whichever later outputs come. A commit that emits nothing makes none.

These limits do not depend on bound partitions or the eager-advance policy.

## 4.13 Eager advance

Eager advance is an engineering setting outside the lock. It preserves
the trajectory under the conditions of 4.14.

1. `never` (default) dispatches no eager calls. `threshold(Δ_min)` may
   dispatch j once S_j.t − τ_j.t ≥ Δ_min. Give the call the largest legal
   bound, min(S_j, N_j), which must be finite and strictly after τ_j.
   [S6 6.5](S6-declarations-and-locks.md#65-engineering-settings-outside-the-lock) gives the
   planning refusal for the recognized `adaptive` spelling.
2. Dispatch ordinary callable batches before eager calls.
3. An eager call has no batch. Its timer floor follows 4.4.1 and its
   result follows 4.5.5. Do not dispatch it while `wake_on` is unmet.
4. Only declared-duration instances without routes are eligible. The
   mediator denies network requests during an eager call
   ([S9 9.6.8](S9-containment.md#968-what-the-mediator-does-with-a-request)).
5. Journal the bound used. Replay reproduces the call.

## 4.14 Bound invariance

1. **Invariance.** For a component that obeys R1–R3, the observable trajectory of S4 4.19 is invariant under legal bounds, wall-time call dispatch and eager-advance policy. A library may use intermediate timers or multiple calls to complete the same step. Outputs, delivered inputs and their logical positions obey the trajectory rule. An instance with routes uses the tightest bound and has one partition. Final τ and the tags of 4.12.3 item 3 may depend on wall time as stated there.
2. **What is delivered but not locked.** Bounds are delivered to components but journaled rather than locked, justified by invariance. The **non-causal handles** are also delivered and not locked:

    - `environment` (S9), including the directories of `AWERE_DATA_MOUNTS` ([S5 5.2.1](S5-host-protocol.md#521-launch) item 6);
    - credentials;
    - execution ids;
    - input ids;
    - the caller's `PATH` at debug ([S5 5.2.1](S5-host-protocol.md#521-launch) item 6), which is neither locked nor recorded. An explicit `PATH` in the launch environment enters the lock;
    - the network variables and the CA file of a sandbox with routes ([S9 9.6.4](S9-containment.md#964-proxy-and-base-routes)).

    A component MUST NOT use non-causal handles to choose causal behavior. It MAY use the bound to partition its computation, provided the resulting trajectory obeys item 1. Logical time `t` is causal.

3. **Conformance.** S2 defines tests that rerun a component with a different bound partition, with another eager-advance policy and with varied non-causal handles, and require identical results. The bound-partition test is not run on an instance with routes, which has one partition.
4. **Measured components** and `measured` routes are excluded: their durations depend on wall time by design.

## 4.15 Timeouts

1. **Timeouts inside an experiment** are timers of the component that waits.

    - A component that waits for a reply sets a timer and treats its firing as a timeout. That is part of the model, and it is journaled like any other event.
    - The framework has no in-experiment timeout of its own.

2. **AWERE's own time mechanisms** are only two:

    - the **watchdog** of this section;
    - **quiescence detection** (4.12).

3. **The watchdog.**

    - It times each framework→component call separately on the framework's monotonic clock: from the moment the request is fully written until the result is fully received ([S5 5.8](S5-host-protocol.md#58-correlation-concurrency-and-flow-control)).
    - Queueing before dispatch and idle time between calls are never counted. The only other time excluded is framework-internal latency between "evidence record validated and its objects complete" and "receipt written". Host-controlled transfer time is counted.
    - Limits are declared per instance and per call type in the lock (S6). The default for `advance` is 1 hour.
    - A call that exceeds its limit is a `watchdog_timeout` failure of that component (S10). Components that are waiting are not executing, so their watchdogs do not run, and only the stuck component fails.

4. **The launch watchdog** starts when the launcher reports "running". Time spent queued, for example in Slurm, has its own limit, unbounded by default.
5. **Network waits.** The watchdog runs through network waits, so a long network execution needs a longer `advance` limit. A route's `timeout` ([S9 9.6.2](S9-containment.md#962-routes)) bounds one exchange in wall time. The drain after a result ([S7 7.7.1](S7-persistence.md#771-network-records-and-the-fence)) lies after the result and is not counted.

## 4.17 Reserved for future versions

The deferred multiple-batch design is recorded under S4 in `notes/DEFERRED.md`.

## 4.18 Test vectors

The [vector catalogue](vectors/README.md) lists the scheduling vectors
and their inputs, safe-time and bound results, and trajectories.

## 4.19 The trajectory

The trajectory of a run is what the run did, without what the scheduler chose.

1. **Document.** The trajectory is an `awere.trajectory` document, version 1:

    | Member | Entries | Order |
    |---|---|---|
    | `outputs` | `{sender, position, emission, port, value, request_id, reply_to}`, and `receiver` when the output names one; `value` is the digest of the value | (position, sender, emission) |
    | `inputs` | `{id, receiver, effective}`: an input handed over in a batch | (effective, receiver), then the order of 4.7.2 |
    | `drops` | `{id, receiver, effective, reason}` | (effective, id) |
    | `component_ends` | `{component, position, outcome, reason}` | (position, component) |
    | `dynamic_instances` | `{requester, position, emission, kind, group, instance, outcome, reason}` | (position, requester, emission) |
    | `run_end` | `null` while the run has not ended; `{ends}` for a draining end, otherwise `{ends, held, unanswered, violations}` of the end record | |

    `format` is `awere.trajectory`; `version` is `1`. The schema document is
    [`trajectory-1.0.json`](schema/awere/schemas/trajectory-1.0.json).

2. **The end position.** When the run ended by a condition that drains to a position p (the draining conditions `end`, `max_messages`, `component_max_messages`, `max_microsteps_per_instant` and `end_time`, the logical end time included; 4.12.1, 4.12.3), the trajectory holds the inputs with an effective position before p, and the outputs, drops, component ends and dynamic-instance changes at or before p.
    A drop due to a receiver ending or being removed counts only if that end or removal also lies at or before p, whether the input was queued or arrived later. The input keeps its delivery position for ordering. The actual worker cut, including held inputs, unanswered requests and violation counts, can reflect calls past p. These maps stay in the end record for diagnosis. At quiescence they remain in the trajectory.
3. **Not part of the trajectory:**

    - the order of journal records, and every execution id;
    - bounds, eager calls and the reported `t_end` of a call that emitted nothing;
    - timers: those set, cancelled and fired, and batches that hold only timers;
    - `wake_on`, τ values and cuts;
    - the final τ values, the components that ran past the end and the "after run end" tags (4.12.3);
    - an output after the end position;
    - a drop with the reason `before_activation`, which depends on the order of commits ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances));
    - a call that a failure-boundary cut left out ([S10 10.3](S10-run-control.md#103-holds));
    - durations and charges as such: they show in positions;
    - control records, evidence, views and network records.

4. **Attempts.** The trajectory of a run joins its attempts as [S7 7.3.3](S7-persistence.md#733-attempt) item 4 says: the latest attempt after its start cut, and before it the attempt it continues, up to that cut.
5. **Lineage.** The lineage trajectory of a derived run is the whole chain of its derivations: the prefix of the farthest source first, then each nearer source's prefix, then the run's own trajectory (item 4), whose end ends it. The prefix of a source S at checkpoint C is S's own trajectory (its attempts joined by item 4) up to C's cut, as a restore from C would continue it; it is empty when C is S's own `derived_start` checkpoint. A source that is itself derived contributes its own prefix and has its own source as the next level, up to a run that started fresh. Every level's source run is needed: without one of them there is no lineage trajectory ([S7 7.3.5](S7-persistence.md#735-checkpoint-identity-and-origin) item 5).
6. **Digest.** The trajectory digest is the digest ([S1 1.7](S1-data-model.md#17-digests)) of the document's `awere-json-1` encoding. Two runs have the same trajectory when their trajectory digests are equal. It is computed on replay and is not recorded.
7. For components that obey R1 to R3, the trajectory does not depend on bounds, on when calls happen or on the eager-advance policy (4.14).

S4-V18 (`trajectory-1.json`) pins the document and digest, including attempts joined
at a checkpoint, digest recording, draining ends and failure-boundary exclusions.
