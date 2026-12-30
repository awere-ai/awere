---
description: Choose how to protect sensitive data in a run and its exports.
seo_title: Protecting run data
---

# Data protection

Protect private inputs before sharing an experiment. For a new experiment use
`awere init --protect-data`. For an existing one, open `.awere/experiment.json`.
Set `protect_data` to `true` and keep any other settings.

```json title=".awere/experiment.json" edit
--8<-- "docs/_snippets/guides/protect.edit"
```

Every start records protection from the experiment and any source run or
checkpoint. Restoring, deriving or rerunning preserves source protection.
Changing the descriptor later affects future starts and exports. A run that
already recorded protection keeps it.

## Run exports and checkpoints

Seal protected exports and run exports with stored host logs using
`--key ENV`. Overriding protection with `--allow-unencrypted` records a
warning and weaker protection. Local stores, evidence reads and live
views remain plaintext. Review live routes too.

## Experiment exports

Protected trees stay withheld even with `--data`, so `--complete` can fail.
The key seals newly exported runs. Packages, saved copies of run specs and
change sets, attachments and source run exports can remain readable. Review
those carriers first, then export with `EXPORT_KEY` set to your sealing key.

```bash
--8<-- "docs/_snippets/guides/data.sh:protect"
```

Loading a protected export enables protection in the destination experiment.
See [export protection rules](../../reference/cli/awere.md#export-protection).

Use `--source-key ENV` to check a sealed source when assembling the inventory.
See [Export and import](export-and-import.md) for the other export and load
options.
