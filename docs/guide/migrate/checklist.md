# The migration checklist

Turn an existing agent experiment into AWERE components and keep enough of its
original inputs and outputs to check that the port behaves the same way.

## Choose a strategy

Restructure when you own the harness and need to branch a run or
re-execute it deterministically. Split the harness into components. Put helpers
such as tool executors behind their own ports. Rewrite the control flow
around messages and logical time. In a turn-based study, for example,
a simulator can send an observation and advance the turn when an agent replies.
When each component can snapshot its state, you can restore a checkpoint and
derive several arms from it. Controlling randomness, timing and external inputs
also puts the deterministic [adoption grade](../components/grades.md) within reach.

Vendor and wrap when you need fidelity to a certified or third-party
harness. Keep its files byte for byte under `vendor/` and record their
checksums in a manifest. Write new components that import the harness and
handle orchestration, grading and evidence. This usually reaches grade 1
(Recorded). To restore or derive, the snapshots must also capture everything
in the wrapped code that can affect the next step.

For either strategy, choose a [component template](templates.md) that fits
the interaction. Keep run specs and analysis scripts in the experiment that
uses the packed components. Preserve the order of the evidence so you can run the
original analysis on both versions and compare the results.

## Run the experiment again

Prefer to port the components and run the experiment again. A component
with a clear request and reply boundary may also accept earlier replies.
For example, a model agent can match each prompt to a saved answer.
Describe such a run as a reconstruction and record how you matched replies.

A pinned [loopback route](../sandbox/loopback-routes.md) keeps its address
and port through derive and rerun. On another machine the same pin reaches
that machine’s service.

## Migration steps

| Area | Ask of the existing code | Move it to AWERE | Grade |
| --- | --- | --- | --- |
| Units | Which parts decide, and which serve tools, models, executions or grading? | Give each part that owns state, policy or a trust boundary its own component. See [A component in full](../components/component.md). | 1 |
| State | Where does memory live? Check globals, files, object attributes and databases. | Use `self.state` and `snapshot_directories` for state, and `output_directories` for results. Rebuild transient clients. Declare `restorable = False` when the snapshot cannot capture future-relevant state. | 2 |
| Randomness | What seeds each random or sampling operation? | Store the seeds in config or state so the run can reuse them. | 3 |
| External calls | Which handlers call HTTP, models or services? | Use [routes and credentials](../sandbox/routes-and-credentials.md). Use recorded replies for re-execution. | 3 |
| Processes | What creates subprocesses or runs untrusted code? | Use blocking subprocess calls in the component's own sandbox. Asyncio loop subprocesses are refused. Give untrusted code a separate L2 component because isolation applies to the component. | 1, 3 |
| Turns and time | Where are the loop ticks, sleeps, deadlines and retry waits? | Use timers, `after=`, `lookahead` and declared durations. Keep retries in the handler within its watchdog. See [Time in components](../time/time.md). | 3 |
| Branching | How does each experimental arm fork? | Take a checkpoint and derive with `inject`, `set_config` or `rebind`. Send requests to change a queue or file to the component that owns it. | 2 |
| Inputs | Which paths point to data or transcripts? | [Install data](../projects/install.md#experimenter-data) under a name and declare bound data entries. Host-path bindings fail `no_side_doors`. | 1 |
| Outputs | Which logs and files do the analyses read? | Emit the original records in order through `ctx.evidence` and use output directories for files. If needed, adapt a [run export](../reproducibility/export-and-import.md#export) to reconstruct the original layout. | 1 |
| Equivalence | Which outputs would tell you the port changed behavior? | Freeze a representative legacy transcript and use a scripted component to reproduce its inputs. Once a matching AWERE run exists, use its recording and compare the analysis outputs. | — |

[Component model](../../spec/S2-component-model.md)
