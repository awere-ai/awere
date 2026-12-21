# S5. Host protocol

This chapter specifies host protocol **1.0**, of framework contract 1.0. Values list object references using sorted JSON pointers in `object_pointers`; snapshots contain named JSON or binary entries. Different majors do not communicate (5.6.1).

The timing semantics are in [S4](S4-time-and-scheduling.md), the component
contract in [S2](S2-component-model.md), snapshot storage in
[S7](S7-persistence.md), and containment in [S9](S9-containment.md).

## 5.1 Roles and trust

| Role | What it is | Trusted |
|---|---|---|
| **Framework** | the AWERE framework process that controls a run; one per run | yes |
| **Launcher** | the trusted framework-side service that starts, observes and terminates hosts | yes |
| **Host** | one operating-system process that speaks this protocol on behalf of component instances. It is normally an SDK's main program | **no** |
| **Component instance** | the author's object inside a host | **no** |

1. **One instance per host.** A host serves exactly one component instance. Instance-scoped messages name it (5.4).
2. **The host is not trusted.** The host and the component share one process, so component code can alter the SDK. Everything a host reports is a claim: declarations, digests, timings and diagnoses. Guarantees come only from:

    - checks made by the launcher before the start (5.2.1);
    - the framework's validation of every message (5.14);
    - the sandbox (S9);
    - conformance tests (5.16).

3. **Peers.** A host speaks this protocol only with the framework.
4. **Evaluators are not hosts** in protocol 1. They run on run exports and checkpoints ([S2 2.2](S2-component-model.md#22-categories), S8).

## 5.2 Launch and bootstrap

### 5.2.1 Launch

1. **Who launches.** The framework starts each host through the launcher named in the lock.

2. **Launch spec.** See [S6B B.2 Launch](S6B-lock-format.md#launch) for the locked members. The manifest supplies the entry and host command. The framework applies the requested isolation with a backend from [S9 9.4](S9-containment.md#94-isolation-levels-and-backends). The bootstrap contract is the same at debug and L2. For routed launches, see [S9 9.6.4](S9-containment.md#964-proxy-and-base-routes) for the listeners and proxy environment.

3. **Bundle and data.** For each attempt, the framework unpacks fresh code and verifies the package digest before starting any host of the package ([S2 2.3](S2-component-model.md#23-declarations) item 6). A digest mismatch prevents launch and is a validity failure (`launch_failure`, `digest_mismatch`). A modified pool package is handled under [S6 6.2](S6-declarations-and-locks.md#62-resolution) item 6. Code files have mode 0444 or 0555. At debug, code is shared by the attempt's instances of the package, and directories are writable by the owner. At L2, code is mounted read-only at `/awere/code`. The host MUST load the component's entry from within the launched bundle. The package digest covers the packaged code and data, including any bundled SDK. Dependencies supplied by the caller at debug or by the image at L2 belong to the component environment ([S9 9.4.3](S9-containment.md#943-level-independence-and-the-component-environment)).

    - Each attempt, including a restore, prepares package data afresh. At debug,
      copy ordinary package data below the instance's working directory. At L2,
      apply the copy and mount rules in [S9 9.4.9](S9-containment.md#949-component-environments-at-l2).
      Copies use directory mode 0755 and file mode 0644 or 0755. A failed copy
      gives `launch_failure` (`data_unavailable`). The framework records no
      changes to ordinary data.
    - At the end of a debug attempt, the framework checks the unpacked code again and records any changes under [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document).

4. **Lifetime.** A host serves one instance of one attempt, from launch to shutdown (5.13). Every retry or catch-up that starts a host uses a new process.

5. **Logs and internal launcher.** The launcher captures stdout and stderr as private diagnostic logs and redacts known credentials. Logs are outside the evidence and causal records. Record `peer` as the conformance suite's internal launcher containment level, with no tag for the peer ([S9 9.16.2](S9-containment.md#9162-effective-containment-record)). An authored run spec cannot select it (`launcher_internal`).

6. **Environment.** The local launcher passes only sanctioned variables and the locked launch environment. `HOME` and `TMPDIR` name the instance's scratch directory. At debug the launcher sets `LC_ALL=C.UTF-8` and passes the caller's `PATH` (or `/usr/local/bin:/usr/bin:/bin` if empty or absent). At L2 the component's image supplies `PATH`. The launch environment can override these defaults. The framework starts the program named by the manifest. The program finds its runtime through its first line and `PATH`. Route variables, the CA file and credential placeholders follow [S9 9.6.4](S9-containment.md#964-proxy-and-base-routes) and [S9 9.8](S9-containment.md#98-credentials).

    - `AWERE_DATA_MOUNTS` is a JSON object mapping every bound data entry, including optional defaults, to an absolute directory. At L2 this is the manifest mount (`/awere/work/<mount>` for a relative mount). At debug it is the host directory ([S9 9.4.3](S9-containment.md#943-level-independence-and-the-component-environment)). Treat it as a non-causal handle ([S4 4.14](S4-time-and-scheduling.md#414-bound-invariance)).
    - `AWERE_NETWORK_BINDINGS` is a JSON object in an environment string containing the locked map of bound names to route keys, or `{}` when empty. A dynamic instance receives its group's map. It carries no credentials, schemes, paths or pins. The launcher sets both maps after image and launch variables on every start. Their names are reserved, including against credential placeholders. They are delivered through the environment alone.

7. **Host program.** The locked command names a program relative to the bundle root, followed by fixed arguments. The launcher MUST resolve symlinks before running it and refuse a program outside the bundle or one that is not an executable regular file for the host's user. The refusal is a non-retryable `launch_failure` with stopped/why/fix. An escape is a validity failure. A missing command is `host_program_missing`. If the system cannot start a program that passed these checks, report the non-retryable `launch_failure` `host_not_started` with stopped/why/fix. The launcher sets `argv[0]` to the resolved absolute program path and passes the fixed arguments unchanged, followed by the bootstrap argument. The working directory is the instance's scratch directory (`/awere/work` at L2).

### 5.2.2 Bootstrap contract

1. **The bootstrap argument.** A host program is started with the path of a **bootstrap file** as its last argument. The fixed arguments of the declared command precede it (5.2.1 item 7). An implementation MAY instead pass `-` and write the file to the host's stdin.

    - The local profile uses `fd` or `unix`. TCP is reserved for a [transport extension](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s5-host-protocol).
    - Credentials MUST NOT appear in argv, the environment or the bootstrap file. Plaintext grants are sent after the handshake (5.9).

2. **The bootstrap file** is one JSON object in the encoding of 5.5:

    | Field | Content |
    |---|---|
    | `format`, `version` | the format identifier `awere.bootstrap` and its version written `major.minor` (`"1.0"`; the [format table](formats.md)), following [S0 §0.1](S0-versioning.md#01-versioned-things). Both members are required. Apply the compatibility rule below |
    | `protocol` | the framework's supported range, `{"major": 1, "minor_min": 0, "minor_max": n}` |
    | `connection` | `{"kind": "fd", "fd": n}` (inherited socket) or `{"kind": "unix", "path": p}` (Unix socket path) |
    | `frame_limit` | the framework's maximum frame size, in bytes |
    | `instance` | the instance id the host is to serve: the run spec's instance name, or a dynamic instance's name within the run (`<group>-N`). It is causal ([S2 2.4](S2-component-model.md#24-lifecycle) item 6) |
    | `entry` | the entry name from the manifest, interpreted only by the host program, for example `my_pkg:Pilot` for Python |
    | `bundle` | the absolute path of the launched component's bundle root: the code directory where the framework unpacked the bundle whose digest it verified (5.2.1 item 3). A host that loads code from the bundle takes the directory from here, never from its environment or its import path; a host that needs no other file of its bundle ignores the member. |
    | `timebase` | the run's timebase R in ticks per second ([S4 4.2](S4-time-and-scheduling.md#42-time-representation)), so that `hello` states `lookahead` in the run's ticks, exactly as the lock records it. `initialize` and `restore` carry the same R |

    - **Compatibility.** A host that reads bootstrap major 1 MUST accept every version `1.x` with a canonical nonnegative integer minor and ignore unknown members. A launcher may add optional members in a later minor. A host refuses an unsupported major with a fix to use a launcher that writes the host’s bootstrap major. It refuses a member that belongs to a different connection kind, such as a token in an `fd` connection.

3. **Entry names.** How a host interprets the entry is up to its implementation. It MUST resolve to code inside the verified bundle (5.2.1 item 3).

### 5.2.3 Launch watchdog

- The launch watchdog starts when the launcher reports `running`. The host MUST complete the handshake (5.6) within the launch limit of the lock (S6).
- Time spent `queued` has its own limit, unbounded by default.
- Exceeding either limit is a `launch_failure`.

## 5.3 Transport and framing

1. **Connections.**

    - For `fd`, the launcher supplies one end of a connected socket pair. For `unix`, the host connects to the named socket.
    - **Close-on-exec.** A host MUST clear inheritance on an inherited descriptor immediately after validating bootstrap and before loading or running component code. For `unix`, mark the endpoint close-on-exec as soon as it is opened. A program it executes MUST NOT inherit the connection. The containment probes check a child process ([S9 9.16.1](S9-containment.md#9161-probes)).

2. **One connection per host.** The connection carries every message of that host. A connection loss is `host_lost` (5.12). Protocol 1 has no transparent reconnect.
3. **Frames.** A frame is a 4-byte unsigned big-endian length L followed by L bytes:

    - The first byte of the body is the **frame kind**:

        - `0x00` is a message: the rest is one UTF-8 JSON envelope (5.4);
        - `0x01` is an object chunk (5.10.3).

    - L counts the kind byte. A receiver MUST refuse a frame with L = 0 or with an unknown kind byte.
    - L MUST NOT exceed the frame limit, and a receiver MUST refuse a larger frame without reading its body. Before `welcome` the limit is 1 MiB; after it, the negotiated limit applies (5.6).

## 5.4 Envelope

A message frame carries exactly one JSON object with these members:

| Member | Type | Meaning |
|---|---|---|
| `id` | integer | message id. It is unique per connection and direction, and increases from 1 |
| `re` | integer or absent | the `id` of the message this one answers |
| `instance` | string | the component instance id, or `""` for connection-level messages. The schema states which applies to each kind |
| `kind` | string | the message kind (5.7) |
| `body` | object | the kind-specific body, defined by the schema (5.5.2) |

A receiver MUST refuse a missing or extra member, and a duplicate or non-increasing `id`. The protocol version is negotiated once (5.6) and not repeated per message.

## 5.5 Encoding and schema

### 5.5.1 Text

- Senders write message bodies with the canonical `awere-json-1` writer of [S1 §1.4](S1-data-model.md#14-canonical-encoding-awere-json-1): sorted keys, no insignificant whitespace, UTF-8, no NaN or infinities, and S1's number and string rules.
- Receivers enforce S1's decoding rules: they MUST refuse invalid UTF-8, invalid JSON, duplicate keys and values outside S1's ranges. They do not refuse bytes merely for being non-canonical.

### 5.5.2 Schema

1. The [host-protocol schema](schema/awere/schemas/host-protocol-1.0.json) is normative, one schema per minor version. It uses the [schema language](schema/README.md#document). The [schema guide](schema/README.md) defines the annotations in variant and field descriptions for direction, instance scope, correlation, answer kinds and feature gates. SDKs SHOULD generate their bindings from the schema.
2. `Ticks` is an integer from 0 to 2^64−1 in the run's timebase ([S4 4.2](S4-time-and-scheduling.md#42-time-representation)). `Digest` is `sha256:` followed by 64 lowercase hex digits. These are protocol types. Components agree on the time values they exchange through their port schemas. An `object` position in a port schema uses a reference with one of its declared media types (5.7.2, 5.10.1). An ordinary value with that shape, including under `any`, is data.
3. Encode portable values directly as JSON, without language tags (S1).
4. A sender MAY omit an optional field equal to its schema default. The receiver MUST apply that default. An optional field with no default stays absent.
5. A receiver MUST refuse unknown fields, enum values and union variants. A sender MUST use only fields, kinds and variants allowed by the negotiated minor and features.

## 5.6 Handshake

The first message on a connection is `hello` from the host. The framework answers with `welcome`, or with `protocol_error` and then closes the connection.

**`hello`** (host → framework):

| Field | Content |
|---|---|
| `versions` | `map<string, {minor_min, minor_max}>`, keyed by the major version in decimal, that the host supports |
| `implementation` | `{name, version}` of the host implementation (an SDK or a host written directly) |
| `features` | `set<string>` of named optional features (5.6.1) |
| `token` | Omitted for local connections. The schema and handshake vectors describe the optional token check. |
| `instance` | the instance id from the bootstrap file |
| `declarations` | a restatement of the loaded component's declarations (S2): category, ports, driving, duration source, lookahead, snapshot, deterministic, retry. The manifest, run spec and lock use `declared` for the duration source called `model` on the wire. An omitted member takes the schema's default, which is the manifest's: an omitted `deterministic` is false, as in the manifest ([S2 2.3](S2-component-model.md#23-declarations)), and `retry` is the resolved value |
| `limits` | the host's maximum frame size, maximum chunk size and maximum unacknowledged evidence messages |

**The framework then:**

1. Restricts its version offer to the locked manifest’s range and chooses the highest common major and minor with the host. With no overlap, it sends `protocol_error` with stopped/why/fix, naming the ranges and the version that would work.
2. Checks the instance. If a token check is configured, it also checks the token.
3. Compares `declarations` with the manifest recorded in the lock, not with lock overrides. A difference is a `launch_failure`. It is not retried: the attempt holds with a fix (S10). The ports are compared as a set keyed by name, not in order. This comparison is a consistency check on a claim. The object's identity was already verified by the launcher (5.2.1).
4. Checks that the host offers every feature implied by its own locked manifest and every feature the manifest declares that the framework supports. A missing feature is a refusal with stopped/why/fix, even if it is absent from the run-wide lock summary ([S6B B.2](S6B-lock-format.md#b2-members)). The features in use are the intersection of the host and framework offers, subject to the negotiated minor.

**`welcome`** (framework → host):

| Field | Content |
|---|---|
| `version` | `{major, minor}` chosen |
| `features` | `set<string>` in use |
| `limits` | the frame limit, chunk size and evidence window, each the minimum of both sides but at least 1 MiB, 64 KiB and 1 respectively. The chunk payload is the minimum of the two peers’ chunk limits after the floor and the negotiated frame limit minus 41 bytes (5.10.3). The framework also announces per-message bounds. `max_requests` counts output request ids and `wake_on` ids separately in each result, even if earlier requests remain outstanding. `max_timers` bounds the initial timers and each result's set and cancel lists separately. `max_digests` bounds each `offer`, `want` or `unavailable` |
| `staging` | reserved for `shared_object_store` (5.10.4); omitted in the local profile |
| `heartbeat` | for real components (5.11): the heartbeat interval and tolerance in milliseconds; absent otherwise |

### 5.6.1 Versions and features

- **Major versions** change incompatibly, and different majors do not communicate.
- **Minor versions** only add optional fields, message kinds and union variants.
- **Skew between host and framework.** A host program need not be built with the framework: it may come from another SDK version, another environment or another language (5.2.1 item 7). A version refusal fails the launch without retry. Negotiation uses the version ranges and feature offers (5.6). Implementation versions are recorded as in 5.15.
- **Named features** are defined in this chapter and intersected during negotiation. Features of 1.0:

    - `wake_on` ([S4 4.5.2](S4-time-and-scheduling.md#452-when-a-component-is-called)), required on a connection that uses it;
    - `measured` ([S4 4.8](S4-time-and-scheduling.md#48-measured-components)): the host omits `t_end`, and the framework measures the call;
    - `real_component` (5.11);
    - `directed_delivery` ([S3 3.3](S3-ports-and-compatibility.md#33-connections) item 5): an output may name a `receiver`.

    A feature defined for a later minor MUST NOT be in use on a connection that
    negotiated a lower minor.

    The one-way host-to-framework message `view` (5.7.3) and the optional members
    `task_steps` of `advanced` (5.7.2) and `open_tasks` of `captured` (5.7.4) are
    part of the protocol without feature negotiation.

    For the proposed `multi_batch` feature, see the [deferred designs](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s5-host-protocol).

## 5.7 Message catalogue

Only the bodies are summarised here; the schema is normative. Times are `Ticks` (5.5.2).

### 5.7.1 Lifecycle calls (framework → host; the host answers with `re`)

| Kind | Body | Answer |
|---|---|---|
| `initialize` | `config` (`any`), `timebase` (int, R), `t0`, `environment` (S9 component environment: scratch directory, workspace paths) | `initialized{timers}`, or `failure` |
| `restore` | `config`, `timebase`, `t` (the component's τ at the cut), `environment`, `snapshot` (5.7.4) | `restored`; `refused{reason}` (a normal answer, not a failure); or `failure` |
| `advance` | 5.7.2 | `advanced` (5.7.2), or `failure` |
| `capture` | (empty) | `captured{snapshot}` (5.7.4), or `failure` |
| `close` | `reason` | `closed` on success or `failure` on error; the host then exits (5.13) |

**Rules:**

- `initialize` produces no outputs and returns zero or more timers. [S4 §4.5](S4-time-and-scheduling.md#45-the-advance-call-scheduler-side) governs the first call. A real component returns no timers (5.11).
- Timers and pending inputs are framework state. `restore` does not carry them, and a snapshot does not contain them.
- After `refused`, the framework closes the host and the attempt holds with the component's reason; there is no fallback to `initialize` (S10).
- A component with the `snapshot` capability MUST answer `capture` between any two calls ([S4 4.11](S4-time-and-scheduling.md#411-checkpoints)). A host that declares `snapshot: false` answers `capture` with `failure` (code `snapshot_unavailable`) and `restore` with `refused{reason}`.
- When the framework has validated a `captured` snapshot and its objects are complete, it sends `captured_ok` with `re` naming the `captured` message. That snapshot becomes the host's baseline (5.7.4).

### 5.7.2 `advance` and `advanced`

**`advance`:**

| Field | Content |
|---|---|
| `execution` | the execution id (string), a non-causal handle ([S4 4.14](S4-time-and-scheduling.md#414-bound-invariance)). It is derived deterministically: for a call with a batch, from (attempt, instance, batch position); for the k-th retry, the failed call's id followed by `/retry-k`; for an eager call, from (attempt, instance, `eager`, the position of τ_j, n), where n numbers the eager calls made from that τ_j. Catch-up calls reuse the journaled ids ([S10 10.6](S10-run-control.md#106-catch-up-after-a-failure)) |
| `t` | the time of τ_j |
| `bound` | a tagged union: `{kind: "time", at}` with the bound time ([S4 4.5.3](S4-time-and-scheduling.md#453-what-a-call-carries)), or `{kind: "none"}` for measured components and unbounded calls |
| `timers_due` | `list<{id, at}>`: the timers of the batch ([S4 4.5.3](S4-time-and-scheduling.md#453-what-a-call-carries)) |
| `inputs` | `list<input>`: the inputs of the batch, in the order of [S4 4.7.2](S4-time-and-scheduling.md#472-order-within-a-batch) |

**`input`:**

| Field | Content |
|---|---|
| `id` | the input id (string), derived deterministically from (output position, sender, emission index, receiver instance, receiver port). `reply_to` and `replace_pending` ([S10 10.8](S10-run-control.md#108-change-sets)) name inputs by this id |
| `port` | the receiving port |
| `stamp` | the time the sender produced it |
| `effective` | the time it takes effect. It differs from `stamp` for a sampled receiver, for an input released by `wake_on` and for an input deferred by a busy component ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge) item 6) |
| `value` | a portable value (5.5.2) |
| `object_pointers` | `list<pointer>`, default empty: the objects inside `value` (below) |
| `reply_to` | optional: for a reply delivered to its requester, the requester's own `request_id` ([S3 3.4](S3-ports-and-compatibility.md#34-requests-and-replies)) |
| `sender` | the sending instance id, or the reserved sender `awere` for inputs the framework originates: injections ([S10 10.9](S10-run-control.md#109-injections)) and replies to dynamic-instance requests ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)) |

**`advanced`:**

| Field | Content |
|---|---|
| `t_end` | the reported `t_end` of a declared-duration component ([S4 4.5.4](S4-time-and-scheduling.md#454-what-a-result-carries)); absent for measured components. The charge of the call's network requests is the framework's ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)), never the host's |
| `outputs` | `list<{port, value, object_pointers, request_id?, reply_to?, receiver?}>`, all stamped `t_end` by the framework. `receiver` (feature `directed_delivery`) names the one receiver of an output on a plain port ([S3 3.3](S3-ports-and-compatibility.md#33-connections) item 5). `value` and `object_pointers` are as in `input`. `request_id` (component-chosen) names an output on a request port that expects a reply. `reply_to` on a reply port names the id of the delivered request input ([S3 3.4](S3-ports-and-compatibility.md#34-requests-and-replies)) |
| `timers` | `{set: list<{id, at}>, cancel: list<id>}`, with string ids ([S4 4.5.4](S4-time-and-scheduling.md#454-what-a-result-carries)) |
| `wake_on` | optional: `{kind: "replies", ids: list<request_id>}`, satisfied by a reply to any one of them, or `{kind: "timers"}` (feature `wake_on`) |
| `end` | optional: `{outcome: string, reason: string}` |
| `task_steps` | optional: the ids of the tasks that ran in this call, and `handler` if a plain handler ran. `run.committed` keeps it ([S7B 7B.3](S7B-record-formats.md#7b3-causal-records)). See [S7 7.12.5](S7-persistence.md#7125-replay-lists) for attributing exchanges to tasks |

- Each `advance` carries at most one position batch. Timers and inputs handed over are consumed ([S4 4.5.3](S4-time-and-scheduling.md#453-what-a-call-carries)).
- The framework checks the result against [S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return) and 5.14.

**Objects inside a value.** A value is always a portable value. An object travels as its reference `{digest, size, media_type}` (5.10.1) at the place where the port's schema declares an object (5.5.2), and the message lists the place in `object_pointers`: the JSON pointer (RFC 6901) of the reference in `value`, `""` when the value is one object. The value carries no marker and the list carries no second copy of the reference: a receiver and every record find the objects by the pointers, never by the value's shape.

1. **Well formed.** The list is sorted by Unicode code point without repeats. Each pointer resolves to an object with exactly a digest, a nonnegative integer size and a media-type string. The pointer codec refuses a violation with `object_pointers_invalid`. The transfer layer checks the applicable size limit and media-type grammar (5.10.1).
2. **Exact.** For an output, the list is exactly the positions where the port's schema declares an object, in that order: the framework finds them with the schema and refuses a mismatch with `output_objects_invalid` (a `protocol_violation`, 5.14). An input carries the list of the output it came from.
3. **Transfer.** The listed objects travel by 5.10: the framework holds them before it commits the output, and a host holds an input's objects before the `advance` that delivers it runs the component.

### 5.7.3 Evidence (host → framework during an execution)

| Kind | Body | Answer |
|---|---|---|
| `evidence` | `execution`, `sequence` (integer, starts at 1 and increments by exactly one for every evidence message in the execution), `record` (`any`, S7 evidence record), `object_pointers` (`list<pointer>`, the pointers of the objects inside `record`, as in 5.7.2 item 1) | `evidence_receipt{sequence}` |

**`view`** (host to framework, with no answer). `{execution, format, sequence,
sync?, data}` carries a projection in a format the manifest declares. For each
execution the sender starts `sequence` at 1 and increments it by one for each
view sent. Views carry no objects and use no receipt or evidence window. The
connection MUST read every view without checking execution context or sequence
order. See [S8 8.2](S8-observation.md#82-views) for redaction, discard,
retention and loss.

1. Evidence MAY be sent only while an `advance` of that instance is in flight, and before its answer. Real components send none (5.11).
2. **Window.** At most the negotiated number of evidence messages, at least 1, may be unacknowledged. The host waits for receipts beyond that. This is backpressure, not a timeout.
3. **Receipts.** A receipt means that the record is validated and its objects are complete. It does not mean that the record is durable.
4. **Objects.** Referenced objects are transferred by 5.10 before the receipt is issued; an object the framework already holds is not sent again.
5. **Failed executions.** Evidence received during an execution that ends in `failure` is kept and marked as coming from a failed execution.
6. **Never delivered.** Evidence is never delivered to a causal component.

### 5.7.4 Snapshot

A snapshot is `{entries: map<name, entry>}`: a set of named entries. To the framework each entry is JSON or binary. It stores every entry, returns every entry on restore and parses none. How a component's state maps to entries (one entry per part, objects grouped or compressed into one binary, large JSON stored as a binary) is the SDK's choice and part of the component's state; the framework knows nothing of that layout, and the SDK nothing of how the framework stores objects ([S7 7.4.1](S7-persistence.md#741-working-store)). An entry is a tagged union:

| Variant | Meaning |
|---|---|
| `json{value}` | a portable value |
| `binary{object}` | an object reference `{digest, size, media_type}` (5.10.1); the bytes travel by 5.10 |
| `unchanged{entry_id}` | the entry is unchanged since the host's baseline; only in `captured` |

The **entry id** of a `json` or `binary` entry is the S1 digest of the canonical encoding of the entry itself, kind included: `{"kind": "json", "value": value}` or `{"kind": "binary", "object": {"digest": ..., "media_type": ..., "size": ...}}`. It covers the media type of a binary entry, and a JSON value that has the shape of a reference is never the same entry as a binary one, so `unchanged` cannot hide a change.

1. **Size.** All entries of a snapshot together fit one `captured` frame (the frame limit, 5.6). Apply the transfer size limit to each binary object (5.10.2 item 4).
2. **Baseline.** A host's baseline is the snapshot most recently confirmed by `captured_ok`, or restored by `restore`, on this connection. The baseline is a value. The host keeps a copy of the confirmed or restored entries, so later changes to the component's data do not change it.
3. **Capture.** On capture the host sends `captured` with the entries and the optional `open_tasks`: the ids of the tasks that are open, in start order. The framework keeps the network exchanges of those tasks with the checkpoint (5.7.5, [S7 7.12.5](S7-persistence.md#7125-replay-lists)). The objects it references are transferred by 5.10, so only objects the framework lacks travel.
4. **Restore.** The framework sends every entry, without `unchanged`. The host fetches the objects of binary entries with `want` (5.10) before the component restores.
5. **Resolving `unchanged`.** The framework resolves `unchanged{entry_id}` against the baseline entry with the same name, which MUST have that entry id. No baseline, or a different entry id, is a `protocol_violation`.

6. **Snapshot directories.** A snapshot is not all that a component keeps: the manifest's `snapshot_directories` and `output_directories` ([S2 2.3](S2-component-model.md#23-declarations) items 10 and 12) name directories that the framework captures and restores itself, from outside the host, and the host writes nothing for them. The framework walks them after it has received `captured` and before it sends `captured_ok`, at the call boundary, where no call of this instance is in flight and component code is idle (item 1 of 5.8). On a start from a checkpoint, and on a catch-up, it writes them back after the fresh working directory and data (5.2.1 item 3) and before the host starts, so the files are in place when `restore` arrives. A host MUST NOT assume that a directory it declared is empty at `initialize`, and MUST NOT write into one between `captured` and `captured_ok` (the capture detects a change as `capture_torn`; it does not prevent it). Directory capture can fail after `captured` and before `captured_ok`. Directory restore checks run before host launch. The framework reports these failures with `finder: framework`.

    | Code | When |
    |---|---|
    | `directory_capture_refused` | A directory holds a device, an entry that cannot be read, a tree beyond the depth, entry or path-byte bounds of [S7 7.11.1](S7-persistence.md#7111-composition), a granted credential in a name or a file, an outward link at `debug`; or the files of the instance's snapshot and output directories together are larger than `options.snapshot_directory_bytes` (S6A; 16 GiB by default), counted by apparent size before any file past the limit is read |
    | `capture_torn` | A file changed size, modification time, change time or inode while it was read, or a directory changed its entries while it was walked (detection, not proof: a write within one clock tick can pass) |
    | `directory_restore_refused` | A tree that no capture could have written (a mode beyond the permission bits, an invalid name or link escape, unsorted or repeated entries, or an invalid subtree), an outward link at `debug`, or a tree of a directory that the manifest no longer declares |

    Directories use the hierarchical tree format of [S7 7.11.1](S7-persistence.md#7111-composition). Sockets are kept as nodes without content and omitted at restore with a notice. Non-UTF-8 name and link bytes use that format's canonical escape. Both `snapshot_directories` and `output_directories` are captured into checkpoints.

Object references on the wire name whole objects.

### 5.7.5 Network in an execution

Network exchanges use the mediator's HTTP interface. See [S9 9.6.8](S9-containment.md#968-what-the-mediator-does-with-a-request) for admission, task tags and reply handoff, [S9 9.10.6](S9-containment.md#9106-failures-at-the-network-boundary) for marking and conditions, [S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge) for charging, and [S7 7.12.5](S7-persistence.md#7125-replay-lists) for replay. The wire records the task ids through `advanced.task_steps` and `captured.open_tasks` (5.7.2 and 5.7.4). For the Python API and task interface see the [SDK network reference](../reference/api/network.md).

## 5.8 Correlation, concurrency and flow control

1. **One call at a time.** Per instance, at most one of `initialize`, `restore`, `advance`, `capture` and `close` is in flight.
2. **Concurrent traffic.** `evidence`, receipts, object transfer, `heartbeat`, `deliver` and `emit` may interleave with a call in flight. While a call is in flight, a host MUST serve `want` and accept receipts concurrently with the component's code.
3. **Correlation.** Every answer carries `re`. An answer whose `re` names no outstanding request is a `protocol_violation`.
4. **Watchdog timing.** For the watchdog and for measured durations ([S4 4.8](S4-time-and-scheduling.md#48-measured-components), 4.15), the framework times a call:

    - from the moment the last byte of the request frame is written to its socket;
    - to the moment the last byte of the answer frame is read.

    The watchdog excludes only framework-internal latency between "evidence record validated and its objects complete" and "receipt written". Host-controlled transfer time counts.

    The framework also exposes the moment at which every object that the answer references is held ("objects complete"), which is not earlier than the moment the answer was read.

5. **Flow control.** Object chunks are sent in answer to `want` only, so neither side sends unrequested bulk data. There are no hard-coded short timeouts anywhere in the protocol; liveness is the watchdog's and the heartbeat's job ([S4 4.15](S4-time-and-scheduling.md#415-timeouts)).

## 5.9 Credentials

The manifest declares credential needs ([S2 2.3](S2-component-model.md#23-declarations)). The run spec and lock use the [identity definitions of S6A A.3](S6A-run-spec-format.md#credential-identity). [S9 9.8](S9-containment.md#98-credentials) governs matching, placeholders and redaction.

After `welcome` and before `initialize` or `restore`, the framework MUST send `credentials{needs: map<need, string>}`, even if empty. It contains only the instance's granted `insecure_plaintext` values. Sending one requires the locked `allow_insecure_credentials: true` for the instance or its group (`credential_plaintext_not_allowed`). A missing or empty invocation value is refused before launch (`credential_unavailable`). Values and their local bindings do not enter the lock or records. Invocation errors may name the local variable in the fix. See [S11 11.2](S11-command-line.md#112-conventions) for CLI value sources and the [Python run API](../reference/api/runs.md) for SDK callers.

The host holds the values for the instance's lifetime and exposes them to the component. It MUST redact them from diagnostics and logs. The framework also redacts them before recording its diagnostics and follows [S9 9.8](S9-containment.md#98-credentials) for mediated request records. Plaintext reaches component code, so literal-value checks guard only against accidental disclosure. Record plaintext recipients under [S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document).

For a package scenario, component conformance enables plaintext for its
subject and uses synthetic values unless the caller supplies one
([S2 2.13](S2-component-model.md#213-sdks-and-conformance)).

Component decisions MUST NOT depend on credential values. The component conformance check varies them and checks for identical outputs (5.16).

## 5.10 Objects

See [S7 7.12.3](S7-persistence.md#7123-matching-replies) for ordered route recordings.

### 5.10.1 References

An `ObjectReference` is `{digest, size, media_type}`. The wire schema checks
its shape. The transfer layer checks the integer size first. A negative size
gives `reference_invalid`. A size above the applicable receive limit, at most
512 GiB, gives `reference_oversized`. The media type must match the whole ASCII
string `[a-z0-9][a-z0-9!#$&^_.+-]*/[a-z0-9][a-z0-9!#$&^_.+-]*`. A malformed media
type or a wrong digest for a zero-byte object gives `reference_invalid`. An
accepted object's bytes MUST match its claimed digest and size (S1). See
5.7.2 for pointer placement.

### 5.10.2 Offer and want

1. **Offer.** A sender that references objects (in outputs, evidence or a snapshot's binary entries) may first send `offer{objects: list<ObjectReference>}`. The offer carries the references, not bare digests, because the receiver needs the sizes to refuse an oversize reference before it sends any `want`.
2. **Want.** The receiver answers `want{digests}`, listing the digests it lacks. It sends an empty `want` in answer to an `offer` when nothing is missing. Each side keeps a per-connection record of what the other side holds.
3. **Fetch.** A receiver may also send `want` on its own, for example a host fetching the objects of binary entries after restore.
4. **Scope**.

    - A receiver refuses a reference whose size exceeds the applicable limit before it sends any `want`. For size zero, the receiver verifies the digest of the empty bytes locally. A sender MUST refuse a `want` for an empty object.
    - A host serves every object it referenced until its next lifecycle call.
    - The framework serves `want` only for objects that it referenced to that host.

5. **`unavailable{digests}`** answers a `want` that cannot be served.

    - From a host, it makes the message that referenced those objects a `protocol_violation`.
    - From the framework, for example for an object of a restored snapshot, it is a framework-side refusal and the attempt holds. It is not a protocol violation of the host. The restore checks of [S7 7.11.5](S7-persistence.md#7115-restore-checks) normally exclude it.

6. **Progress.** The framework alone applies the lock’s `transfer_progress` limit in each direction and ends a stalled transfer by closing the host connection with `watchdog_timeout`. Receiving a chunk or draining a sent chunk refreshes the deadline for that direction. A null limit disables both deadlines. A host needs no transfer timer of its own.
7. **Completion.** A message that references objects is complete only when every object it references is held by the receiver. The framework does not commit an `advanced`, `captured` or `evidence` until its objects are complete and verified.

### 5.10.3 Chunks

- An object chunk is a frame of kind `0x01`. Its body after the kind byte is:

    - the 32-byte raw SHA-256 digest of the object;
    - an 8-byte unsigned big-endian offset;
    - the nonempty raw bytes of the chunk.

- Chunks of one object are sent in increasing offset order, contiguously, and cover the object exactly. Chunks of different objects are not interleaved.
- The chunk payload is at most the negotiated chunk limit, which leaves 41 bytes in the frame body for the kind, digest and offset (5.6).
- A receiver MUST refuse a chunk that answers no `want`, and any chunk before `welcome`.

### 5.10.4 Shared object store (feature `shared_object_store`)

The 0.9 local profile reserves `shared_object_store` and `welcome.staging`. Transfer objects using `offer`, `want` and chunks. See the [deferred handoff](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s5-host-protocol).

## 5.11 Real components (feature `real_component`)

The wire schema defines these messages for the [deferred real-time design](https://github.com/awere-ai/awere/blob/main/notes/DEFERRED.md#s4-time-and-scheduling) ([S4 4.10](S4-time-and-scheduling.md#410-real-time-runs)).

| Kind | Direction | Body |
|---|---|---|
| `deliver` | framework → host | `inputs` as in 5.7.2, delivered at arrival |
| `emit` | host → framework | `outputs` as in 5.7.2. The framework stamps each output with the arrival time of the `emit` frame |
| `heartbeat` | host → framework | `sequence` |

1. **No calls.** A real component receives no `advance`, and in protocol 1 it is not captured. A checkpoint of a real-time run records a real component's state as the journal of its deliveries and emissions only.
2. **Initialization and evidence.** `initialized` from a real component carries no timers. A real component sends no evidence.
3. **Liveness.** A heartbeat that is missing for more than the interval plus the tolerance given in `welcome` is `host_lost` (5.12).

## 5.12 Failures

**`failure`** answers a call, or is sent unsolicited for host-level problems:

| Field | Content |
|---|---|
| `class` | `component_error` \| `watchdog_timeout` \| `host_lost` \| `launch_failure` \| `protocol_violation` |
| `finder` | `framework` \| `host` \| `launcher` |
| `call` | the call kind and execution id, if any |
| `code` | optional: a stable code defined by the component author, or the SDK’s `network_condition`; with `finder: framework`, `directory_capture_refused`, `capture_torn`, `directory_restore_refused` (5.7.4 item 6), or `capture_failed` when a capture cannot be stored |
| `message` | text for a human reader |
| `component_diagnosis` | optional portable value: the component's own claim about the cause |
| `detail` | optional opaque text: a language-specific traceback or exception chain |

**Rules:**

1. **Who sends what.** A host sends `failure` with `finder: host` and class `component_error` (or `protocol_violation` when it detects one). The other classes are recorded by the framework or the launcher, and the framework writes the record when the host cannot.
2. **Classification.** Classes describe the boundary at which a failure was observed. A host may report a network condition as `component_error` with code `network_condition` and diagnosis `{"network": ID, "code": CODE}`. The diagnosis is the host's claim. Every failed call's operator report lists the AWERE conditions its execution met, from its network settlements ([S9 9.10.6](S9-containment.md#9106-failures-at-the-network-boundary)). See the [SDK network reference](../reference/api/network.md#conditions-reported-from-a-handler) for Python exception handling.
3. **Validity failures.** `protocol_violation`, and a `launch_failure` caused by a digest mismatch, are validity failures: the result is not committed, and it is never retried. The other classes are engineering failures, handled by the failure presets and retry declarations (S10). A declaration mismatch at the handshake is an engineering failure that is not retried (5.6).
4. **Privacy.** `detail` and logs are private data, protected by default in run exports. The host redacts credentials before sending, and the framework redacts them again before recording. A stored host log ([S7 7.13.2](S7-persistence.md#7132-failure-records)) requires export protection: a run export that holds one is encrypted, and an unencrypted export is refused unless the weaker, tagged export is accepted explicitly.
5. **Protocol errors.** `protocol_error{stopped, why, fix}` reports a connection-level refusal, such as a version, token or framing problem, and is followed by closing the connection. A component that refuses a snapshot answers `refused` (5.7.1); that is not a failure.
6. **Host reaction to a framework violation.** A host that receives a message that breaks 5.3 to 5.10 MUST NOT act on it. This includes a call that the lifecycle state of 5.7.1 does not allow, a repeated or non-increasing id, a receipt or `captured_ok` for nothing, an unsolicited chunk and a wrong digest. The host:

    - SHOULD send one `failure{class: protocol_violation, finder: host}`: as the answer when the offending message is a call, and unsolicited with instance `""` otherwise;
    - MUST then send nothing further, close the connection and exit with a nonzero status;
    - sends `protocol_error{stopped, why, fix}` instead of the `failure` before `welcome`: nothing is negotiated yet, so there is no instance to fail. The conformance suite requires it (5.16 item 5).

    The framework records the failure as a validity failure of that instance (rule 3): never retried, and a hold under `hold`, with the fix "report the defect of the framework". A host that closes without the `failure` is `host_lost`, found by the framework.

## 5.13 Shutdown

1. **Graceful close.** The framework sends `close{reason}` to each instance. The host answers with a correlated `closed` on success or a correlated `failure` on error, then exits. After `closed` it MAY send `bye` before exit.
2. **Spontaneous `bye`.** A `bye` that does not follow `closed` is `host_lost`.
3. **Forced termination.** If a host has not exited within the close limit of the lock, the framework asks the launcher to terminate it. A local host, including one at L2, receives `SIGTERM` and a grace period to flush state and exit before the launcher forcibly kills remaining processes.
4. **No reuse.** A closed or terminated host is never reused.
5. **Scratch.** The per-attempt scratch directory is wiped after the attempt (S9). Anything the component needs after a restore MUST be in its snapshot.

## 5.14 Validation duties of the framework

The framework MUST apply the receive rules of this chapter and the scheduling
checks of [S4 4.5.5](S4-time-and-scheduling.md#455-checks-at-return). It checks
outputs against the instance's locked port declarations. Each output names an
output port of that instance, conforms to the port schema and lists exactly
the object positions it declares (5.7.2). The framework checks `request_id`
and `reply_to` against their port roles ([S3 3.4](S3-ports-and-compatibility.md#34-requests-and-replies)).
Only plain ports allow `receiver` (`output_receiver_not_allowed`).

A violation is a `protocol_violation`. The framework commits a result only
after validation and verification of every referenced object.

## 5.15 Implementation versions

1. Record the package digest in the lock, the framework version and
   `framework_digest` in the run and attempt records, and the host's
   `hello.implementation` claim in `run.host_started` for each launch. A
   package digest identifies the host implementation when the package
   contains it. See [S7 7.3](S7-persistence.md#73-identities) and
   [S7 7.5.1](S7-persistence.md#751-journal).
2. The host's implementation claim is recorded for traceability. See
   [S10 10.11](S10-run-control.md#1011-known-bad-versions) for planning policy.
3. [S7 7.3.2](S7-persistence.md#732-run) defines how to compute `framework_digest`.

## 5.16 Conformance and vectors

1. **Protocol conformance** applies to every host implementation (SDK) and to every framework implementation. They MUST reproduce the vectors in `spec/vectors/host-protocol-1*.json`, which cover:

    - framing, including oversized and empty frames, unknown kind bytes and both frame kinds;
    - envelope and schema validation, including unknown fields, unknown snapshot entry kinds, object references supplied as pairs instead of pointers, and the `object_pointers` of values: pointers sorted by code point (`/v/10` before `/v/2`; U+FFFF before U+10000) that each name a well-formed reference, and exactly the positions that a port's schema declares (`-values.json`);
    - the handshake with version and feature negotiation;
    - one exchange for every message kind;
    - object offer, want, `unavailable` and chunks;
    - evidence windows;
    - snapshot entry ids, baselines and `unchanged` entries;
    - the failure records.

    Launcher and host implementation tests cover bootstrap parsing (5.2.2), including minor-version tolerance and refusal of a member for another connection kind, such as a token on an `fd` connection.

2. **Report.** The black-box suite emits the protocol conformance report carried by `awere protocol check`. The report fields are defined by `ProtocolReport` in the [CLI schema](schema/awere/schemas/cli-1.0.json) and [S11 11.4](S11-command-line.md#114-documents).
3. **Component conformance** checks the snapshot round trip for snapshot-capable subjects. Capture at a call boundary, restore in a fresh host and capture again. The captures must agree. For a deterministic continuation, compare results under the same inputs. See [S2 2.13](S2-component-model.md#213-sdks-and-conformance) for the other checks and grades.
4. **Reference implementations.** The reference implementations are the AWERE framework and the Python SDK and host.
5. **Black-box protocol suite.** The suite plays the framework against a host implementation, given the host's start command. It appends the bootstrap file path as the host's last argument (`-` with standard input). The host serves the **probe** component, defined in the [probe contract](conformance/probe.md) with its manifest, which every host implementation provides once, in a bundle of its own: `awere protocol check` takes both the host command (`--command`) and that bundle (`--bundle`), and has no default host. The suite's cases have stable ids `<group>/<name>` and a level: a failed `must` case fails the host, a failed `should` case is a warning. The cases that send a call the lifecycle forbids, a repeated id or an unsolicited message check the host's reaction of 5.12 rule 6 and are `must`. The suite checks at most one permitted response, EOF and nonzero process exit within the suite's grace period before cleanup. A failure for a validly addressed, decoded call must answer its id on its instance and identify the call. For a connection error (including an invalid envelope or repeated id), the failure is unsolicited. Before welcome exactly one `protocol_error` is required. Comparisons of portable values use S1 canonical bytes.

    Match `--case` by substring. An empty selection gives a usage error before hosts
    start and directs the caller to `awere protocol check --list`. An explicit vector
    directory supplies the message, frame and snapshot vector files. Default the probe
    entry to `awere_probe:Probe`. Use a case limit of 240 seconds and four jobs by
    default. Multiply receive, call and exit grace periods by `--patience` (default 1).
    Pass the caller's `PATH` (or `/usr/bin:/bin` if absent) and set `HOME`,
    `TMPDIR`, `LC_ALL` and `AWERE_PROBE_BUNDLE`. Add the
    platform variables `LD_LIBRARY_PATH` and `SYSTEMROOT` if present, then apply
    explicit environment bindings.
