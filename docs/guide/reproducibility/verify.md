---
description: Independently verify a run or experiment export and read the results before sharing it.
---

# Verify a run or an experiment

Check an export’s integrity and identify which reproducibility claims
its records support.

## Install and run

Install `awere-verify` independently of the framework. For sealed files install its `sealed` extra. For a derived run, supply the [export](export-and-import.md) of its parent too.

```bash
--8<-- "docs/_snippets/guides/project.sh:verify"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/project.sh)

Supply each ancestor with `--source FILE`. For a sealed export name
the key variable with `--key ENV`. For an experiment export, use
`--source-key ENV` for carried sources sealed with another key.
For a run export with a separately received content root, use `--expect-root DIGEST`.

## What it checks

A run report checks its container and committed records, then lists the [reproducibility layers](index.md) it can claim. A valid export may have one or more [unmet hypotheses](hypotheses.md).

For an experiment, inspect the dependency report even if integrity
passes. The recipient may still need packages, data or images.
Check for incomplete verification before treating a report as a pass.
See [checks](../../reference/cli/awere-verify.md#verification-checks) and
[exit statuses](../../reference/cli/awere-verify.md#input-and-exit-status).

Compare `digest` from `awere read trajectory RUN --digest --json` with
`trajectory_digest` from `awere-verify FILE --json`. To compare the lineage
digest, add `--lineage` to the reader and supply all ancestors. Compare with
the verifier's `lineage_trajectory_digest`.

A consistent journal can be fabricated. Check who supplied the record
before drawing conclusions about the experiment.
See [trust limits](../../reference/cli/awere-verify.md#verification-inputs-and-trust-limits).

## Publish a run for others to verify

When you publish a run export, give its content root where readers find it
without the file: in the paper or in the data repository's description. A
reader checks the file against it with `--expect-root`.

Quote the content root, not a checksum of the file. Exporting the same run
again writes a different file with the same content root. A sealed export is
the exception: sealing again gives a new content root.

AWERE does not sign exports. To show that an export is yours, sign the file
or its content root with a general signing tool, or deposit the file in a
data repository that gives it a DOI. This shows which file you published. It
does not show that the run took place.

Specification — [S7 §§7.8–7.9](../../spec/S7-persistence.md), [S7A Export formats](../../spec/S7A-export-formats.md), [Verification report 1.0](../../spec/schema/awere/schemas/verification-report-1.0.json)
