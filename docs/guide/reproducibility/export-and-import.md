---
description: Share a run, checkpoint or experiment in an export and import the records you need into another experiment.
---

# Export and import

Verify exports before analysis or reuse.

## Export

Use `awere export run RUN -o FILE` to share a run's recorded attempts, checkpoints, and authored inputs. Use `awere export checkpoint RUN CHECKPOINT -o FILE` to share only a particular cut. A derived run or checkpoint carries an origin. Lineage verification also needs the source run's export.

For each bound input, the run export gives the binding and digest.
To include the input tree, [export the experiment](#export-and-load-a-whole-experiment).

For a derived run, follow the export notice to export or verify its parent.
`export run --with-source` writes each locally exportable ancestor beside
the new file, named after the run. Obtain missing exports separately and
pass them to `awere-verify --source`.

Choose a new file. Seal protected data and stored host logs with
`--key ENV`. Include views with `export run --views` and inspect them
with `awere read views --path run.awere-run`. Experiment exports omit views.

## Export and load a whole experiment

Use the names of your own runs here. In this example `variant`
was [derived](../runs/restore-derive-rerun.md) from `my-setup`.

```bash
--8<-- "docs/_snippets/guides/project.sh:exchange"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/project.sh)

An experiment export carries the descriptor, runs, sources, pooled packages
and schemas, the index and saved copies of run specs and change sets. Include
drafts or other files explicitly with `--attach PATH`. See [export and load
rules](../../reference/cli/awere.md#export-and-load-rules) for attachment handling.

Review [data protection](data-protection.md) before including trees with
`--data`. Inspect the JSON inventory for missing inputs and image references.
To carry installed inputs, run
`awere export experiment --complete --data -o ../study.awere-exp`.
A `path` binding causes `export_incomplete` with `--complete`. Install the
tree and bind it by name or digest before running the study you intend to share. Image bytes still
travel separately.

Load with `awere init TARGET --from FILE`. Choose a new or empty directory
with a writable parent on the same filesystem. Check the expected root
if available. Reinstall omitted data and pull images by digest.

Re-sealing a run produces a new content root even with the same key.
Compare trajectory digests across sealed copies. See [export and load
rules](../../reference/cli/awere.md#export-and-load-rules).

## Import

For a single run export or checkpoint use `awere import FILE`. Install the
packages and schemas named in the lock before deriving from it. Check for
an existing source with the same run id before replacing anything.

## Consent for imported material

AWERE asks when a setup you did not write makes a decision that affects your
machine. A component in a sandbox needs no trust. Without a sandbox by your own
choice, the decision is yours. Experiments you make yourself, including with
`awere-sdk example` or `awere-sdk init`, are your own.

A setup is imported in two cases:

- Any start in an experiment loaded with `awere init --from FILE`. Add `--trusted`
  when you load your own export or one you trust, and the experiment is yours.
- A rerun or derive taken directly from a run or checkpoint added with
  `awere import FILE`. The run it makes is your own.

For an imported setup:

- **No sandbox.** Pass `--allow-no-sandbox` on each start that uses `debug`. Its
  code can read and change your files and use the network as you. Restore,
  derive and rerun never change an isolation level.
- **Data paths.** Pass `--allow-path PATH` for each directory outside the
  experiment. AWERE follows symlinks first.
- **Images.** AWERE does not fetch a missing image. It names the registry, the
  digest and the `awere install REFERENCE` command, also with `--plan`.

## Verified run exports and analysis

Use [the independent verifier](verify.md) for integrity and claim checks.

An analysis reads run data through the `awere` command, as a child process, with `--json` and
`--jsonl`.
Evaluation is post hoc, over run exports and checkpoints. `--path` reads a run export
without an experiment directory; the export is opened and verified completely before anything is
written, and a damaged one is refused:

```bash
awere export run RUN --out run.awere-run --json   # "content_root": the digest of this export
awere read summary --path run.awere-run --json                 # run_id, content_root, attempts, end, completeness, warnings, counts
awere read summary --path run.awere-run --expect-root sha256:...  # refused unless the export has this content root
awere read evidence --path run.awere-run --jsonl               # attempt, sequence, execution, instance, record
awere read records --path run.awere-run --jsonl                # every journal record, with its kind and record_type
awere read object --path run.awere-run sha256:... --out blob.bin
```

For a journal record, cite the run ID, export content root, attempt and journal
sequence. For evidence, cite the run ID, content root, attempt, instance,
execution and evidence sequence. The evidence sequence counts records within
that execution. See [citation fields](../../reference/cli/awere.md#citing-exported-records).

Specification — [S7A Export formats](../../spec/S7A-export-formats.md), [S11 §11.3](../../spec/S11-command-line.md)
