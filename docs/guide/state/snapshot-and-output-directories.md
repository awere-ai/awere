# Capture snapshot and output directories

Declare directories that must survive a restart and collect results after the run.

## Snapshot directories

A directory at a fixed place is declared, and needs nothing in the state:

```python
class Agent(sdk.Component[Config, State]):
    snapshot_directories = ("workspace", "agent-home")
```

Keep declared directories separate from other captured paths.
See the [path rules](../../reference/sdk-state.md#declared-directories).

Stop background writers before capture. A concurrent change can hold
the run with `capture_torn`. A write that preserves the file size and
timestamps may go undetected. Restore recreates the checkpoint tree before the host starts.
A directory absent at the checkpoint stays absent.

Check the [entry types, limits and restore rules](../../reference/sdk-state.md#declared-directories).
In tests, access absolute mounts through `self.entry.path` so the driver can
use a private copy.

## Output directories

Write results to a declared output directory. AWERE collects its tree
when the instance ends. Read the collected files after the run. The working tree has no live mount on your machine.

```python
class Writer(sdk.Component[Config, State]):
    output_directories = ("results",)
```

Output directories follow the same [path rules](../../reference/sdk-state.md#declared-directories).
Components can declare them with `restorable = False`.

For restorable components, checkpoints also preserve output directories.
AWERE collects final trees on completion, removal or host failure when it
can read them. Check `awere read summary` for each attempt. A refused output
tree gives a notice and leaves the run state unchanged.

Export to a new file after the run with
`awere export directory RUN INSTANCE PATH --out FILE.tar`.
Check the JSON report for omitted links, FIFOs and sockets.

Specification — [S2 Component model](../../spec/S2-component-model.md), [S7 §7.11](../../spec/S7-persistence.md), [S9 Containment](../../spec/S9-containment.md)
