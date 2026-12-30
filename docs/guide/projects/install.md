---
description: Install releases, individual components and data into an AWERE experiment and recover interrupted installs.
---

# Install releases, components and data

Install code and input files in an experiment so AWERE can find them by name.

## Install code and schemas

From the experiment, run `awere install PROJECT/build/` to install a release with its schemas.
Use `awere install PROJECT/build/ -e DIR` to select an experiment from outside.
[Images](../sandbox/images.md) go into the shared image store. Install an
image with `awere install REFERENCE` without `-e`.
Check names and digests with `awere list components`.

An installed component name joins the project name and the short component
name, as in `meeting.room`. It takes the project version. A different package
digest at the same name and version gives `component_version_conflict`. Follow
[the author's loop](author-loop.md) to publish an update.

Installing runs none of the code. A run does, and without a sandbox the code can do
anything you can. Treat a package from someone else like any program you download: read it, or run it
[in a sandbox](../sandbox/index.md).

## Experimenter data

Set up the experiment and install the components.

```bash
--8<-- "docs/_snippets/guides/data.sh:setup"
```

Install the input tree with a local name. In the run spec, map each bound data entry to `{"name": "paris-script"}` or a full `{"digest": "sha256:…"}` under its instance or dynamic group's `data_bindings`. AWERE resolves the name to a digest before locking the run.

```bash
--8<-- "docs/_snippets/guides/data.sh:install"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/data.sh) · [Full memory-bot spec](https://github.com/awere-ai/awere/blob/main/packages/awere-sdk/src/awere_sdk/_authoring/examples/memory-bot/drafts/memory-bot-data.json)

For two instances of `memory-bot.user`, install a second script with
`awere install --data inputs/lyon --name lyon-script`. Bind `script` separately
on each instance. For example, use these entries under `instances`:

```json
{
  "paris": {
    "component": "memory-bot.user", "config": {"lines": ["Paris"]},
    "data_bindings": {"script": {"name": "paris-script"}}
  },
  "lyon": {
    "component": "memory-bot.user", "config": {"lines": ["Lyon"]},
    "data_bindings": {"script": {"name": "lyon-script"}}
  }
}
```

A draft may also use `path`, with an optional digest to verify the tree on each attempt. Paths record a mutable data mount, so use an installed tree for a shareable spec. [Data protection](../reproducibility/data-protection.md) covers protection and exports.

Installed trees have read-only files and directories writable by the owner on the host, and L2 mounts them read-only. Before an attempt, AWERE lists the tree and reuses a full digest check only when the recorded metadata still matches and the filesystem has reliable change times. Trees of at most 64 MiB, trees with recent timestamps, and trees without a usable record get a full check, as do all trees with `AWERE_DATA_CHECK=full`.

If the installed tree is unprotected, AWERE verifies a private copy and uses that copy in the run.
Set `TMPDIR` to a directory you own and only you can write, such as a directory with mode 700.
Every directory above it must also protect the path from replacement.
A sticky directory such as `/tmp` is accepted above it.
See [`data_unavailable`](../../reference/refusal-codes.md#data_unavailable).

## Recover an interrupted install

Keep `.awere/journal.json` while diagnosing an interrupted write.
The next write recovers a journal that agrees with the index. For
`experiment_journal_invalid`, inspect pending additions before using
`awere gc --reconcile-journal`. See [install and journal recovery](../../reference/cli/awere.md#install-and-journal-recovery).

Specification — [S2 §2.3.1](../../spec/S2-component-model.md), [S6A Run spec](../../spec/S6A-run-spec-format.md), [S7 §7.4](../../spec/S7-persistence.md), [S11 §11.3](../../spec/S11-command-line.md)
