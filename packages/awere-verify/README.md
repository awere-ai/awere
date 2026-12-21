<picture>
  <source media="(prefers-color-scheme: dark)" srcset="https://raw.githubusercontent.com/awere-ai/awere/main/docs/_theme/brand/awere-horizontal-reverse.svg">
  <img src="https://raw.githubusercontent.com/awere-ai/awere/main/docs/_theme/brand/awere-horizontal-color.svg" width="220" alt="AWERE">
</picture>

# awere-verify

`awere-verify` checks an exported AWERE run or experiment without running
the study. It implements the AWERE specification independently of the
framework and SDK. It needs Python 3.12.3 or newer.

```sh
python -m pip install awere-verify
awere-verify run.awere-run
awere-verify derived.awere-run --source run.awere-run
awere-verify study.awere-exp --json
```

For a run, the verifier checks that the file is intact, replays the journal
and computes the trajectory digest. Pass the source run's export with
`--source` to check the lineage of a derived run. For an experiment, it checks
each run and source in the export and lists the installed components,
packages and schemas. The verdict is `valid`, `invalid` or `incomplete`.
Each check names the relevant clause of the specification.

To check a sealed export, install `awere-verify[sealed]` and pass
`--key AWERE_KEY` with the export key in the `AWERE_KEY` environment variable.
For an experiment, use `--source-key ENV` if its sources use another key.
Otherwise the verifier tries the run key for sources. A sealed member
without a usable key leaves the verdict incomplete. Both kinds of export
use `awere.verification-report` version 1 for JSON reports.

To check the specification vectors, pass the matching release's `spec/`
directory to `awere-verify --vectors spec`. The verifier's source distribution
includes its tests. To run them, set `AWERE_SPEC_DIR` to the matching
specification directory from the repository.

The three AWERE distributions share a release version. See the
[verifier guide](https://awere.dev/latest/guide/reproducibility/verify/),
[command reference](https://awere.dev/latest/reference/cli/awere-verify/),
[specification](https://awere.dev/latest/spec/) and
[changelog](https://github.com/awere-ai/awere/blob/main/CHANGELOG.md).
