# Apply a change set

Apply a change set at a checkpoint to replace a program, adjust a setting or change a pending message.

<div class="awere-figure" role="img" aria-labelledby="change-set-desc">
--8<-- "docs/assets/diagrams/change-set.svg"
</div>

## Change sets

A change set is a JSON file with a `format`, a `version` and the list of
typed changes in `changes`. Restore accepts engineering settings and a
compatible rebind. Use derive for configuration changes, injections and edits
to pending messages. Every live component needs a snapshot. To change
component state in a derived run, pass a `set_config` that
[the component applies in `restore()`](../state/restore-component-state.md#restore).

## Rebind a component

Starting from the meeting run in [Plan and run](plan-and-run.md), pack and
install an update to the attendee. Run these commands in `study`.

```bash
awere-sdk pack meeting --component meeting.attendee:Attendee --release-version 0.1.1
awere install meeting/build/
```

Save this as `drafts/rebind-ben.json`.

```json title="drafts/rebind-ben.json"
--8<-- "docs/_snippets/guides/rebind-ben.json"
```

```bash
awere restore my-setup cp-1-1 --changes drafts/rebind-ben.json
```

Restore requires a new version of the same installed component with compatible
declarations. Use `awere derive` with the same kind of change to put another
component with matching ports in its place. That component must
[accept the old one's state](../../reference/sdk-state.md#configuration-changes-and-objects). See [change-set operations](../../reference/cli/awere.md#change-set-operations).

## Change a setting

Starting from the meeting run in [Plan and run](plan-and-run.md), save this as
`drafts/ben-forgets.json` or use the draft supplied with the example.

```json title="drafts/ben-forgets.json"
--8<-- "docs/_snippets/guides/change-set.json"
```

```bash
awere derive my-setup cp-1-1 --changes drafts/ben-forgets.json
```

`set` merges members into the source configuration. Use `config` to replace
the whole configuration. The new run records the merged whole.

## Change a pending message

Inspect the checkpoint with `awere read checkpoints RUN CHECKPOINT --json`.
Copy the ID from `state.components.<instance>.pending`. For example, derive from the meeting checkpoint and inject
`{"text": "Friday"}` at `room.hear` at 4 s. The derived run’s `start` checkpoint
holds a pending input. This change uses the ID from that checkpoint to
move the remark to 5 s.

```json title="drafts/shift-remark.json"
{
  "format": "awere.change-set",
  "version": 1,
  "changes": [
    {"kind": "replace_pending", "input": "in:4000000000.1:awere:change-0:room:hear", "at": "5"}
  ]
}
```

Pass a file path or a [saved copy's name](../projects/run-specs.md) to
`--changes`. See [change-set operations](../../reference/cli/awere.md#change-set-operations)
for time and value rules.

Specification — [S7 §§7.3, 7.11–7.12](../../spec/S7-persistence.md), [S10 §10.8](../../spec/S10-run-control.md), [S11 §11.3](../../spec/S11-command-line.md)
