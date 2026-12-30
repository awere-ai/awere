# Read a run

Recover a run’s inputs, compare trajectories and read evidence from each
attempt.

## Inspect the record

Inside the experiment, run `awere read summary RUN`. Use `--path P` to
choose a specific directory, export or checkpoint. A checkpoint alone
has no history.

To recover the authored input use `awere read spec RUN`. Redirect its standard output to a file or save it under a fresh name with `awere add spec NAME --from-run RUN`.

```bash
awere read summary RUN          # state, attempts, hosts, end, checkpoints, lock digest, AWERE version
awere read checkpoints RUN --json      # checkpoints with kind and content digest
awere read checkpoints RUN cp-1-1 --json  # state and snapshot entries
awere read trajectory RUN --jsonl  # outputs, drops, component ends, membership changes and cuts, grouped by kind, then the run end
awere read records RUN --jsonl     # the journal records of every attempt
awere read evidence RUN --jsonl    # the evidence records
awere read summary --path study.awere-run --json
```

In scripts, check the exit status for command success and read values from
`--json` or `--jsonl`. Never parse the human-readable text.

`--batches` adds batch records before the other trajectory records. For large trajectories, point `TMPDIR` at
disk if `/tmp` uses memory. Compare full digests with `--digest --json`.
Include `--lineage` to join a derived run to its sources. See [reader
formats and storage](../../reference/cli/awere.md#run-readers).

To count observations along the final trajectory, keep each earlier attempt
only up to the checkpoint its successor restored. Match evidence to committed
executions using `read records`. Exclude evidence tagged `caught_up` and count
evidence from failed executions separately.

An output that carries objects lists them in its record as the JSON pointers of their
references in the value; the reference at each is `{"digest", "size", "media_type"}`. `read object` writes the
bytes of one object that the run holds, verified against its digest, to a file that must not
exist yet:

```bash
awere read object RUN sha256:... --out blob.bin
```

An object the run does not hold, or whose bytes do not match the digest, is a refusal
(`object_unknown`).

- [Watch a run in progress](../runs/watch-a-run.md)

Specification — [S11 Command line](../../spec/S11-command-line.md)
