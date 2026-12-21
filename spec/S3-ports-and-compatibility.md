# S3. Ports, connections and compatibility

This chapter defines ports, connections, request routing, schema compatibility
and dynamic instances.

## 3.1 Ports

A port declaration has these fields:

| Field | Values |
|---|---|
| `name` | unique within the component |
| `direction` | `in` \| `out` |
| `schema` | `{id, version}` (3.2) |
| `role` | `data` (default), `control` (input only, [S2 §2.9](S2-component-model.md#29-control-inputs)), `request` or `reply` (§3.4) |

Port values MUST conform to their declared schema. The framework validates
outputs before it commits them ([S5 §5.14](S5-host-protocol.md#514-validation-duties-of-the-framework)).
For schema-shaped object references and their attachments see
[S5 §5.5.2](S5-host-protocol.md#552-schema),
[§5.7.2](S5-host-protocol.md#572-advance-and-advanced) and
[§5.10](S5-host-protocol.md#510-objects). [S7 §7.6.2](S7-persistence.md#762-recording-fidelity)
defines recording fidelity.

## 3.2 Schemas

1. **Identity.** A schema has a string id and a `major.minor` version.
    One id and version identify one document. The lock records its digest
    ([S6 §6.2](S6-declarations-and-locks.md#62-resolution)).

2. **Language.** The document's `format` is `awere.schema` and
    `format_version` identifies the language version. Its `version` identifies
    the schema itself. See the [schema language reference](schema/README.md#document)
    for document grammar and value validation.

3. **Evolution.** See the [document comparison rules](schema/README.md#evolution-check)
    for the changes a minor version may make, and §3.5 for how planning uses
    the comparison.

## 3.3 Connections

1. **What a connection is.** A connection links one output port of one instance to one input port of another instance. The run spec declares connections, and the lock fixes them (S6). Invalid endpoints or a request or reply role mismatch give `connection_invalid` (validity).

2. **Cardinality.** An output port MAY have several connections (fan-out: every receiver gets the value, with the same stamp, unless the output names a receiver, item 5). An input port MAY have several connections (fan-in). The input's `sender` field identifies the sender ([S5 5.7.2](S5-host-protocol.md#572-advance-and-advanced)). Inputs from several senders at the same instant are ordered by the lock, and inputs from one sender keep its emission order ([S4 4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch)).

3. **No hidden links.** Connections are explicit. The framework MUST NOT infer them from names, and MUST NOT insert components.

4. **The connection graph** is the graph of [S4 4.6](S4-time-and-scheduling.md#46-safe-time) for safe-time computation. A run-ending component adds the implicit term of [S4 4.12.2](S4-time-and-scheduling.md#4122-the-run-end-term-x), and dynamic instances add the terms of [S4 4.6.3](S4-time-and-scheduling.md#463-dynamic-instance-terms).

5. **Directed delivery.** An output on a plain `data` port MAY name one `receiver`, an instance, or a dynamic instance by its id within the run. It then goes only over that receiver's connections of the port, with the same stamp and position. A receiver with no connection from the port, by the lock or by a group, is a `protocol_violation`. A dynamic instance of a connected group that is not active at the output's position does not receive it, as for fan-out (3.8), also when the id never comes to exist: the output record holds `receiver` and no delivery. Ended and removed receivers are journaled as for fan-out. The graph, safe time, positions and input ids are those of fan-out ([S4 4.6](S4-time-and-scheduling.md#46-safe-time), 4.7.2).

## 3.4 Requests and replies

1. **Request.** A request is an output on a `request` port that carries a `request_id`, chosen by the sender. The id MUST be unique among the sender's *open* requests. A request is open from its emission until it is answered and its reply has been handed to the sender in a call; after that the id MAY be reused, and when the sender has ended or been removed it emits nothing more, so no id constrains it. Reuse after closure is safe because replies are routed by the framework-minted id of the delivered input (item 3), never by the sender's `request_id` alone. The framework keeps the open requests only, so its state does not grow with the number of requests of a run. A request whose id is open, or that repeats an id within one result, is a protocol violation ([S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return) item 7).

2. **Reply.** A reply is an output on a `reply` port. Its `reply_to` names the id of the request input that the replier received; input ids are minted by the framework ([S5 5.7.2](S5-host-protocol.md#572-advance-and-advanced)).

3. **Routing.**

    - A reply port delivers a reply only to the instance that sent the request. That instance receives it with `reply_to` set to its own `request_id`. The journal records both ids.
    - Planning MUST require one reverse connection per request connection, counting in each direction between each pair (`reply_connection_invalid`, validity). A return connection to a requester with no corresponding request connection is invalid. The return connections MUST use distinct reply output ports for the same requester. The replier chooses the port. A reply on a port without exactly one connection to that requester is a `protocol_violation` (`reply_unknown_request`) and leaves the request open.
    - Planning MUST bound fan-out over the whole graph. For each request output, sum the static destinations and the `max_instances` of each destination template connection. Refuse a sum above one with `request_fan_out_invalid` (validity). Count a template sender separately per member. With no active receiver at the request position, the request remains recorded and unanswered. A later activation after that position cannot answer it. Membership follows logical position even when commits arrive out of order.
    - A reply whose `reply_to` names no outstanding request delivered to the replying instance is a `protocol_violation`.
    - A request MUST NOT receive more than one reply.

4. **`wake_on`** ([S4 4.5.2](S4-time-and-scheduling.md#452-when-a-component-is-called)) refers to `request_id` values.

5. **External access** (model inference, the web, tools) is not a request of this section: it is a network request on a route of the instance, inside an execution, served by the mediator ([S9 9.6](S9-containment.md#96-network), [S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)).

## 3.5 Compatibility

1. **When a connection is compatible.** A connection from a sender port with schema (id, a.b) to a receiver port with schema (id, c.d) is compatible if and only if:

    - the ids are equal;
    - a = c (the same major version);
    - b ≤ d (the sender's minor version does not exceed the receiver's).

2. **Planning MUST refuse an incompatible connection** with `schema_incompatible` (validity) and stopped/why/fix. The fix names what would make it compatible, for example "use protocol X ≥ c.d" or "insert a converter component".

3. **A newer minor is checked against the older one.** When b < d, planning MUST also compare the two documents using the [schema evolution check](schema/README.md#evolution-check), and refuse with `schema_incompatible` if the newer one is not a valid minor of the older.

4. **No conversion at run time.** The framework MUST NOT convert a value implicitly.

## 3.6 Releases

For the schemas a release can carry, see
[S2 §2.3.1](S2-component-model.md#231-releases). For planning resolution, see
[S6 §6.2](S6-declarations-and-locks.md#62-resolution).

## 3.7 Converters

A converter is an ordinary causal component with an input of one schema and
an output of another. It adds a scheduled hop with its own lookahead and
duration ([S4 §4.4](S4-time-and-scheduling.md#44-component-timing-declarations)).

## 3.8 Dynamic instances

A dynamic group has instances of one component that its manager can add and
remove during a run.

1. **Groups.** See the [run spec](S6A-run-spec-format.md#dynamic-group) and
    [lock](S6B-lock-format.md#dynamic-group) for the group declaration and resolved fields.
    Each group has exactly one manager. Planning refuses any other number
    (`dynamic_instance_managers_invalid`), a manager that is not a static
    instance (`dynamic_instance_manager_unknown`), a `max_instances` below 1
    (`max_instances_invalid`), and a static instance named after the group or
    one of its possible members (`dynamic_instance_name_taken`). These are
    validity refusals. The manager's commits in logical position order
    determine adds, removals, assigned ids and occupancy. The manager
    can supply a new instance's configuration in its add request (item 2).

2. **Requests.** A manager declares a `data` output and a `data` input of
    [`awere.dynamic-instances` 1.0](schema/awere/schemas/dynamic-instances-1.0.json).
    Planning derives the `dynamic_instance_request` and
    `dynamic_instance_reply` port kinds from their directions. The schema
    defines the fields and variants of requests and replies. The manager
    emits `add` or `remove`. Changes to the run by the experimenter go
    through derive ([S10 §10.8](S10-run-control.md#108-change-sets)).

3. **Taking effect.** Let p be the position of the manager's `add` or `remove` output; for `add`, p is the **add position**. The change takes effect at (p.t, p.m + 1), the next microstep.

    - **On `add`,** the framework mints `<group>-N` as the instance id within the run, where N = 1, 2, 3, … counts accepted adds for the group. Across runs, use the run ID together with that id. The framework state stores the counters in [`dynamic_instance_counts`](S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1). The `added` reply echoes the caller's `name` or uses empty text when absent. Use the minted id for addressing, including `remove.instance`, and for the [shuffle key](S4-time-and-scheduling.md#472-order-within-a-batch). The framework launches a host, calls `initialize` at the add time p.t, and connects the dynamic instance per the group (the group's connections name it `instance`, as in `instance.port`). The dynamic instance's initial timers at the add time take the position (p.t, p.m + 1) ([S4 4.5.4](S4-time-and-scheduling.md#454-what-a-result-carries)).
    - **`max_instances`** bounds the accepted adds that have no committed remove. A dynamic instance that ended itself keeps its place until the manager commits its removal.
    - **The reply** is enqueued when the request is committed, from the reserved sender `awere`, on the manager's reply port, at (p.t, p.m + 1) ([S4 4.6.3](S4-time-and-scheduling.md#463-dynamic-instance-terms)). An `added` or `removed` reply identifies the instance by its in-run id `<group>-N`. An add can return `refused` with reason `max_instances` (the group is full), `unknown_group` or `not_authorized` (the requester is not the group's manager). A refusal is an event of the simulated world, not a failure.
    - **The reference.** A reply to a request that carried a `reference` repeats it unchanged, as the member `reference` of `added`, `removed` or `refused`, so that the manager matches each reply to its request whatever the order in which requests were emitted and answered. The framework adds no `reply_to`, no other member and no `reference` otherwise: a request without a `reference` gets a reply without one. A `reference` that is not text makes the request malformed (`dynamic_instance_request_invalid`). The framework resolves `awere.dynamic-instances` at 1.0; another version is an unknown schema.
    - **A dynamic instance's launch failure** is that dynamic instance's engineering failure (S10).
    - **On `remove`,** the framework enqueues `removed` or returns `refused` when the dynamic instance is unknown or already removed (`unknown_instance`), or of another manager's group (`not_authorized`). The dynamic instance is removed once its safe time reaches the removal position r = (p.t, p.m + 1): it has processed everything before r, and no input before r can still reach it ([S4 4.6.3](S4-time-and-scheduling.md#463-dynamic-instance-terms)). Inputs for it at or after r are journaled as "receiver removed" at that moment, and its host is closed. An instance that ended before removal is retired too; later inputs to any retired id use `receiver_removed`, whether or not it ended first. Inputs already journaled as `receiver_ended` before removal and the earlier end remain in the journal. Its earlier outputs remain.
    - **What a new dynamic instance receives.** A dynamic instance receives every output of its group's connections at or after its activation (p.t, p.m + 1), including outputs that a sender running ahead committed before the `add` was committed, except outputs directed to another receiver; outputs positioned before the activation never reach it.
    - A dynamic instance may also end itself with `end`.

4. **Safe time.** See [S4 §4.6.3](S4-time-and-scheduling.md#463-dynamic-instance-terms)
    for the virtual paths and removal bounds.

5. **Journaling.** Replay reproduces adds and removals exactly. See
    [S7B](S7B-record-formats.md) for `run.dynamic_instance` and
    `run.instance_initialized`.
