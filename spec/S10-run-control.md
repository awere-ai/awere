# S10. Run control

This chapter specifies run control, recovery and change sets for framework
contract 1.0.

## 10.1 Principles

An operator starts, pauses, checkpoints, stops, inspects, exports, restores or
derives a run. Changes to the experiment itself, including configuration and
ad hoc injections, go through derive and create a new run (10.8).
[S5 5.12](S5-host-protocol.md#512-failures) classifies failures by the
boundary at which they were observed. The validity and engineering
classes drive the recovery policy (10.4).

## 10.2 Commands

- **Start** begins an attempt at its starting checkpoint.
- **Pause** stops scheduler dispatch, including eager advances. It suspends
  delivery to components and logical progress through new batches. Calls in
  flight may finish and commit. Due framework events and pending
  initializations may run, and retries may start or continue after backoff.
  A scheduled capture that already failed stays pending until resume.
  Pausing a paused attempt changes nothing. Pausing a held or ended attempt
  is refused.
- **Resume** continues a paused attempt or a resumable hold (10.3).
- **Checkpoint** takes an on-demand mixed-time cut
  ([S4 4.11.2](S4-time-and-scheduling.md#4112-on-demand-checkpoints)).
- **Stop** drains the calls in flight and ends the attempt with the user-stop
  condition ([S4 4.12](S4-time-and-scheduling.md#412-end-of-a-run)).
  An immediate stop terminates the hosts through their launchers and records
  a failure-boundary cut. Neither form takes a checkpoint.
- **Restore** starts another attempt of the same run. **Derive** starts a
  new run. Both apply a change set as specified in 10.8.
- **Export and inspection.** Live status is read-only and gives the frontier,
  holds, pending ends and violations. The checkpoint reader exposes the
  [checkpoint's framework state](S7-persistence.md#7111-composition).
  See [S7](S7-persistence.md) for export and [S8](S8-observation.md) for
  live observation.

Runnable plans and execution require a logical clock in 0.9
([S4 4.3](S4-time-and-scheduling.md#43-clock-modes)).

[S11](S11-command-line.md) defines the console and planning behavior. Restore,
derive and rerun preserve every instance's and dynamic group's isolation
level and data bindings from the source lock. Replanning checks the bindings
again ([S6 6.2 item 6](S6-declarations-and-locks.md#62-resolution), [S6 6.6](S6-declarations-and-locks.md#66-planning-checks), [S9 9.4.9](S9-containment.md#949-component-environments-at-l2)).

## 10.3 Holds

1. **State.** A hold is a pause entered by the framework with a reason and a
   named fix. The operator can resume a resumable hold, stop the attempt, or
   restore or derive from a checkpoint.
2. **Policy.** Apply 10.4 to decide whether to hold and how a hold ends.
3. **Resumability.** Validity failures, failed or divergent catch-up (10.6)
   and loss of the mediator require a restore or derive
   (`hold_not_resumable`). On a mediator loss, its handed-off sockets are
   gone ([S9 9.6.3](S9-containment.md#963-the-mediator)). For a refused
   snapshot, close the host and require a compatible rebind or derive with
   a `set_config` handled by the component's `restore()` (10.8).
4. **Checkpoint in a hold.** A failure-boundary checkpoint may be taken while
   held. Capture healthy components at the failure point (10.6).
   Before a consistent starting state exists, including during startup
   recovery, refuse `checkpoint` with `checkpoint_unavailable` (engineering).
   The fix is to resume or complete startup and request the checkpoint again.
5. **Failure during capture.** Close the failed host and apply the preset
   in 10.4. A scheduled checkpoint whose capture fails stays pending while
   the attempt can continue. On resume, relaunch the failed component and
   catch it up to its last commit under 10.6 before trying again.
6. **Fence.** Follow [S7 7.7.1](S7-persistence.md#771-network-records-and-the-fence)
   before handling any execution outcome, including failure.

## 10.4 Failure presets

The lock's `failure_preset` decides the response. Apply the per-component
retry and catch-up rules of 10.5 and 10.6.

| Preset | Engineering failure | Validity failure |
|---|---|---|
| `hold` (default) | Retry when eligible, otherwise hold | Hold without committing the result. Resume and retry are forbidden |
| `unattended` | Retry when eligible, otherwise hold until the configured timeout (15 minutes by default), then fail | Fail the attempt |
| `strict` | Fail the attempt | Fail the attempt |

A `recording_miss` ends the attempt as failed under every preset, with no retry,
hold or failure-boundary checkpoint ([S7 7.12.3](S7-persistence.md#7123-matching-replies)).

With `hold` and `unattended`, hold on an engineering refusal during a run,
including a capacity or resource refusal or an object the framework cannot
serve ([S5 5.10.2](S5-host-protocol.md#5102-offer-and-want)). Apply the
same hold policy to a handshake declaration mismatch
([S5 5.6](S5-host-protocol.md#56-handshake)), snapshot refusal, mediator loss,
and unmet catch-up preconditions or failed catch-up (10.3, 10.6).

1. **Clock mode.** These runtime presets apply to logical runs
   ([S4 4.3](S4-time-and-scheduling.md#43-clock-modes)). See S10 in
   `notes/DEFERRED.md` for the real-time proposal.
2. **Evaluators.** Record an Evaluator failure separately from the outcome of
   the run. The Evaluator can be rerun on the run export.
3. **Failure records.** Follow [S7 7.13.2](S7-persistence.md#7132-failure-records)
   before recovery.
4. **Expiry and abandonment.**

    - The `unattended` deadline applies with or without a console. An operator
      can resume before the deadline if the hold is resumable. At the deadline
      latch expiry even while other calls drain and refuse new resumes. Finish
      a resume already in progress before expiry can take effect. On expiry
      fail the attempt with outcome `hold_expired`.
    - If an attempt under `hold` has no foreground console when held or loses
      it during the hold, fail the attempt with outcome `hold_abandoned`.
    - For either outcome, attempt a failure-boundary checkpoint when a
      consistent cut is available. If capture is refused, record
      `boundary_refused` and end the attempt as failed with `checkpoint: null`
      ([S7 7.13.3](S7-persistence.md#7133-presets)). The failure that caused
      the hold keeps its own class.

## 10.5 Retries

1. **Declaration.** Each instance declares `retry: none | single_step` ([S2 2.3](S2-component-model.md#23-declarations)).

    - The default is `single_step` for a `deterministic` component and `none` otherwise (`deterministic` false or absent, [S2 2.3](S2-component-model.md#23-declarations)); planning resolves it (S6).

2. **What a retry is.** A retry is single-step in scope. The framework restarts the failed component's host, catches it up to the failure point (10.6), and re-issues the failed call.

    - A call gets up to 3 automatic retries, with doubling backoff.
    - The k-th retry's execution id is the original execution id followed
      by `/retry-k`. The retry record's `failed` names the immediate predecessor.

3. **No automatic retry in these cases.** A call MUST NOT be retried automatically for or after:

    - a component that is not `deterministic`, as the lock records it ([S6B B.2](S6B-lock-format.md#b2-members): `deterministic` of the instance or group);
    - a component whose lock grants unmediated external access (S9). Debug mode alone does not prevent retry: its risk of repeating an unconfirmed external effect is accepted, and an author avoids it with `retry: none`;
    - a call whose repeat would send again a request that the failed execution had sent, on any live route and whatever its `side_effects` ([S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain)). That is the case for a request that is unresolved: it was sent and no complete answer arrived. It is also the case for a resolved request whose answer the retry's list does not hold (item 4): one whose answer arrived only after the call had failed (`not_delivered`), or one whose bodies the record keeps as digests only ([S7 7.6.1](S7-persistence.md#761-recording-levels) item 7). A retry would ask again. A request that the failed execution had not sent yet is no repeat, and neither is one whose answer the retry's list holds. The failure record states the fact in `repeats` ([S7B 7B.4](S7B-record-formats.md#7b4-consequences-control-records-read-by-verification-and-network-settlements)). Any other operation of uncertain outcome, for example an external effect that was dispatched but not confirmed, blocks a retry the same way;
    - a validity failure;
    - a failure or divergence during catch-up (10.6).

    For a sent request of uncertain outcome, the recovery reason says the
    request was sent and its outcome is unresolved.

    An explicit operator `resume` may reissue a held call once, including
    with `retry: none`, a live repeat barred from automatic retry, or an
    exhausted automatic budget. The automatic budget still applies to
    later automatic retries. Validity failures, unmediated external access,
    uncertain external effects and the catch-up exclusions of 10.6 still
    prevent reissue. An unresolved request on a `side_effects: false`
    route is repeated live if absent from the replay list, counted and
    tagged `uncertain_calls_unacknowledged: N`. Journal each order on
    resume and each reissue with zero backoff. Execution numbering is the
    same as for an automatic retry. See
    [S7B 7B.9.1](S7B-record-formats.md#7b91-cross-record-checks-on-a-run-export)
    for ordering and accounting of reissue records.

4. **Network exchanges of a retried call.** Before a retry the framework gives the mediator the resolved exchanges of the failed execution, except those whose answer arrived after the failure (`not_delivered`) and those whose bodies are kept as digests only, and the mediator serves the retried call from them by the matching rule of [S7 7.12.5](S7-persistence.md#7125-replay-lists), so a resolved request is not made again. A request that the list does not hold is processed as a new one and charged as new ([S4 4.5.6](S4-time-and-scheduling.md#456-network-requests-and-the-charge)); the list needs full recording ([S7 7.12.5](S7-persistence.md#7125-replay-lists)).

## 10.6 Catch-up after a failure

1. **Only the failed component is caught up.** The framework:

    1. starts a new host for it;
    2. restores it from its last snapshot, or initializes it when it has no `snapshot`;
    3. replays its journaled calls up to the failure point: inputs, timers and network exchanges, with the journaled bounds, charges and execution ids. The mediator serves each replayed execution from its journaled exchanges by the matching rule of [S7 7.12.5](S7-persistence.md#7125-replay-lists). A request the list does not hold is denied and is "replay diverged";
    4. checks that the replayed results equal the journaled ones: outputs, timers, `wake_on` and `end`.

2. **Shadow state.** Catch-up runs against a shadow state. It MUST NOT touch the live timer table or `wake_on`. Catch-up calls and the evidence they produce are tagged. Their outputs MUST NOT be delivered again and MUST NOT count towards `max_messages` ([S4 4.12.4](S4-time-and-scheduling.md#4124-message-limits)).
3. **Divergence and failure.** A difference is "replay diverged". It is an engineering hold, and the component is flagged as not deterministic. A failure during catch-up is a hold as well, and MUST NOT be retried. Neither hold can be resumed (`hold_not_resumable`): recovery is a restore or a derive.
4. **Preconditions.** Catch-up requires full message recording and `exact` or `delivered_as_recorded` fidelity over the whole replay range ([S7B 7B.9](S7B-record-formats.md#7b9-run-record-attempt-record-and-checkpoint-document)). The range may span attempts and a `recording` change at restore; for a component without `snapshot` it is the whole run. Refuse catch-up with `catch_up_path_unavailable` (engineering) if the earlier calls needed by a component without `snapshot` belong to the source run. For insufficient recording, hold with the fix "enable full recording".
5. **Healthy components** are not touched. They are captured at the failure point if a checkpoint is taken.
6. **No automatic catch-up.** The framework MUST NOT catch a failed component up automatically when it:

    - is not `deterministic`, as the lock records it (10.5 item 3);
    - has unmediated external access (10.5);
    - made an operation of uncertain outcome: for the network, an unresolved request on a `side_effects: true` route ([S9 9.10.7](S9-containment.md#9107-settled-resolved-and-uncertain) item 2). A request that only keeps the call from an automatic retry (10.5 item 3), on a `side_effects: false` route or answered after the failure, leaves catch-up to an operator `resume`.

    Apply these exclusions before replaying a failed component during capture
    and before relaunching a lost host on resume after a failed capture. The
    framework may reuse a snapshot unchanged at the cut. If an exclusion
    blocks a required relaunch, refuse resume with `hold_not_resumable` and
    give the reason. Recovery then requires restore or derive.

7. **Machine failure.** A machine failure is `host_lost` for every component on it. Each is caught up separately under this section.

## 10.6.1 Restore with network

A restore or a derive of a run with routes starts a new mediator from the new attempt's lock ([S9 9.6.3](S9-containment.md#963-the-mediator)). Before it starts:

1. **Effects after the cut** require acknowledgement under [S7 7.13.5](S7-persistence.md#7135-multi-step-recovery-is-a-new-attempt) item 3. Uncertain requests on `side_effects: false` routes need no acknowledgement; they are counted and tagged.
2. **Substitution keys** ([S9 9.8](S9-containment.md#98-credentials)). A live route with derived placeholders needs the key whose check value the checkpoint file and every recording carry: absent is `substitution_key_missing`, different is `substitution_key_changed`, both at planning.
3. **Open tasks.** An instance whose checkpoint record holds a `network` list is restored by re-executing its open tasks from that list using the identity and ordering rules of [S7 7.12.5](S7-persistence.md#7125-replay-lists): a request that differs, or an entry unserved when `restored` arrives, refuses the restore (`task_diverged`). A checkpoint whose exchanges cannot be attributed to one task does not restore (`network_restore_ambiguous`, validity; fix: derive from a checkpoint between tasks).
4. **Network packages** start from their `keep` directories as after a crash ([S9 9.6.9](S9-containment.md#969-network-packages)). The requests open at the cut are lost, counted and tagged `package_requests_lost: N`; the others are counted under `package_requests_unconsumed: M`.
5. **Source modes** follow [S7 7.12](S7-persistence.md#712-source-modes),
   including the source refusals in 7.12.3.

## 10.7 Run end and monitors

1. **End conditions.** The end conditions are those of [S4 4.12](S4-time-and-scheduling.md#412-end-of-a-run). A component-requested end drains to the logically earliest `end` ([S4 4.12.3](S4-time-and-scheduling.md#4123-pending-ends)).
2. **Monitor halts.** A halt by a run-ending component, for example a monitor, is a valid outcome, not a failure. It is reported in the end record with its component, outcome and reason.
3. **Protocol violations** are counted per component in the end record and the run report. An attempt that ends in a protocol violation by an evaluated Agent is an outcome of the study, not a reason to exclude the attempt.
4. **Disagreeing with a halt.** An owner who disagrees with a halt derives a new run from a checkpoint before it. The halted run stays as it is.

## 10.8 Change sets

Restore accepts `rebind` and non-causal `settings`
([S6 6.4](S6-declarations-and-locks.md#64-causal-settings)). Derive also
accepts `set_config` (including evidence options), `inject` and
`replace_pending`. To supply changed configuration to the component's
`restore()`, derive with `set_config`.

1. **Source.** Derive accepts a checkpoint in a working store or a
    [checkpoint file](S7-persistence.md#745-checkpoint-file). Refuse restore
    or derive from a checkpoint missing a live component's snapshot
    (`snapshot_unavailable`, fix "add snapshot"). A component without
    `snapshot` can recover by catch-up inside its own run (10.6).
2. **Patched runs.** A restore with `rebind` tags the run as patched.
    Attempts record their component versions and reproducibility is reported
    per segment. Replay uses the journal without the old code.
3. **Replanning.** Apply a restore change set to the latest attempt's lock,
    or a derive change set to the checkpoint's lock. Replan with all checks
    of [S6 6.6](S6-declarations-and-locks.md#66-planning-checks), preserving
    the timebase and shuffle seed. Validate configuration, make its defaults
    explicit and use the declarations of the rebound versions. Refuse an
    invalid changed lock or setting before writing. Run the new attempt with
    exactly the lock it records.

    A restore rebind uses another version of the same component and
    preserves the entry, ports, schemas, configuration schema and
    scheduling declarations. A derive rebind preserves existing port
    contracts, driving and duration model, and may increase but never
    decrease locked lookahead. Existing bounds and channel state rely on
    these declarations.

4. **Times.** Interpret supplied times using the lock's timebase (10.8.1).
5. **Values.** Check injected and replacement values against the target port
    schema and apply its defaults as for a planned injection
    ([S6A A.3 Options](S6A-run-spec-format.md#options), [S6B B.2 Run level](S6B-lock-format.md#run-level)). Use plain
    data. A nonconforming value or an object reference where the schema
    declares an object is `change_value_invalid` (validity), with a JSON
    pointer to the offending part.

### 10.8.1 Document form

The [change-set schema](schema/awere/schemas/change-set-1.0.json) defines the
closed version 1 document and authored fields. An empty change list is
valid. The header is required even for an empty list. A bare recorded list
fails validation. Apply each change to the result of the preceding changes.
[S7B 7B.7](S7B-record-formats.md#7b7-origin-awereorigin-1) defines the list
recorded in a derive origin or a restore attempt. See the [authored and
recorded examples](vectors/change-set-1.json).

- **Reading.** Use the [S6A A.1](S6A-run-spec-format.md#a1-reading-rules)
  shared reading rules. An unsupported version is `version_unsupported`.
  For a bare list or a missing `format` or `version`, the fix tells the
  author to supply the `awere.change-set` header and put the list under
  `changes`. In each change, check `kind` first, then missing required
  members, then unexpected members, in sorted order within each group.
  Report `document_invalid` (validity) at the root or offending member, including
  `/changes/INDEX/kind` for a missing or unknown kind and
  `/changes/INDEX/MEMBER` for a missing required or unexpected member.
- **Component.** Resolve a package path relative to the change set file and
  copy the package into the experiment's component pool. A string digest
  selects a pool package. A recorded `{package_digest, manifest?}` also
  selects by digest. The selected package determines its manifest. A name
  reference requires the installed component's full name and an explicit
  version ([S6 6.2](S6-declarations-and-locks.md#62-resolution)).
  Resolve before checking rebind compatibility.
- **Configuration.** `config` replaces the whole configuration and
  `set` merges recursively into the current one. Merge objects member by
  member and replace other values, including lists and null. Use `config`
  to remove a member. Giving both choices is `document_invalid` at
  `/changes/INDEX/set`, and giving neither points to
  `/changes/INDEX/config`. A non-object `set` is invalid at its pointer.
  Merging into a non-object configuration is `config_invalid` (validity)
  at `/changes/INDEX/set`. Validate the merged configuration like a
  full one and point invalid supplied members into `/changes/INDEX/set/…`.
- **Timed changes.** A supplied `at` is exact duration text `n` or `n/d`
  in seconds, rounded up to the lock's tick grid. An omitted `at` uses
  the earliest acceptable time for an injection and keeps the existing
  time for a replacement. For a replacement, omitted `value` keeps the
  existing value, while null supplies a value. Placement and sampling
  follow [S4 4.11.3](S4-time-and-scheduling.md#4113-changes-applied-to-a-checkpoint-state).
  A derive injection adds an input to checkpoint state. The authored
  `options.injections` and the lock's planned `injections` stay unchanged.
- **Settings.** Omit a setting to keep it. Null is invalid for
  `failure_preset`, `recording`, `durability` and `hold_timeout`.
  `hold_timeout` is a positive finite number of seconds, recorded as a
  float outside the lock. A watchdog map names existing instances and
  uses the Watchdog entries of [S6A A.3](S6A-run-spec-format.md#a3-objects),
  including null for an unbounded call type. A retry change can only set
  `none` for an existing instance. Apply multiple settings changes in order.

| Code | Class | Check |
|---|---|---|
| `change_invalid` | validity | An in-memory change has an invalid time |
| `restore_change_refused` | validity | The change kind is derive-only |
| `rebind_scheduling_incompatible` | validity | A derive rebind violates 10.8 item 3 |
| `rebind_not_strict` | validity | A restore rebind violates 10.8 item 3 |
| `instance_unknown`, `setting_unknown` | engineering | The instance is absent or the setting value is unknown |
| `retry_setting_invalid` | validity | The retry setting is other than `none` or the instance is unknown |
| `instance_not_live` | validity | An injection targets an ended or removed instance, even with parked outputs. A retired id is `instance_unknown` |
| `input_unknown` | validity | A replacement names no pending or held input. Replacing a held input leaves it held |
| `change_before_tau` | validity | Placement fails the check in [S4 4.11.3](S4-time-and-scheduling.md#4113-changes-applied-to-a-checkpoint-state), which gives the earliest acceptable time |
| `change_after_end` | validity | The effective time after sampling is at or after the logical end time |

Check each change in order. For an injection, check `instance_unknown`,
then `instance_not_live`, then `change_before_tau` if an omitted time
admits no placement. For a replacement, check `input_unknown` first.
Then check `change_after_end` before `change_before_tau`.

## 10.9 Injections

The lock supplies planned injections
([S4 4.6.1](S4-time-and-scheduling.md#461-definition)). For an ad hoc
injection, take a checkpoint and derive with `inject`. Both kinds of
injection use the reserved sender `awere`
([S5 5.7.2](S5-host-protocol.md#572-advance-and-advanced)).

## 10.10 Dynamic instances

Changes to the set of dynamic instances come from the manager of a group inside the run ([S3 3.8](S3-ports-and-compatibility.md#38-dynamic-instances)). There is no user command for them. A user who wants a different set of dynamic instances derives a new run.

## 10.11 Known-bad versions

A known-bad entry matches a package digest or a framework version or range
and gives the effect, fix and policy. Planning checks the resolved package
digest and the framework's own version for new runs. `refuse` gives
`known_bad_refused` (validity). `warn` gives a `known_bad_warn` notice.

## 10.12 Refusals

Every AWERE refusal carries `stopped` (what was refused), `why` (why it
matters), `fix` (the supported route or setting) and `class` (`validity`
or `engineering`). Refusing a control command leaves the attempt in its
existing state. Other engineering refusals during an attempt follow 10.4.

The [refusal reference](../reference/refusal-codes.md) indexes the codes.
