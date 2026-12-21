# Deferred designs

This memo records designs AWERE considered and deferred. It is outside the specification and makes no promise of delivery.

## S0. Versioning and conformance

- The 1.0 release policy considered reading evidence from release majors N
  and N−1, and operational data from the current and previous releases. When
  dropping readers, the last release of the previous line would provide a
  one-way converter. A frozen reader would stay installable and the retired
  formats would retain their specifications.

## S1. Data model

- A future format version could register another canonical encoding of the
  same portable values, such as deterministic CBOR, under a new encoding id.

## S2. Component model

- The proposed SDK interface `ctx.random` would derive decision randomness
  from the lock seed and instance name. A separate `ctx.secure_random` would
  serve identity and security. A run declaration would choose `seeded` or
  `entropy` for that source. Planning would refuse `seeded` for an instance
  granted egress or shared resources, where repeatable security and identity
  values could cross run boundaries. The seed and source mode would need
  rules for derive and restore before adoption. See S7 below.
- Capturing a real component with its own clock was left undefined. See the
  separate system capture design under S7.

## S3. Ports and compatibility

- A reply in several parts to one request was left undefined. The design
  discussion suggested one request and id for each part of a stream.

## S4. Time and scheduling

- A negotiated `multi_batch` feature would pass several position batches in
  one call and let the component consume a prefix. The default SDK interface
  would continue to present one batch at a time.
- Outputs within one call could carry individual stamps. The shipped call
  gives every output the charged-end stamp. Individual stamps would change
  the call result, its commit and their scheduling rules. The representation
  and placement rules were left for a later version.
- Real-time execution would use elapsed wall time minus journaled pauses,
  rounded up to ticks. Outputs would take their receipt stamps and τ would
  be the last result's receipt stamp. Inputs would take effect at receipt,
  ordered by arrival within a tick. An input received during a busy call
  would keep that position and reach the component on its next call. With
  no safe-time computation, pending inputs and due timers would prompt
  `advance` with a bound of current wall time plus the pacing interval.
  The framework would record the reported `t_end` as metadata.
- A real component would receive `deliver` and send `emit` without
  `advance`. Connection state and negotiated heartbeats would provide
  liveness checks. Real-time snapshots would be mixed-time cuts between
  calls for pausable components. Replay would reuse journaled receipt stamps
  and order. Live re-execution could vary.
- Routed calls would keep their receipt stamps in place of the tightest
  bound and busy-placement rules. Declared route durations would be recorded
  without affecting stamps, commits would carry no charge, and recorded
  replies would be served immediately. Routes could use either duration
  source for an advance-driven participant. The lock can represent real-time
  declarations and the protocol defines the messages. Execution and its
  receipt-time replay are unbuilt.
- The proposed `adaptive` eager policy would fit wall cost for each component
  from past calls as `wall ≈ (o + σ_j) + ρ_j·Δ`, and dispatch if the available
  interval satisfies `Δ > (o + σ_j)/ρ_j`. A wall-time quantum would cap calls
  through a smaller bound to free a worker when ordinary work becomes
  callable. The setting is recognized and the fit and quantum are unbuilt.

## S5. Host protocol

- Attaching to an already running host would add a launch path while keeping
  its instance and attempt identity. Multi-node components would use a leader
  host and a private interconnect. The per-message instance field could be
  retained for those designs.
- Remote launch proposed one TCP endpoint per run or a shared endpoint. Its
  bootstrap connection would carry `address`, `token`, `server_fingerprint`,
  `client_certificate` and `client_key`. The job's UID alone could read the
  bootstrap file. The client certificate, key and token would be exceptions
  to the bootstrap credential rule. The host would dial over TLS 1.3, check
  the DER server certificate against the `sha256:<hex>` fingerprint, and
  authenticate with the client certificate issued by the run's CA. The
  one-time token in `hello` would identify the launched process only. Bundle
  verification covers the code. TCP keepalive could supplement the protocol
  heartbeat. This waits for a remote launcher and transport extension.
- A shared object store would let the host write to the directory named by
  `welcome.staging` and send a reference without transferring chunks. The
  framework would open only regular, single-link files without following
  symlinks, then copy and verify their size and digest. Filename, publication,
  acknowledgement and cleanup rules were left open.
- See [S4](#s4-time-and-scheduling) for `multi_batch` and S2 and S7 for
  capturing real components. A second-language SDK was deferred pending demand.

## S6. Declarations and locks

- Component repositories and caches would let a package digest resolve
  outside the experiment's component pool.
- The formats admit the deferred `adaptive` eager policy and isolation
  levels `L1`, `L3` and `L4`. See S4 for the policy and S9 for isolation.

## S7. State and persistence

- A backend-produced system image would capture sandbox state and freeze
  the code version. Edits would use commands after restore. A checkpoint
  could mix system captures and author snapshots. The design offered
  filesystem capture from the baseline and reliable memory capture at L3
  or L4. The experiment would opt in or require a backend with the
  configured capture capabilities. GPU components would require an author
  snapshot until GPU system capture has backend support.
- A system image in an export or checkpoint file would carry a machine-bound
  tag and its requirements, including backend and format versions, kernel,
  CPU features, machine shape and applicable devices. Restore would check
  those requirements and restore foreign images only at L3 or L4. Memory
  capture would also have to save mediator sessions, open connections and
  cached replies. The metadata set and definition of foreign remain open.
- Recorded sources would supply journaled outputs to `apply`, and simulated
  sources would use a stub. Recorded components would require full payloads.
  An approximate stream would make the result inexact. Reconstruction could
  run a deterministic World with recorded Agents. Open-loop testing could
  run a new World with recorded Agents or a live Agent with a recorded
  World. Compare each live output with its recorded counterpart and report
  the first divergent position per participant. Component source selection
  and that report are unbuilt.
- Authors would declare a fidelity for every output port, recorded with the
  run and defaulting to lossless `exact`. One design would deliver the
  encoded value as recorded. Another would store an approximation and the
  original digest and mark the stream as unsuitable for exact replay. The
  declaration site and encoding identifier remain open. Other proposals
  included per-instance or per-port recording levels and field-level export
  redaction.
- A future envelope suite identifier could add public-key or hybrid key
  wrapping while retaining the encryption option's shape. The shipped
  suites use a shared master key.
- The store design considered a portable descriptor and logical store
  interface, page-level transfer and a configurable consistent-prefix
  window above the default, with the larger window recorded in a tag.
- Provenance proposals included derivation and canonical change-set
  identities and an external append-only log of plan and journal digests
  to make selective publication detectable. A new Evaluator could work
  against an archived run and produce a separate evaluation set whose
  results reference run positions. The journal and export would stay
  intact. Packaging for the evaluation set is open.
- Restore would keep both random sources unchanged. Derive would inherit
  repeatable experimental draws by default or reseed them, and record
  that choice in its change set. Identity and security randomness would
  use fresh entropy by default. A closed derive could keep the seeded
  values. Live egress or shared resources would require fresh entropy and
  refuse seeded security randomness. System captures would need backend
  reseeding. A conformance check would vary only identity randomness and
  tag a component if its outputs changed. These random sources and
  reseeding interfaces are unbuilt.
- Checkpoint retirement would preview how many objects and bytes would
  become unreachable. Physical deletion would use separate, confirmed
  collection. A declared automatic policy could cover regenerable or
  selectable data such as intermediate checkpoints and views. Journals,
  starting checkpoints, failure-boundary checkpoints and evaluation results
  would be protected. Retirement and automatic retention are deferred.
- Failure-policy overrides would choose behavior by dependency or failure
  class. The proposed catalogue enumerated host process, IPC, storage,
  external services, resources and clocks, with a closed set of classes
  per boundary and `unclassified` carrying raw diagnostics. The complete
  catalogue and overrides are unbuilt.
- Capacity reporting would record the fixed unit, configured limit and
  observed peak of each bound in the attempt's `capacity` and the run
  report. The checkpoint-state partition would count only live or open
  state at the cut. Version 1 has no peak measurements.
- Other proposals included a published snapshot-conformance badge, a
  uniform machine-readable form for run tags. See S9 for restore and environment
  detectability.

## S8. Observation

- Compress view files along with stores and exports.
- Run downloaded viewers and Evaluators in a sandbox, with a read-only
  proxy, a content policy and permissions for private data. A sandboxed
  viewer would use the same `awere.cli.views` feed and manifest-declared
  format names and versions. The sandbox and its permission interface are
  unbuilt.
- Carry view inventories in experiment exports.
- The separate [S11 control interface](#s11-command-line) would operate
  independently of the read-only observation interface.

## S9. Containment

- L1 would serve machines without unprivileged user namespaces. A confined
  host process could access only declared paths and connect by TCP only to the
  mediator. It would have no UDP, no new session or process group, no tracing
  or signalling of other processes, and recorded resource limits. The candidate
  enforcement used Landlock, seccomp and cgroups. It would
  support author snapshots and filesystem capture of declared writable paths,
  without memory capture. An attempt would record the level and the run would
  carry `L1: host filesystem view`. The backend and capture kinds are unbuilt.
- At L2, proposed system captures included a root-filesystem diff and separate
  experimental same-machine memory capture using CRIU. Directory capture is
  shipped. L3 would put a user-space kernel such as gVisor's Sentry in the
  trusted boundary. L4 would put the VMM, hardware virtualization layer and
  guest kernel there. Pin and record the boundary's versions along with
  backend identity. Foreign system images would restore only at L3 or L4.
  Those backends, remote Linux, GPU system capture and machine compatibility
  for system captures remain open. See the [S7 capture memo](#s7-state-and-persistence).
- Exploration mode was proposed as a separately requested, recorded and tagged
  downgrade. The invocation format and evidentiary status were left open.
- A contained-execution service would let a World start a separate workload
  for an Agent. Its own sandbox and grants let the mediator attribute requests
  to the workload. The service would set limits, supply a workspace, execute
  and stream output, capture, restore and diff the workspace, and terminate it.
  Agent-controlled state could use system capture. The service interface is
  undefined.
- Capability grants would be unforgeable handles bound at plan time. A holder
  could attenuate a grant before passing it to a workload or sub-agent. The
  formats for typed effect requirements and grants and the record of
  attenuation are open.
- Wider mediation would bring DNS and all TCP into the same pipeline through
  a privileged L2 entry point or an L3/L4 virtual network. Mediator DNS, SNI
  and Host would supply names. Route, record and timing semantics would stay
  the same and effective containment would record `takeover`. This needs new
  backend entry points.
- Lenses would interpret generic records and optionally enforce field policy.
  A policy lens would be part of the trusted base. A candidate OpenAI-compatible
  chat lens could support `model-only` by checking request fields. A provider's
  behavior would remain outside that guarantee. The lens registry, definitions
  and record identifiers are open.
- The proposed `open` preset could carry opaque flows such as TLS passthrough.
  A `metadata` record would give endpoints, visible SNI, sizes, timing and
  byte counts by direction. Other protocols could add their own parser and
  record form. These interfaces and recording forms are unbuilt.
- A route could declare a leakage cap in the lock and require destination
  approval. The shipped `controlled_bits` estimates recorded request bytes
  from live intents before transmission. A cap would need to account
  explicitly for timing and unmediated routes, with an unbounded result when
  a channel escapes measurement. Destination-approval accounting is open.
- An inline human approval gate would have its authority declared in the lock.
  If approval is pending it would hold the action. On timeout it would deny
  the action, journal the denial and continue the run. The authority interface
  and relationship to ordinary run-control holds and their timeouts are open.
- Detectability work would hide restores and forks from the Agent and hide
  differences between simulated and real environments. Open signals
  include changed trust roots and connections, missing or synthetic DNS and
  uniform DNS latency, loopback base URLs, wall-clock jumps, copied random
  state and identifiers, kernel and VM fingerprints, sandbox denials and
  narrowed tool interfaces.
- Package time synchronization could expose logical time through a declared
  header or a time namespace. Further vectors were proposed for request-level
  probe cases, containment-tag computation, per-instance traffic and data
  protection outcomes.

## S10. Run control

- A single operator action would take a checkpoint and derive with an
  injection at the earliest acceptable time.
- A derive change could replace a data binding with `set_data_binding`.
- In a real-time attempt, the controller would refuse pause for the whole
  attempt if any real component is present and tell the operator to stop and
  derive. It would use the unattended preset without the hold. When retry is
  ineligible or exhausted it would record the failure, end at the last
  consistent cut and journal real inputs already received. Continuation
  would start a new attempt or a derived run. This depends on the unbuilt
  real-time executor in S4.
- Known-bad version handling could flag affected existing runs in status and
  exports and tag restore and replay using a listed version. Matching could
  include `framework_digest`. The current planner lookup accepts a package
  digest and framework version. Status, export and continuation support are
  unbuilt.

## S11. Command line

- Out-of-process control would let another process control a live attempt through
  an interface separate from its foreground console.
- `install` would expose [package fetching](#s6-declarations-and-locks) by digest.
