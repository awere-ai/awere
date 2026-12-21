# The semantic kernel of AWERE

Use this note to check that a feature preserves the semantic kernel described in
[S7 §7.10](../spec/S7-persistence.md#710-no-side-doors).
The scheduling and journal rules are in [S4](../spec/S4-time-and-scheduling.md) and
[S7B](../spec/S7B-record-formats.md).

The primitives are:

- **P0 — Lock.** The fixed inputs by digest: packages, images, configuration, graph, timing,
  routes, seed and end conditions (S6). The fold also takes the attempt's scheduling `spec`;
  binding that projection to the lock needs the manifests (`lock_as_planned`, S7 7.9).
- **P1 — Execution.** One call takes opaque component state, configuration and a batch,
  can receive network replies while running, and returns a result and new state (S4 4.5).
  Results are recorded. Determinism is an author's claim, not a kernel assumption.
- **P2 — Positions.** Integer ticks and microsteps give the reference order; S4 4.5.4 and
  4.7.2 define positions and batch order. Checking causality on the completed trajectory
  needs no safe-time computation. The live scheduler uses S4 4.6 paths to choose
  removals and parked releases and records them at `settle` events; the fold applies
  those lists (S7B 7B.3). Message-limit frontiers need start terms but no paths.
  Replay also checks call legality and bounds. A verifier may omit those
  scheduling-decision checks without changing the folded state.
- **P3 — Journal and fold.** One hash-chained journal per attempt; pure `apply` reconstructs
  framework state from the start and records (S7 7.8). The journal payload registry
  in `spec/formats.md` lists the record types. The fold reads the attempt's scheduling
  spec (S7B 7B.8), recomputes consequences, and advances the recording cursor as
  soon as it applies a selection record (S7B 7B.5). Verification also reads control
  records and evidence. State must be bounded by what remains open (S7 7.8.1).
- **P4 — Outside input.** Every outside value enters once, recorded before use: results,
  settlements, measured times, commands, boundary failures and scheduler choices (S7 7.7,
  7.10 rule 5). Replay takes the recorded decision. Rejected records omit `elapsed`
  (S7B 7B.3).
- **P5 — Cut and checkpoint.** A cut has no call in flight, except the excluded calls of a
  failure boundary. A checkpoint couples framework state and component captures. Restore
  starts another attempt; derive applies a change set to a source checkpoint (S7 7.11).
  Checking derive needs the source checkpoint document as well as its state, to bind the
  state to the origin's digest. Snapshot completeness remains an author's claim.

Framework state is a function of journal order and the scheduling spec, not of trajectory
alone. A trajectory comparison must exclude bounds, wall time and commit order.

The properties to preserve are fold/checkpoint equality, continuation, schedule independence,
lookahead safety, derive correctness, the settlement fence, intent before effect,
re-execution, control/evidence non-interference, progress and attempt joining. Their
hypotheses are the closed table of S7 7.9. Live services, live network packages and route
limit counts are outside state. Integrity does not prove an input true: the framework,
mediator and containment remain trusted (S7 7.9.1). Export verification checks integrity and
closure. Trajectory reading checks the fold.
[`awere-verify`](../docs/guide/reproducibility/verify.md) independently checks replay, derived numbers and
other conditions defined in [S7 §7.8](../spec/S7-persistence.md#78-the-transition-function-and-replay), and reports
the reproducibility hypotheses from S7 §7.9. S7B identifies causal facts that the fold
applies as recorded.

## Feature-design checklist

Address these questions when designing a feature.

1. **Lock.** Which lock members does it add or read? (P0)
2. **Outside values.** Which values come from outside the lock and earlier records? Which
   record holds each, and is it written before first use? (P4)
3. **State.** Does it change framework state? Through which causal record and members?
   Does state stay bounded by what is open? (P3)
4. **Derived numbers.** Which numbers are computed from records? Which pure function and
   vector pin each, and who recomputes it?
5. **Positions.** Does it add a rule for a result's or input's effective position? A change
   only to when the scheduler may call is a scheduler term; the causality verifier does
   not change. (P2)
6. **Cuts.** What can be open at a cut? What do restore and derive do with it? (P5)
7. **Failures.** Is each failure it causes a recorded failure?
8. **Hypotheses.** Which S7 7.9 rows does it need? Does it add one? How do records show it?
9. **Trajectory.** Does it add a trajectory-document member? Is that member independent
   of bounds, wall time and commit order?
10. **Formats and names.** Which formats change version, and which public names are new?
