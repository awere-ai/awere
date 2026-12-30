---
description: Continue a run from a checkpoint, branch with a change set or start again from the original lock.
---

# Restore, derive and rerun

- The run crashed or was stopped, and you want it to go on: **restore**.
- You want to change something and compare with the original: **derive**.
- You want to repeat the whole run from its start: **rerun**.

The [comparison](index.md#restore-derive-and-rerun) shows what each may change.

[Schedule checkpoints in the run spec](index.md#checkpoints).
List checkpoints with `awere read checkpoints RUN -e DIR --json`. Inspect the
framework state and snapshot entries with `awere read checkpoints RUN NAME -e DIR --json`.
Keep the packages named in the lock available. Each attempt starts with
fresh data mounts.

AWERE applies a change set to the latest attempt’s lock for restore and
the checkpoint’s lock for derive. Append `--plan` to preview either
continuation's checkpoint, changes and lock before starting. The same
flag on `rerun` previews a fresh start from the source lock. See [source selection and package checks](../../reference/cli/awere.md#checkpoints-and-source-selection).

<div class="awere-figure" role="img" aria-labelledby="change-set-desc">
--8<-- "docs/assets/diagrams/change-set.svg"
</div>

## Restore: the same run, a new attempt

```bash
awere restore RUN -e out/study cp-1-1 [--changes drafts/changes.json]
```

Wait for the current attempt to finish. Change
only non-causal settings or rebind the same component with unchanged
ports, schemas and scheduling declarations. A rebind marks the run
`patched`. Derive from imports instead.

For each real route, restore keeps the checkpoint’s reply list and
position if you omit `--source` or repeat the checkpoint’s mode explicitly.
Switching to `live` drops the list. Switching to `recorded` or `cached` builds
a new list from committed exchanges after the cut in the checkpoint
attempt. Selecting a new list requires the source journal.

## Derive: a new run

```bash
awere derive RUN -e out/study cp-1-1 --changes drafts/arm-b.json
```

The new run takes the name of its change set, `arm-b`.

Derive to compare arms or continue an [imported source](../reproducibility/export-and-import.md#import).
Restoring the new run’s `start` checkpoint preserves
injections and pending message changes. Omit the checkpoint name only
for a checkpoint file.

The source's packages must be in the pool. If they are not, as when you derive from a run that
you imported, the derive is refused (`component_not_found`), naming the missing digests, with
the fix `awere install PACKAGE -e DIR`. Install the releases that provide the source's
component packages and schemas.

## Rerun

```bash
awere rerun RUN -e out/study --name run-copy
```

The lock fixes the seed and timebase. Check `rerun_of` in the summary.
Lineage follows derivations only.

Rerunning a derived run starts from its lock and seed and omits the derivation
checkpoint state and pending-message edits, including injections. Use
`derive` to continue an arm.

## Replay without new charges

| Command | Default for a real route | Can a call incur a new charge? |
| --- | --- | --- |
| Restore | Checkpoint mode and position | Yes if live or on a cache miss |
| Derive | Live from the checkpoint | Yes |
| Rerun | Live from the beginning | Yes |

Keep `options.recording.messages` at `full` on the source run to retain reply
bodies. The route name is the key under `network.routes` in the run spec or
lock. For example, to repeat a run whose only real route is `api.example.org`,
use the source run’s committed replies in order:

```bash
awere rerun RUN --name replay --source api.example.org=recorded
```

Repeat `--source` with `recorded` for every real route that can call a paid
service. Omit the credential if only recorded routes use it. A recording
miss stops the run. With `cached`, a miss goes live and can cost money.
Rerun reads the effective history. Derive reads only the checkpoint
attempt after the cut. Recording targets stay recorded. A real route used
by a network package cannot select `recorded`. See [reply reuse](../sandbox/recorded-replies.md#reuse-a-source-run).

## Lineage

A derived run's trajectory starts at `start`. Its lineage, the chain of runs it was derived
from, is read by id from the directory:

```bash
awere read lineage ARM_B -e out/study
awere read trajectory --lineage ARM_B -e out/study --jsonl
```

Check `partial` and each level’s `problem`. A joined trajectory needs
every ancestor’s history. Import missing run exports and supply keys
for sealed sources. A checkpoint file alone cannot supply history.

- [Apply a change set](apply-a-change-set.md)

Specification — [S7 §§7.3, 7.11–7.12](../../spec/S7-persistence.md), [S10 §10.8](../../spec/S10-run-control.md), [S11 §11.3](../../spec/S11-command-line.md)
