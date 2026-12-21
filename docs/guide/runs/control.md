# Control a live run

Pause an experiment, save its progress, resume it or stop it from a terminal or another program.

## From the command line

Type one command per line in the foreground console, or supply a file
with `--commands`. Use `pause` to let current calls finish, `checkpoint`
to save progress and `resume` to continue. Neither `stop` nor `stop --now`
takes a checkpoint. The latter terminates hosts immediately.

Keep the console open. Closing it while paused stops the attempt and can
leave a hold without anyone to resume it. Another process can [watch](watch-a-run.md)
but cannot send commands to the run. Use [derive](restore-derive-rerun.md)
to change the experiment.

## From a program: `--jsonl`

With `--jsonl` the attempt writes its events to standard output as JSON lines, one
`awere.cli.event` document per line. A program drives a run through the child process: it
writes console commands to its standard input and reads the events from its standard output.

Read the [event stream](../../reference/cli/awere.md#console-commands-and-events)
until `ended`. Ignore unknown events and members. Answer a `held` event
with a command.

```python
import json
import subprocess

process = subprocess.Popen(
    ["awere", "run", "run-spec.json", "-e", "study", "--jsonl"],
    stdin=subprocess.PIPE,
    stdout=subprocess.PIPE,
    text=True,
)
for line in process.stdout:
    event = json.loads(line)
    if event["kind"] == "started":
        process.stdin.write("checkpoint\n")  # one console command per line
        process.stdin.flush()
    elif event["kind"] == "checkpoint_published":
        print("checkpoint", event["checkpoint"]["name"])
    elif event["kind"] == "held":
        process.stdin.write("stop\n")  # leave recovery to the operator
        process.stdin.flush()
    elif event["kind"] == "ended":
        print("ended", event["state"], event["run_id"])
process.stdin.close()
print("exit status", process.wait())
```

## Failures and holds

Use `strict` for a script that must never wait for a hold. Choose
`unattended` for a bounded wait, or leave a console attached so an operator
can fix the cause. See [presets and timeouts](../../reference/cli/awere.md#failure-presets).

Read the reason and suggested fix in the [hold](failures.md#holds).
In a `held` event, check `hold.resumable` before sending `resume`. A hold cannot be resumed if

- the failed component did not declare `deterministic = True`;
- the lock grants it unmediated external access;
- an external effect has an uncertain outcome, except on a route declared
  `side_effects: false`;
- a validity check failed, including a handshake declaration mismatch;
- a required snapshot is missing, unavailable or refused;
- catch-up lacks full messages or sufficient recording fidelity, fails or
  diverges from the journal;
- the mediator was lost or a network package failed to start;
- the hold expired or the attempt ended.

Check every failure if several components failed together. Stop the held
attempt before you [restore](restore-derive-rerun.md#restore-the-same-run-a-new-attempt).
A derive with installed packages can use an existing checkpoint while the
source is held. A derive that publishes a new package needs the source
attempt to end.

For a resumable hold, fix the cause first. An explicit `resume` can reissue
a failed call once, with `retry: none`, after automatic retries ran out, or when
a retry would have asked again for a request the call had already sent. After a capture failure it relaunches the component,
catches it up to its last commit and takes any pending scheduled checkpoint.

Specification — [S10 Run control](../../spec/S10-run-control.md)
