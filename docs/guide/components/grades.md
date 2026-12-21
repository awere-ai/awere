# Component grades

Use the grades to decide what a component needs so its
runs can be replayed, continued from a checkpoint or re-executed.

## What a check tells you

A component declares what it can do, for example that it can be restored or that it is
deterministic. AWERE relies on these declarations when it restores, derives or re-executes.
The check runs the component in a test scenario and looks for a declaration it does not keep.

| You are | Use the check to |
|---|---|
| The author | Find lost state or hidden randomness before you publish, and again after each change. |
| Someone who wants to use the component | Repeat the check on the package you received instead of trusting a grade you were told. The check runs the component's code, so use a sandbox for code you do not trust. |

A passed check shows that the component kept its declarations in that scenario. It does not show that:

- it keeps them for other inputs: write a scenario that covers the behavior you rely on;
- its answers are correct: that is for your own tests;
- its code is safe to run: that is what a [sandbox](../sandbox/containment.md) is for;
- a particular run can be reproduced: that depends on every component in the run and on how it was run.

## Choose a grade

**1 Recorded** needs ports, schemas and handlers. Set `restorable = False`
if a snapshot would omit information needed later. The record stays readable.
Restoring a checkpoint requires the captures.

**2 Continuable** also requires you to capture every value that affects future
calls, rebuild clients in `restore` and handle changed settings there.

**3 Deterministic** also requires `deterministic = True` and declared durations.
Keep seeds in configuration or state and route external calls through AWERE.

See the [requirements for each grade](../../reference/conformance-checks.md#grades).

## Check network behavior offline

Pack the component and write a standalone scenario that names its package and
gives a `network` list of exchanges. The suite serves the exchanges in order
and fails the scenario on a mismatch. SDK projects generate `conformance.json`
from `conformance.py`, and `sdk.Scenario` has no `network` argument. For flexible
replies, use a run-spec scenario with a simulated service.
See [Conformance scenarios](../../reference/conformance-scenarios.md).

## Read the grade line

`awere component check` prints the highest grade supported by passing checks
for each subject, followed by the next step. Use `--json` to read the grades and
the reasons for incomplete checks from the report. A skipped or omitted check
cannot satisfy a grade requirement. A failed conformance report earns no grade.
`awere-sdk check` prints the same grade with next steps for Python authors.

Run the SDK check on your component's import path and class. These examples use
four variants of a counter. Substitute your own `MODULE:CLASS`.

```console
--8<-- "docs/_sessions/migrate/grades.txt:recorded"
```

```console
--8<-- "docs/_sessions/migrate/grades.txt:continuable"
```

```console
--8<-- "docs/_sessions/migrate/grades.txt:deterministic"
```

```console
--8<-- "docs/_sessions/migrate/grades.txt:snapshotless"
```

## What the verifier checks

A grade applies to one component in a scenario. To [verify a run](../reproducibility/verify.md),
check the [hypotheses for each layer](../../reference/guarantees-and-status.md#reproducibility-hypotheses)
across all instances, including dynamic members. A record can contradict
an author’s declarations but cannot establish their truth.

[Specification · Reproducibility layers](../../spec/S7-persistence.md#79-reproducibility-layers)
