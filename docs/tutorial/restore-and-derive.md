---
description: Return to a checkpoint and test how a shorter memory affects the meeting.
minutes: 5
prerequisite: "1.2"
download: none
---

# 1.3 Restore and derive

Does Ben’s memory matter? Return to a checkpoint in `meeting-setup` and try
a shorter memory for Ben. Stay in `my-study`.

```bash
cd ~/awere-tutorial/my-study
```

You can go back to a [checkpoint](../guide/glossary.md#checkpoint) in two ways:

- To **[restore](../guide/glossary.md#restore)** is to continue the same run from there.
  Each start or restart of a run is an **[attempt](../guide/glossary.md#attempt)**.
- To **[derive](../guide/glossary.md#derive)** is to start a new run from there, usually with a change.

<div class="awere-figure" role="img" aria-labelledby="meeting-runs-desc">
--8<-- "docs/assets/diagrams/meeting-runs.svg"
</div>

## Repeat the same conversation

```bash
--8<-- "docs/tutorial/sessions/3.sh:checkpoints"
```

```text
--8<-- "docs/_snippets/out/3-checkpoints.txt"
```

`cp-1-1` is the first numbered checkpoint of attempt 1. Checkpoint names belong
to a run. A branch begins with a checkpoint called `start`.

At 3.5 seconds Ana schedules a reply for 4 seconds. The checkpoint at 3.75 seconds
saves that scheduled reply. Everyone has already heard Chloe rule out Monday.

Restore the run. The room and the three attendees start with their saved memory
at 3.75 seconds.

A **[trajectory](../guide/glossary.md#trajectory)** follows the messages
and how the run ends. After a restore it follows the new attempt from the
checkpoint on. Compare its [digest](../guide/glossary.md#digest) before and after.

```bash
--8<-- "docs/tutorial/sessions/3.sh:restore"
```

<details open class="awere-output" markdown="1">
<summary>Restore and compare</summary>

```text
--8<-- "docs/_snippets/out/3-restore.txt"
```

</details>

The two digest prefixes matched in this recording. To compare the full fingerprints, add `--json` to
both trajectory commands and compare their `digest` values.

The run now has two attempts, and AWERE keeps what both of them wrote. That is why it counts
**13 [evidence](../guide/glossary.md#evidence) records**: eight from the first attempt, and five from the second, which
repeated the last four messages and the outcome.

## Give Ben a shorter memory

What would have happened if Ben remembered only one message? Ask that from the checkpoint on.
A **[change set](../guide/glossary.md#change-set)** lists edits to a setup.
This one is saved as `ben-forgets`.

```json title="drafts/ben-forgets.json"
--8<-- "packages/awere-sdk/src/awere_sdk/_authoring/examples/meeting/drafts/ben-forgets.json"
```

It has one edit. `set_config` changes the **[configuration](../guide/glossary.md#configuration)**, the settings, of one
[instance](../guide/glossary.md#instance). Under `set` you name only what is different: `memory` becomes 1. Ben's busy days
stay as they were. The component [applies the change in `restore`](../guide/state/restore-component-state.md#restore),
where Ben trims his saved history to the new limit.

Give the command the run, checkpoint and change set (`-c`). Use `--plan` first.

```bash
--8<-- "docs/tutorial/sessions/3.sh:plan"
```

```text
--8<-- "docs/_snippets/out/3-plan.txt"
```

The plan links the branch to `cp-1-1` and shows Ben’s memory changing to 1.
`source run` identifies the original by its full ID. Start the branch.

```bash
--8<-- "docs/tutorial/sessions/3.sh:derive"
```

```text
--8<-- "docs/_snippets/out/3-derive.txt"
```

`ben-forgets` starts as a separate run. As with `awere run`, a second derive would
make a second run of that name. Read its **[lineage](../guide/glossary.md#lineage)**,
the record of where it came from and what changed.

```bash
--8<-- "docs/tutorial/sessions/3.sh:lineage"
```

<details open class="awere-output" markdown="1">
<summary>Where the branch started</summary>

```text
--8<-- "docs/_snippets/out/3-lineage.txt"
```

</details>

The lineage points to `meeting-setup` and its checkpoint. `memory 10 -> 1` is
the only change.

The new run begins at the checkpoint. Its evidence starts with message 4. The first three
messages are in `meeting-setup`.

```bash
--8<-- "docs/tutorial/sessions/3.sh:evidence"
```

<details open class="awere-output" markdown="1">
<summary>Conversation after the checkpoint</summary>

```text
--8<-- "docs/_snippets/out/3-evidence.txt"
```

</details>

Ben forgets that Chloe ruled out Monday and proposes it again. They still settle on Friday,
but after eleven messages instead of seven.

Try [playing the conversations side by side](../index.md#example-explorer).

## Try another change set

What if Ben could meet on Wednesday? The example came with a second change set,
`ben-free`. It removes Wednesday from his busy days.

```json title="drafts/ben-free.json"
--8<-- "packages/awere-sdk/src/awere_sdk/_authoring/examples/meeting/drafts/ben-free.json"
```

`busy` is a list, and `set` replaces the whole list, so the file lists the day that stays.

Derive from `meeting-setup` again, from the same checkpoint. The new run is called
`ben-free`, like the change set.

```bash
--8<-- "docs/tutorial/sessions/3.sh:calendar"
```

```text
--8<-- "docs/_snippets/out/3-calendar.txt"
```

Ben accepts Wednesday, Chloe agrees, and the meeting is settled in six messages.

You now have four runs. List them.

```bash
--8<-- "docs/tutorial/sessions/3.sh:runs"
```

```text
--8<-- "docs/_snippets/out/3-runs.txt"
```

`FROM` shows the two branches and the checkpoint they share.

## Remove an extra run

If you ran a step twice, you can delete the extra run. `awere remove run` first shows what
it would delete. When two runs share a name, give the full id that `awere list runs` shows.

```bash
--8<-- "docs/tutorial/sessions/3.sh:cleanup"
```

```text
--8<-- "docs/_snippets/out/3-cleanup.txt"
```

Nothing is deleted yet. Add `--confirm` to delete the run for good. Here you keep it.
AWERE refuses to delete a run that another run started from. To delete other things, see
[Clean up an experiment](../guide/runs/clean-up.md).

## Go further

- [Choose between restore, derive and rerun](../guide/runs/restore-derive-rerun.md)
- [Trace a branch back to its source](../guide/runs/index.md)
