---
description: Check a run's inputs and component bindings in a plan before starting it.
---

# Plan and run

Check a run spec before starting any programs, then run it with the
selected inputs and seed.

## Planning

Plan a [saved copy by name or a draft by path](../projects/run-specs.md) inside the
experiment. Set `options.isolation` even for a local debug run. Install the
releases that supply schemas and bind required data on each instance or
dynamic group. Optional bindings fall back to packaged data.

Append `--plan` to the command you intend to run. Use `--json` to inspect
the complete resolved lock, resolutions and notices. The text plan shows
component resolutions when a selector adds information to the written name
and version. Planning starts no processes,
makes no network connections, and leaves saved experiment data and the image
store intact. The `not checked` line lists images the start will download,
checks that need a real start, and any unavailable credential values. A missing
image without a registry reference must be installed before planning.

For a component that declares a credential delivered directly to it, see [Grant a plaintext credential](../sandbox/plaintext-credentials.md).

## Run

For a repeat from an existing lock, [rerun](restore-derive-rerun.md#rerun)
uses real routes live by default. Use `--source` to select reply reuse.

[Create the example experiment](../projects/index.md#the-experiment-directory) and stay in `study` for these commands.

```bash
--8<-- "docs/_snippets/guides/project.sh:plan"
```

[Full tested session](https://github.com/awere-ai/awere/blob/main/docs/_snippets/guides/project.sh)

A run takes the name of its spec, here `my-setup`. Choose another
lowercase name with `--name second-try` and leave the run directory’s
name unchanged. Recover the input with `awere read spec` and inspect the
result with `awere read summary`.

Set `NO_COLOR=1` to turn off terminal colour in `awere` and `awere-sdk`.

The example spec sets its own [seed](../glossary.md#seed). For a spec without
one, choose it with `--seed` or let AWERE draw and record it.

Check `key ID → HOST` in the plan before passing `--credential ID=ENV` to
a live run. Planning checks supplied values without printing them and reports
missing values. Pass bindings explicitly on each invocation. See [Routes and credentials](../sandbox/routes-and-credentials.md).

Set `options.checkpoints` to schedule checkpoints or request one from
the [console](control.md). [Watch a run in progress](watch-a-run.md)
from another terminal.

See [run names, results and exit status](../../reference/cli/awere.md#planning-and-run-results).

Specification — [S6 Declarations and locks](../../spec/S6-declarations-and-locks.md), [S10 Run control](../../spec/S10-run-control.md), [S11 §§11.3–11.4](../../spec/S11-command-line.md)
