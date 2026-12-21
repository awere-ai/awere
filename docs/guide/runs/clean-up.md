# Clean up an experiment

Never edit `.awere` by hand. Use `awere remove KIND NAME...` for specific items.
Check the available names with `awere list` and the appropriate kind.

| Command | What it removes | What keeps it |
| --- | --- | --- |
| `awere remove run RUN` | A local run and all its attempts | A derived run or rerun that names it |
| `awere remove source RUN` | Imported copies of the named run | A derived run or rerun that names it |
| `awere remove spec NAME` | A saved run spec | Nothing. Runs keep their own copy |
| `awere remove change NAME` | A saved change set | Nothing. Runs keep their own copy |
| `awere remove component NAME@VERSION` | An installed component name and its package when its last name goes | A saved spec or change selecting it, or a run or source lock using its digest when no other installed name will remain |
| `awere remove schema ID@VERSION` | A schema in the experiment pool | An installed component or a run or source lock |
| `awere remove data NAME` | A data name and its tree when its last name goes | A run or source lock, or a saved spec or change that uses it |
| `awere remove image DIGEST` | An image in the store shared by all experiments on this machine | Nothing. AWERE names the runs in this experiment that use it, and you can install the image again by digest |
| `awere remove views RUN` | The view files of a local run | Nothing. The run's records, checkpoints and evidence stay |

Run and source removal previews the files and their total size. Add `--confirm`
to delete them. Stop a running attempt before removing its run or views.
For the other kinds, removal acts immediately. If any requested name is
refused, AWERE removes none of them. Use `--json` for the full list of
dependants and `--key ENV` when dependency checks need to open a sealed source.

Use the bare component name when only one version is installed. For an unnamed
component package use a unique digest prefix from `awere list components`. A
data digest selects the whole tree and all its names. A schema id selects the
schema when only one version is present.

## Sweep unused files

```bash
--8<-- "docs/_snippets/guides/project.sh:gc"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/project.sh)

Review the unreferenced objects, packages and data trees. Use `awere gc --confirm`
to remove them and sweep leftovers from interrupted work. GC keeps schemas and
sources, and follows installed index entries and recorded locks. Dependency
checks against saved copies apply to `remove`. Repair an
unreadable store or source before retrying. For an inconsistent install journal,
follow the [journal recovery procedure](../projects/install.md#recover-an-interrupted-install).

See the [command reference](../../reference/cli/awere.md#awere-remove) and
[S7 §7.4](../../spec/S7-persistence.md).
