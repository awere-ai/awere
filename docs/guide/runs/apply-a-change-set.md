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

Publish a new version to repair or debug a run. Restore requires the same
component with compatible declarations. AWERE 0.9 also accepts a different
compatible component on derive. It must [read the old state](../state/restore-component-state.md#evolve-a-snapshot)
to continue. From 0.10.0 derives will require the same component too.
Compare methods by configuration or in fresh runs.
See [change-set operations](../../reference/cli/awere.md#change-set-operations).

## Change a setting

Starting from the meeting run in [Plan and run](plan-and-run.md), save this as
`drafts/ben-forgets.json` or use the draft supplied with the example.

```json title="drafts/ben-forgets.json"
--8<-- "docs/_snippets/guides/change-set.json"
```

```bash
awere derive my-setup cp-1-1 --changes drafts/ben-forgets.json
```

`set` merges objects member by member. It cannot remove a member. To remove
one, supply the whole configuration in `config` with that member omitted.
AWERE records the resulting configuration.

## Inject a message

For example, derive from the meeting checkpoint and inject
`{"text": "Friday"}` at `room.hear` at 4 s. Save the injection as a change set.

```json title="drafts/remark.json"
{
  "format": "awere.change-set",
  "version": 1,
  "changes": [
    {"kind": "inject", "instance": "room", "port": "hear",
     "value": {"text": "Friday"}, "at": "4"}
  ]
}
```

Run `awere derive my-setup cp-1-1 --changes drafts/remark.json`.
The derived run’s `start` checkpoint
holds a pending input.

## Change a pending message

Inspect the derived checkpoint with `awere read checkpoints remark start --json`.
Copy the ID from `state.components.<instance>.pending`. Use it to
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
