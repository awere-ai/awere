# Testing AWERE

Follow the [contributor setup](../CONTRIBUTING.md#set-up). Add a regression
test for every fix. The gates keep scratch files outside the checkout.

## Which gate to run

- Run `tools/check.sh fast` while developing. It runs Ruff lint and format
  checks, `ty check`, and `tests/unit`, with checkout hygiene checks before
  and after.
- Run `tools/check.sh branch` before opening a pull request. It runs the
  same static checks, checks layering, and runs the independent verifier's
  suite and the specification vectors. It runs `tests` and
  `packages/awere-sdk/tests` without the soak tests. It then runs selected
  compatibility tests on Python 3.12.3, 3.13, 3.14 and 3.15 and checks checkout
  hygiene again.
- Maintainers run `tools/check.sh release` before tagging. It runs the branch
  gate's static checks, layering, verifier checks and full suite on the
  default interpreter. It runs the framework, SDK and verifier suites again
  on Python 3.12.3 and 3.15. It then runs the L2 containment probes, waits for
  a quiet host, runs the soak tests in one process, and checks checkout hygiene.

CI runs the same test tiers through `tools/check.sh step NAME`. Use `step`
to run an individual check. The names are `lint`, `layering`, `unit`,
`integration`, `verifier`, `python-compat`, `release-tests` and `containment`.
Use `--python-min` and `--python-newest` to select installed interpreters
for the 3.12.3 and 3.15 slots. `--workers N` sets the number of pytest workers.
The script normally chooses two to eight based on load and available memory.

## Read the result

Read the step summary and the last line, `exit=N`. Status 0 means success,
1 means failure, 2 means a usage or environment error, and 75 means the host
stayed too busy for the soak. Some steps pass through their own exit status.

The suites rerun ordinary parallel test failures once without parallel
workers. `LOAD-SENSITIVE` lists tests that failed in parallel and passed
alone. Fix the cause and keep the assertion. Use `@pytest.mark.serial` for a
test that truly cannot run beside others. The suites run these tests after
the parallel tests.

## Soak tier

The soak tests exercise real host processes in long runs. They check memory
and throughput, host recovery, restore, derive, and verification of run
exports. The default suite skips this tier. Run it on a quiet host before a
release or to check a change that could affect long runs. Set `TMPDIR` to a
directory outside the checkout.

```sh
uv run pytest -m soak -p no:cacheprovider \
  --basetemp "$(mktemp -d "$TMPDIR/awere-soak.XXXXXX")"
```

Set `AWERE_SOAK_SCALE` above 1 to run for longer. The release gate normally
waits up to 600 seconds for the one-minute load average to fall to half the
core count, rounded down. `CHECK_QUIET_LOAD` and `CHECK_QUIET_WAIT` set those
limits.
