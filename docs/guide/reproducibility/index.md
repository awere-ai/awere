---
description: Interpret reproducibility claims and use an exported record to check which claims a run supports.
---

# Reproducibility

“Reproducible” can mean several things. AWERE separates three **layers**, each
with its own conditions:

| Layer | Question | Needs |
|---|---|---|
| **Replay** | Can the record show exactly what happened? | Intact records |
| **Re-execution** | Does a new run of the same lock take the same course? | Fixed inputs and deterministic components |
| **Continuation** | Does a run restored from a checkpoint go on as if it had never stopped? | The same, and complete snapshots |

Replay checks the recorded decisions and times in the [journal](../evidence/index.md),
including for a run with live models. With digest recording you can check the
trajectory, while omitted payloads remain unavailable.

Re-execution and continuation run the components again. “The same” means an equal
[trajectory](../evidence/index.md#the-trajectory): the same messages with the same
content at the same logical times. It does not cover evidence, views or real
time.

## Hypotheses

Whether a run supports a layer depends on conditions called **hypotheses**:

| Condition | Re-execution | Continuation |
|---|---|---|
| The clock is logical and no duration is measured | ● | ● |
| Every component declares that it is deterministic | ● | ● |
| No live request was sent and every settlement used `recorded` or `cached` | ● | ● |
| Overlapping requests use tasks | ● | ● |
| L2 containment matches the lock, probes pass, data is bound by installed name or digest, and there are no plaintext grants or code changes | ● | ● |
| Snapshots are complete | | ● |
| No route limit was reached | | ● |

All three layers also need a lock that agrees with the run’s records.
One live cache miss breaks the recorded-inputs condition, even in a
superseded attempt.

Most conditions are computed from the records. Determinism and complete snapshots
are claims of the component authors. A record can contradict them and cannot prove
them, so a report calls them `claimed`.

A run whose agents call a live model supports replay only. To get a run that can
be executed again, run it once live, then use its
[recorded replies](../sandbox/recorded-replies.md) in a second run. That second
run repeats the recorded answers. It says nothing about how the model would answer
today.

A layer describes a run. A [grade](../components/grades.md) describes one
component. A run needs suitable components, and also suitable routes, data and
isolation.

## Exports

A run **export** carries the lock, recorded attempts, journals, evidence and
checkpoints within its declared coverage. Its **content root** is a digest of the
contents, so two people can check that they have the same export.

A run export does not contain the components or images. It names them by digest.
Reading, replaying and verifying need no code. Running again does, so also share
the [packages](../projects/pack-and-release.md) or export the whole experiment,
which includes them.

## The verifier

`awere-verify` checks an export without running any component. It shares no code
with AWERE, so an error in one is less likely to be hidden by the same error in
the other.

<div class="awere-figure" role="img" aria-labelledby="export-verify-desc">
--8<-- "docs/assets/diagrams/export-verify.svg"
</div>

It gives two answers. The first is whether the export is **valid**. The second is
which layers the run can claim and which hypotheses are missing. A valid export
may support replay only.

For a run export, a valid verdict establishes that

- the file contains the records and objects required by its declared coverage, and every included object matches its digest;
- the journal is unbroken, and applying its records gives the recorded states and
  checkpoints;
- no message took effect too early, and derived numbers such as network durations
  agree with the records they come from;
- a derived run starts from its source checkpoint with the recorded changes.

It does **not** establish that

- the run took place. Someone who controls the computer can write a record that
  is consistent and false;
- the components work correctly, or that their evidence is true;
- another execution would give the same result. The verifier does not try;
- the published runs are all the runs that were made. AWERE cannot see a
  selection.

If a required check could not be made, the verdict is “incomplete”, and not
“valid”.

## Related ideas

The [ACM](https://www.acm.org/publications/policies/artifact-review-and-badging-current)
distinguishes repeatability (same team, same setup), reproducibility (different
team, same setup) and replicability (different team, different setup). These terms
are about obtaining a measurement with stated precision. AWERE’s layers are about
one run and ask for an equal course. Re-execution can support the first two.
Replication needs an independent study, which no record can replace. If a result
depends on a live model, its variation is measured with several runs.

[rr](https://rr-project.org/) records a program and replays the same execution for
debugging. AWERE’s replay works one level higher. It rebuilds what passed between
the programs, and what happened inside them is not repeated.

## See also

- [Verify a run or an experiment](verify.md): commands and each check.
- [Unmet hypotheses and their fixes](hypotheses.md): how to fix a missing condition.
- [Export and import](export-and-import.md) and
  [Data protection](data-protection.md): what you share with a file.
- [S7 §7.9](../../spec/S7-persistence.md#79-reproducibility-layers): the exact
  conditions and the trusted base.
