# Drive runs from Python

Use a Python script or test to start an experiment and read its results. The SDK calls the `awere` command for you.

```python title="study.py"
from awere_sdk import runs

exp = runs.Experiment.init("study")  # awere init study
exp.install("build")  # awere install ...
result = exp.run("run-spec.json")  # awere run run-spec.json
assert result.state == "succeeded"
for line in exp.read_trajectory(result):  # awere read trajectory RUN --jsonl
    print(line.part, line.record)
```

The layer is part of `awere-sdk`, not of a component's runtime: `awere-sdk pack` leaves it out of the
bundle. Like the CLI, it follows the [stability policy](../../reference/api-stability.md).

Install the matching `awere` beside Python or pass an argument vector
with `awere=`. Use absolute paths in mapping inputs or pass `base=`.
See [command lookup and method arguments](../../reference/api/runs.md#command-and-argument-mapping).

## Methods

Compare trajectory digests only after checking `ended`. To include a
derived run’s sources, read through the experiment containing their
histories. A checkpoint alone has no trajectory.

```python title="study.py"
trajectory = exp.read_trajectory_digest(result)
print(trajectory.digest, trajectory.ended)
joined = exp.read_trajectory_digest(derived, lineage=True)
exported = runs.RunPath("run.awere-run").read_trajectory_digest()
```

**Credentials** are given as `{id: value}` and **keys** as their 64 hexadecimal digits. Both reach
the child in its environment. Pass `credentials={"provider": value}` on every call
that needs the key. The client explicitly binds the variable names on the command line.
Values stay out of an error's `command`.

For an [imported setup](../reproducibility/export-and-import.md#consent-for-imported-material),
pass `allow_no_sandbox=True` to allow debug execution and
`allow_path=[path1, path2]` to allow the listed data paths outside the
experiment. Both apply to one call, including plans. To load your own
experiment export or one you trust, use `Experiment.init(path, from_export=file, trusted=True)`.

## Results and errors

Inspect `result.state` even when no exception was raised. For a failed
run, read `result.failures` and `result.logs`. See [results, notices and
exceptions](../../reference/api/runs.md#command-results).

## Streams and live attempts

`read_trajectory`, `read_records` and `read_evidence` yield one line at a time while the command
runs, so memory stays flat. Closing the iterator ends the command. A refusal is raised when the
first line is read.

`start_run`, `start_rerun`, `start_restore` and `start_derive` start an attempt with a console
(`--jsonl`) and return a `LiveAttempt`, a context manager:

```python title="study.py"
with exp.start_run("run-spec.json") as attempt:
    for event in attempt.events():  # until `ended`
        if isinstance(event, runs.EventHeld):
            attempt.stop()
    result = attempt.wait()  # the `ended` event as a RunResult
```

Stopping on `EventHeld` lets an unattended loop finish. When an operator
controls the run, inspect `event.hold.resumable` before deciding whether to fix
the cause and resume or stop.

`close_console()` ends the console's input, which stops a paused attempt. Leaving the `with` block
before the attempt ended (an exception, or an early `break`) sends `stop --now` and waits.

## In tests

Pack once per test session. Each SDK run starts an `awere` process.
See [Test a component through AWERE](../testing/integration-fixtures.md)
for the fixtures.

Specification — [S10 Run control](../../spec/S10-run-control.md), [S11 Command line](../../spec/S11-command-line.md)
