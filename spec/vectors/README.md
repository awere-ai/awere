# Test vectors

Machine-readable vectors for the specification chapters. Each file states its own layout at
the top. A conforming implementation reproduces every vector of the chapters it claims.

- [Containment report](containment-report-1.json) gives two reachable mount lists and the sorted GPU additions in a report ([S9 §9.16.1](../S9-containment.md#9161-probes)).
- `experiment-1.json` covers the descriptor and nearest-marker discovery ([S7 7.4.1](../S7-persistence.md#741-working-store), [S11 11.2](../S11-command-line.md#112-conventions)).
- `time-1.json`: durations, timebase, tick conversion and positions ([S4 4.1](../S4-time-and-scheduling.md#41-terminology), 4.2, 4.4.1, 4.6.1).
- `schema-1.json`: schema documents of the language `awere.schema` (every type position an object with
  `type`, `by`, `of`, `media_types`, inline definitions), validation with defaults and the value
  constraints, the object references a type declares in a value (`object_pointers`), compatibility and digests, and
  the [I-Regexp (RFC 9485) syntax and matching](../schema/README.md#constraints) (`match`).
  See the [schema language](../schema/README.md#document) and its
  [evolution check](../schema/README.md#evolution-check).
- `canonical-awere-json-1.json`: the canonical encoding of [S1 1.4](../S1-data-model.md#14-canonical-encoding-awere-json-1) (`awere-json-1`), value by value.
- [Export fixtures](#export-fixtures): the four export containers of annex S7A as files (a run export, a checkpoint file, an experiment export and a sealed run export), the derived run exports and the run exports (below). The reference implementation's tests read them with the reference readers and recompute their digests.
- `sealed-export-1.json`: the byte layouts of the sealed export of [S7 7.4.4](../S7-persistence.md#744-run-export) (key derivation, chunk nonces, envelope). The cryptographic vectors apply to the version 1 envelope ([S7A 7A.5](../S7A-export-formats.md#7a5-sealed-export-aweresealed-export-1)).
- `lock-1-resolution.json`: planning of a run spec into a lock of framework contract 1.0, with the
  refusals and notices of [S6 6.6](../S6-declarations-and-locks.md#66-planning-checks) ([S4 4.2](../S4-time-and-scheduling.md#42-time-representation), 4.7.1; manifest, run spec and lock formats `awere.manifest`,
  `awere.run-spec` and `awere.lock`).
  The planner is given every [S5 5.6.1](../S5-host-protocol.md#561-versions-and-features) feature; the reference framework does not offer
  `real_component` and refuses components that require it. Every planned lock is version 1;
  a case that plans with a logical clock also gives `schedule_spec`, the scheduling spec that the
  lock alone determines ([S7B 7B.8.1](../S7B-record-formats.md#7b81-the-spec-as-a-function-of-the-lock)).

- `host-protocol-1-frames.json`, `-messages.json`, `-handshake.json`, `-objects.json`,
  `-evidence.json`, `-limits.json`, `-snapshots.json`, `-failures.json`, `-values.json`: host protocol 1 ([S5 5.3](../S5-host-protocol.md#53-transport-and-framing) to
  5.14). Framing with oversized, empty and unknown-kind frames and both frame kinds; envelope and
  schema validation with one exchange per message kind, unknown and late-minor fields, instance
  scope, `re` and features, invalid snapshot entry kinds, and the `object_pointers` of
  values (pointers sorted by code point, each naming a well-formed reference: `/v/10` before
  `/v/2`, and a key with U+FFFF before one with U+10000, where UTF-16 order differs);
  the framework's check that an output lists exactly the objects its port schema declares
  (`-values.json`);
  version, feature and limit negotiation; object offer, want, `unavailable` and chunks; the evidence
  window; snapshot entry ids and baselines; failure records. Each file's `layout` states the
  `input` and `expected` members. Bootstrap parsing is not in these files.
- `scheduling-1-order.json`: the same-instant permutation ([S4 4.7.2](../S4-time-and-scheduling.md#472-order-within-a-batch) item 3).
- `scheduling-1-v1.json` to `scheduling-1-v15.json`: S4-V1 to S4-V15 of [S4 4.18](../S4-time-and-scheduling.md#418-test-vectors): safe time
  for given states, run trajectories with scripted components (rule tables, raw results and
  recorded measured durations), protocol violations and the change check of 4.11.3. V13 to V15
  add network time (4.5.6): instances with routes, and the settled requests of each call, from
  which the call's charge follows. See [Rule-table vector inputs](#rule-table-vector-inputs).
- `network-1-time.json`: S4-V16, the charge of one call from its settled requests ([S4 4.5.6](../S4-time-and-scheduling.md#456-network-requests-and-the-charge), 4.8
  item 3). `network-1-records.json`: the tags and instance-controlled bits that `run.network`
  records give ([S9 9.16.3](../S9-containment.md#9163-run-tags), 9.11; [S9 9.20](../S9-containment.md#920-test-vectors)). `network-1-clock.json`: S4-V17, the in-call clock of
  SDK components, the critical path of a call's tagged requests with sequential and parallel
  requests, per-task clocks and untagged requests added ([S4 4.5.7](../S4-time-and-scheduling.md#457-network-time-the-upstream-interval-and-the-critical-path)).

- `network-1-match.json` covers simultaneous JSON pointer omissions for replay (S9 9.6.2).
- `network-1-query.json`: query admission, position exceptions and denial detail ([S9 9.6.8](../S9-containment.md#968-what-the-mediator-does-with-a-request) step 5).
  `network-query-lock-1.json` is a current lock with an empty query list on a credentialed route. The current planner reproduces the lock digest and the mediator denies unlisted query names.
- `sdk-state-1-positions.json` pins the framed position bytes and payload names of standalone and grouped SDK state ([SDK state records](../../reference/sdk-state.md#records)).
- `sdk-state-1-fields.json`: additive dataclass restore from an earlier version 1 snapshot ([SDK state document](../../reference/sdk-state.md#the-sdk-document)).

- `trajectory-1.json`: S4-V18, the canonical `awere.trajectory` 1 document and its S1 digest ([S4 4.19](../S4-time-and-scheduling.md#419-the-trajectory)), computed from journal records alone. Cases cover bound partitions, commit order, timer-split steps, full and digest recording, restored attempts, draining ends and failure-boundary exclusions.

- `fold-1-1.json` to `fold-1-6.json`: `apply` over journal records ([S7 7.8.5](../S7-persistence.md#785-test-vectors), [S7B 7B.6](../S7B-record-formats.md#7b6-vectors); normative). Each case gives a
  compact scheduling lock, journal records as `{record_type, record_version, payload}` (a fresh attempt starts with `run.initialized`, otherwise `start_state`
  holds an `awere.framework-state` document) and the framework state after the last record with its
  digest, or the refusal of a record that does not match. The cases are scheduling scenarios folded
  through the live operations, dynamic instances, injections, checkpoint verification, continuation from a
  checkpoint state, digest recording, values with objects inside them (their `object_pointers` pointer
  lists kept, also under digest recording), derive changes, stops (also a stop that ends the run
  with open calls), refused results and the records that
  change nothing; the third file holds the refused sequences. The files are generated from
  the reference fold.
  Busy placement ([S7 7.8.4](../S7-persistence.md#784-replay) item 6): `busy-call-moves-a-late-input` (file 1) and
  `busy-call-with-an-input-at-its-batch` (file 3).
  File 5 runs replay verification alongside the fold: charges from settlements,
  the settlement fence, published measured bounds and failure before retry ([S7 7.8.4](../S7-persistence.md#784-replay)).
  File 6 folds ordered reply positions and cache occurrences ([S7B 7B.5](../S7B-record-formats.md#7b5-the-framework-state-awereframework-state-1)).

- `package-1.json`: component packages ([S2 2.3](../S2-component-model.md#23-declarations)): the package digest over a component's content
  (manifest, bundle files, data parts, scenario and objects; the same in both forms and for any
  writer of the tars), and the strict tar reader: tars it accepts (pax, ustar, GNU, gzip, any
  order, times and owners) with their files, and tars it refuses (`bundle_entry_invalid`:
  a 0644 directory, another file mode, a link, a duplicate or unsafe path, an empty directory,
  a file below a file; `bundle_unreadable`); and the scenario that pack writes from a
  development-form scenario ([S2 2.13](../S2-component-model.md#213-sdks-and-conformance) item 4: canonical JSON), with the digest that both forms
  then have. The digests are computed from the framing,
  independently of the implementation.

- `records-1.json`: accepted and refused payloads and empty and three-record chain
  heads ([S7B 7B.6](../S7B-record-formats.md#7b6-vectors)). See the
  [journal payload registry](../formats.md#journal-payloads) for the types.

The export files also exercise the journal chain of [S7B 7B.2](../S7B-record-formats.md#7b2-the-chain-awerejournal-chain-1).
The fold files use version 1 for the journal records and framework state.

JSON case files use the layout `{description, layout, cases: [{name, input, expected}]}`.
Standalone fixtures such as `network-query-lock-1.json` use the format they exercise.

- `derive-1.json`: the pure state change of [S7 7.11.6](../S7-persistence.md#7116-derivation) and [S7B 7B.7](../S7B-record-formats.md#7b7-origin-awereorigin-1), with its
  state digest and refused changes.
[release-1.json](release-1.json) gives the inputs and expected identities or refusals
for the release directory reader (S2 2.3.1).


## Rule-table vector inputs

Process the due timers in timer-ID order, then the delivered inputs in batch order.
For each item select the first matching rule with firings remaining. A rule is
`{on, do?, times?}`. Absent `times` allows unlimited firings. Increment the selected
rule's count once per matched item. `before` is an exclusive upper time bound and
`from_time` is an inclusive lower bound. After those constraints, `any: true`
matches any item. A timer matches its `timer` ID. For an input, all supplied
`input`, `port`, `from` and `reply: true` predicates must match, and a rule with
`timer` cannot match it.

Actions declare `emit`, `set`, `cancel`, `step`, `end`, `wake_on`, `wake_on_any`
and `network`. Append emissions, timer operations and network exchanges in
matched-item order within each action list. A timer `at: "+d"` is d ticks after the
action time. An output's `reply_to: "$input"` uses the matched input. A step runs
at the action time plus `after` ticks (default zero) and its `then` follows
relative to that time. A batch has at most one step. The first end and last
supplied wake condition win, and any `wake_on_any` enables that flag. A declared
exchange `{declared: D}` gives its duration in ticks. A measured exchange
`{measured: [start, end], source?}` gives its wall interval in ticks, with `source`
naming a recorded execution when the reply is served again. Apply
[S4 4.5.6](../S4-time-and-scheduling.md#456-network-requests-and-the-charge) to
calculate the union and charged duration.

## Export fixtures

- [Dynamic instances with digest recording](exports/run-export-dynamic-digest.awere-run),
  [finalized retry](exports/run-export-finalized-retry.awere-run)
  and [interrupted retry followed by restore](exports/run-export-interrupted-retry.awere-run)
  exercise the exceptions in [S7B 7B.9.1](../S7B-record-formats.md#7b91-cross-record-checks-on-a-run-export).
- [Fresh run with capture `none`](exports/run-export-snapshotless.awere-run): a
  deterministic instance with snapshots disabled publishes a checkpoint in a fresh
  attempt. `complete_snapshots` fails for that checkpoint (S7 7.9) and layer ③ is
  unavailable.

- [End-only commit with `t_end != t_b`](exports/run-export-end-only.awere-run): a
  planned run whose last call ends with no outputs at `t_end` later than its batch
  time (`tau = [t_end, 0]`, [S4 4.5.4](../S4-time-and-scheduling.md)).

- [Derived run export](exports/derived-run-export-1.awere-run) and

- [Fresh](exports/run-export-turn-based-fresh.awere-run), [restored](exports/run-export-turn-based-restored.awere-run)
  and [derived](exports/run-export-turn-based-derived.awere-run): run exports, plaintext, from planned runs
  of the turn-based SDK example (two instances, real hosts in debug mode, a scheduled checkpoint
  `cp-1-1`): a fresh run; the same run restored from `cp-1-1` (two attempts); and a run derived
  from `cp-1-1` with a `set_config` change (origin version 1). Their locks are version 1, their states
  version 1, their run records hold no `run_id`, and each attempt's `spec` is the function of
  its lock ([S7B 7B.8.1](../S7B-record-formats.md#7b81-the-spec-as-a-function-of-the-lock)).
  Their hosts are real processes, and the order of the host start records can differ between two
  writings, so the committed files are the examples. No fixture has a recording target: serving a
  recording needs the network mediator and an image, which a small committed fixture does not carry.
- The annex examples are the [run export](exports/run-export-1.awere-run),
  [checkpoint file](exports/checkpoint-file-1.awere-ckpt),
  [experiment export](exports/experiment-export-annex-1.awere-exp) and
  [sealed run export](exports/sealed-run-export-1.awere-run). They show version 1
  portable run, checkpoint and experiment containers.
- [Experiment export](exports/experiment-export-1.awere-exp) carries a
  gzip bundle, an image reference, a component name row, a schema, a checkpoint source,
  a tree and its blob, named documents and an attachment. Its checkpoint names
  packages that the container lists as missing. The availability report still
  permits an integrity verdict.
- [The exporter-unread source](exports/experiment-export-1-unread-source.awere-exp)
  is a sealed checkpoint with an unlisted tree dependency. The vector key opens
  the source and its dependency inclusion remains unchecked.
- [Experiment export expectations](experiment-export-1.json) gives the expected
  reports and names the failing check for each container in
  the negative fixtures in `exports/experiment-export-1-invalid/`. The cases
  cover version 1 exports and refusals for invalid headers.

## Audit A3 vectors

- [Run export audit vectors](run-export-a3.json) give expected check statuses
  and header refusals for the exports in `exports/run-export-a3/`. These include
  lost streams, live destinations, retry orders, catch-up ordering and unused graphs.
  `recording-overlap` and `recording-predecessor-skipped` differ in the earlier exchange's
  release time. The later entry is selected first in both exports. The overlap permits
  that selection and the strict predecessor rules it out. The verifier test's
  `recorded_stream` fixture builder generates both exports.
- [Destination checks](live-destination-1.json) pair live request authorities and
  credentials with route declarations and source grants.
- [Invalid scheduling specs](schedule-spec-invalid-1.json) exercise admission before
  replay, including group capacity and request and reply connections.
- [Derive and replay](derive-replay-1.json) orders a derive injection and a dynamic
  reply at the same position.
- [Experiment export vectors](experiment-export-1.json) include ZIP and header
  refusals, a checkpoint protection failure, a POSIX bundle path with a literal
  backslash, and export writer preflight refusals.
- [Reader refusals](a3-reader-refusals.json) include unsupported versions of authored and stored documents and describe inputs for the release and
  experiment entry points, authored and stored input readers, and bootstrap and
  verification report consumers.
