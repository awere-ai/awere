---
description: Choose between in-process tests and conformance checks to validate an AWERE component.
---

# Testing

A component can be tested in three ways, from fast and narrow to slow and real:

| | Runs in | Shows |
|---|---|---|
| **Test driver** | Your test process | Your handlers do what you intended |
| **Component check** | AWERE, with the packaged component | The component keeps AWERE’s rules |
| **Test run** | AWERE, with the real partners | The parts work together |

Use the driver for the logic of a component and the check before you release it.
Neither replaces the other: the check knows nothing about the purpose of your
component, and the driver is a simplified model of AWERE.

## The test driver

`awere_sdk.testing.Driver` runs one Python component inside the test. You inject
messages, advance logical time and look at outputs, evidence and state. Values are
checked against their schemas as in a run.

The driver has no connections, no sandbox and no other components. It can capture
the component and continue from the copy. With `check_restore=True` it does this
after every batch and compares the result with an uninterrupted component, which
finds forgotten state early.

## The component check

**Conformance** means that a component keeps the rules on which checkpoints,
recovery and parallel execution depend. The suite starts the packaged component
as a run would and plays a **scenario**: a configuration, messages at given times,
and an end. It then changes something that should not matter and compares:

| Change | Expected |
|---|---|
| Capture the state, restore it and capture again | The same snapshot |
| Capture after every call | Every capture succeeds, and the results are the same |
| Divide the work into shorter calls | The same results |
| Use other directories, credentials and execution ids | The same results, and none of these values in a snapshot |
| Repeat the recorded inputs | The same outputs |

It also checks that the running program agrees with its manifest and that outputs
respect the declared [lookahead](../time/index.md#scheduling).

Some comparisons make sense only for a deterministic component. They run if the
component declares `deterministic`, or if the scenario states that the component
is deterministic in this case. Otherwise they are skipped and the report says so.
Read the skipped checks as well as the failed ones.

Hosts written without the Python SDK have a
[protocol check](../../reference/conformance.md#hosts) of their own.

## What passing means

A passed check holds for the tested scenario. It is evidence and no proof: state
that the scenario never uses can be missing from a snapshot without being noticed.
Choose a scenario that reaches the memory, files and timers of the component, and
that runs long enough for a restore to matter.

Package scenarios default to `debug`. Run-spec scenarios use their
`options.isolation`. Use `--isolation` to override either. L2 checks that
the component can run with its image and declared mounts.

The check replaces credentials by random values unless you supply one explicitly.
Test code that uses the network with recorded exchanges in the scenario, or in the
driver with a [function that plays the network](test-routed-code.md).

## Grades

`awere-sdk check` summarizes the result as a grade:

| Grade | The component | Its runs can be |
|---|---|---|
| 1 Recorded | Passes the checks that apply to it | Replayed |
| 2 Continuable | Also saves and restores its state | Restored and derived |
| 3 Deterministic | Meets grade 2, declares determinism and declared durations, and passes `determinism` and `non_causal_handles` | Executed again with the same result, if the run allows it |

Replies that arrive through AWERE’s routes count as inputs. An agent that uses a
live model can therefore declare determinism if it always does the same with the
same replies. Declare it only if that holds for every configuration. An honest
grade 2 is worth more than a claim that a later run contradicts.

A grade describes a component alone. Whether a particular run supports
re-execution also depends on its
[other conditions](../reproducibility/index.md#hypotheses).

## Related ideas

The suite does not know the right output of your component. It checks that related
executions agree, which is the idea of
[metamorphic testing](https://en.wikipedia.org/wiki/Metamorphic_testing).

## See also

- [Test a component](test-a-component.md): the driver.
- [Conformance checks](../../reference/conformance-checks.md),
  [Scenarios](../../reference/conformance-scenarios.md) and
  [Scenarios in Python](../../reference/conformance-in-python.md): options and
  formats.
- [Component grades](../components/grades.md): the requirements of each grade.
- [Test a component through AWERE](integration-fixtures.md): fixtures for whole runs.
- [Test a credentialed route offline](offline-route-fixture.md) and [Type-check component code](type-check-a-component.md).
- [S2 §2.13](../../spec/S2-component-model.md#213-sdks-and-conformance): the exact
  checks.
