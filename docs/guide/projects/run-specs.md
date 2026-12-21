# Run specs and change sets

Try a draft, save it by name or recover the settings of an earlier run.

## The run spec

Use a run spec for a fresh run. A change set lists changes to make at a
checkpoint, such as a new configuration, another component version (a
rebind) or edits to pending messages. See [Apply a change set](../runs/apply-a-change-set.md)
for which changes restore and derive accept.

This excerpt from the [example experiment](index.md#the-experiment-directory) selects two installed components by name and version. Each instance's `component` is a key from this map, such as `meeting.room`. Dynamic groups use the same keys.

```json title="drafts/meeting-setup.json"
--8<-- "docs/_snippets/guides/meeting-components.json"
```

[Full tested run spec](https://github.com/awere-ai/awere/blob/main/packages/awere-sdk/src/awere_sdk/_authoring/examples/meeting/drafts/meeting-setup.json)

A key with a dot is the name of an installed component, and its value is the exact version.

For a key you choose, use a name without a dot and give it an object as its value.
Use these keys for paths, digests and additional versions.

- `{"path": "DIR"}` for a package or development directory that is not installed;
- `{"digest": "DIGEST"}` for a package known only by its digest;
- `{"component": "meeting.room", "version": "0.2.0"}` for a second version of a component in
  the same run. Without `version`, the component must have a single installed version.

An instance without `launch` runs on this computer, and one without `config` gets `{}`,
which must still satisfy the component's schema. `options.seed` fixes the run's seed. Without it, pass
`--seed`, or planning draws one and records it. `same_instant_order` changes the ordering rule
for all receivers or for single ones.

## Save a copy by name

A saved copy may refer only to installed names or digests. Editing the
draft leaves the saved copy unchanged. See [saved-copy commands and rules](../../reference/cli/awere.md#named-inputs).

```bash
--8<-- "docs/_snippets/guides/project.sh:change"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/project.sh) · [Full change set](https://github.com/awere-ai/awere/blob/main/packages/awere-sdk/src/awere_sdk/_authoring/examples/meeting/drafts/ben-forgets.json)

`awere run FILE --save NAME` saves the exact bytes after planning and
preparation, including image checks. A refusal before that point leaves any
existing saved copy intact. A later launch failure leaves the new copy saved.

## Recover a run spec

Use the run you created in [Plan and run](../runs/plan-and-run.md), or substitute your own run name.

```bash
--8<-- "docs/_snippets/guides/project.sh:input"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/project.sh)

You can also recover a change set from an attempt. See
[saved-copy recovery](../../reference/cli/awere.md#named-inputs).

Specification — [S6A Run spec](../../spec/S6A-run-spec-format.md), [S7B §7B.9](../../spec/S7B-record-formats.md), [S10 §10.8.1](../../spec/S10-run-control.md), [S11 §11.3](../../spec/S11-command-line.md)
