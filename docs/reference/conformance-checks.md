---
description: Select conformance checks and interpret the grade they give a component.
---

# Choose and interpret conformance checks

AWERE can check whether your program follows its rules. Choose the checks that exercise how your program will actually run.

## Choose and interpret conformance checks

| Check | What it shows |
|---|---|
| `run` | the scenario completes and its requests are sent and answered |
| `declarations` | the host's restatement at the handshake matches the manifest |
| `snapshot_round_trip` | capture, restore, capture again: the second capture is identical (always, with `snapshot: true`); the restored host also continues identically (`deterministic: true`, or `deterministic` in the scenario) |
| `capture_every_boundary` | capture works between any two calls; with `deterministic: true` (or `deterministic` in the scenario), the results with a capture after every call are those without captures: a capture has no side effects |
| `bound_invariance` | the same results when every call gets the smallest bound, skipped for runs with measured instances or routed instances |
| `policy_invariance` | the same results under eager advance, skipped for runs with measured instances |
| `non_causal_handles` | the same results with other environment, credentials, execution ids and input ids (`deterministic: true`); no capture holds such a handle (`snapshot: true`) |
| `lookahead` | no output earlier than the declared lookahead, skipped for zero lookahead |
| `obligations` | results obey the bound, stamps and timers |
| `determinism` | the journaled inputs give the journaled outputs on a fresh host, for a manifest or scenario that declares `deterministic: true` |

**Credentials.** `--credential NEED=ENV` supplies the value of `ENV` to
every credential ID granted under that need name. Other needs that share an ID
receive the same value. Grants are collected across all instances and dynamic
groups, regardless of `--subject`. Binding two needs that share an ID is refused.
The suite generates one synthetic value per remaining ID. See
[Plaintext grants](network-limits.md#plaintext-grants) for credential handling.

A component with `deterministic: false` still gets the snapshot checks: its restored host must
capture exactly what the original captured, and no capture may hold the scratch directory,
a workspace path or an execution id. Its outputs may legitimately differ
between runs, so they are not compared. If the component is deterministic on the scenario
(the same inputs give the same outputs, for example because it only waits and echoes), say
so in the scenario:

```json
{
  "format": "awere.conformance-scenario",
  "version": 1,
  "deterministic": true,
  "config": {},
  "injections": [],
  "end": "10"
}
```

Then the suite also checks that the next outputs of the restored host equal the original
host's, as it does for `deterministic: true`, runs the `determinism` check for this scenario,
and requires that a capture after every call changes no result. A scenario's claim applies
to that scenario. The manifest's `deterministic` covers every component configuration and
every isolation level, including `debug`. Replies received through AWERE routes are inputs,
including live provider replies. If any configuration can make a direct connection around
the routes, the component is nondeterministic. Whether routed replies were recorded belongs to
the computed `recorded_inputs` hypothesis for the run (see the [independent verifier](../spec/S7-persistence.md#79-reproducibility-layers)).

In Python, use `sdk.Scenario(..., deterministic=True)` for the scenario claim.
`report.deterministic` records the scenario's declaration. Inspect each subject's
entries in `report.results` to see which comparisons ran and passed.

A state that cannot be captured fails the checks that capture, naming the cause. In the Python
SDK this includes one list, dict or object reached from two places of the state (the SDK
refuses it at the first capture and names both places), so the conformance run finds it before a
research run does; only the round trip is asked for with `--check snapshot_round_trip`, and it
fails then.

A program checks a component the same way, as a child process:

```bash
awere component check DIR|SCENARIO --json         # the report: format awere.cli.conformance, "ok", "report"
awere component check SCENARIO --check run --subject world --work out/check --json
```

Exit 0 means no check failed. Checks may have been skipped. Exit 1 means a
check failed, and exit 2 means the target or scenario was refused. Command-line
usage errors exit 64. A refusal is the document `awere.cli.refusal` with the `code`, `why` and
`fix` from the [refusal table](conformance.md#when-the-scenario-is-refused).
There is no command for a bare run spec: conformance is defined by
scenarios. `--work DIR` keeps the experiment directories of the suite; without it each check
uses a temporary one. Package scenarios default to `debug`. Run-spec scenarios
use their spec's isolation. `--isolation LEVEL` overrides either. At `L2` the
component runs in a sandbox made from its image, while the requester and stub
stay outside. A containment failure such as `image_without_sandbox` fails the
`run` check with exit 1. Checks that need a snapshot are skipped for components
that disable snapshots. The other options are `--seed`, `--timeout`,
`--restore-points`, `--thorough`, `--credential NEED=ENV`, `--backend NAME`,
`--allow-environment-mismatch`, `--verbose` and `--list`
([command line](cli/awere.md)). There is no option that replaces a component's host:
each package declares its own.

- [Exercise requests and directed outputs](conformance-requests.md)
- [Write and run an SDK scenario](conformance-in-python.md)

Specification — [S2 §2.13](../spec/S2-component-model.md#213-sdks-and-conformance), [S3 Ports and compatibility](../spec/S3-ports-and-compatibility.md), [S5 §5.16](../spec/S5-host-protocol.md)

## Grades

| Grade | What it supports | What the author provides | What `awere component check` requires |
| --- | --- | --- | --- |
| **1 Recorded** | Run, read, export, verify and replay when the lock matches the plan and the record is exact. | Ports, schemas and handlers. Declare `snapshot: false` if a snapshot cannot carry everything the future depends on. | A valid manifest and schemas and a conformance report with `ok: true`. |
| **2 Continuable** | Everything in grade 1, plus restoring and deriving from a checkpoint. | Declare `snapshot: true`, capture all state that affects future calls, and rebuild transient clients and handle config changes at restore. | Grade 1 plus passing `snapshot_round_trip` and `capture_every_boundary`. |
| **3 Deterministic** | Everything in grade 2. Its runs can also claim re-execution and continuation when the run conditions hold. | Declare `deterministic: true` and `duration_source: "declared"`, keep seeds in config or state, and use routes. | Grade 2 plus those manifest declarations and passing `determinism` and `non_causal_handles`, including result comparison. |

Any failed check leaves the report's subjects without a grade. Skipped and
omitted checks cannot satisfy a grade requirement. The grade belongs to the
scenario report. Runs use the component's manifest declarations.

In Python the declarations are `restorable = True` (the default) and
`deterministic = True`. Capture state using `self.state`, `snapshot()` or
`snapshot_directories` as needed. `awere-sdk check` prints the grade from AWERE.

A grade-1 component with snapshots disabled can support replay. If it also declares
and meets the determinism requirements, re-execution is possible at L2 with recorded
inputs. Restore and derive of a checkpoint without the required capture are
refused with `snapshot_unavailable`. A class with `restorable = False` cannot
set snapshot directories or override `snapshot()` or `restore()`. The SDK
writes `snapshot: false` and its test driver refuses capture and restore checks
for that class. See State and restore.
