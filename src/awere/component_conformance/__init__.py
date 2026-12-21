"""The component conformance suite (spec S2 2.13 item 3).

Component authors run it on their component, and the examples run it in their tests.
It starts real hosts and drives them through the run controller and the host protocol,
so what it checks is what a run does:

| Check | What it shows |
|---|---|
| `declarations` | the `hello` restatement matches the manifest |
| `snapshot_round_trip` | capture, restore, capture: identical; and the identical continuation |
| `capture_every_boundary` | `capture` works between any two calls |
| `bound_invariance` | the same results when every call gets the smallest bound |
| `policy_invariance` | the same results under eager advance (`threshold`) |
| `non_causal_handles` | the same results with other environment, credentials, execution ids, input ids |
| `lookahead` | no output earlier than the declared lookahead |
| `obligations` | results obey the bound, stamps and timers of S2 2.5 |
| `determinism` | the journaled inputs give the journaled outputs on a fresh host |

A component alone has no inputs, so a check needs a scenario: a package with a scenario
that injects inputs (`check_package`), or a scenario that names a run spec with the
components wired together (`check_scenario_file`, or `check_scenario` for a scenario in
memory). The checks cover every instance of the run, or those named
in `subjects`. Determinism is declared in the scenario only.

    from awere.component_conformance import check_package

    report = check_package("my_world", scenario={"injections": [...], "end": "10"})
    assert report.ok, report.format()

From a shell: ``awere component check my_world`` (a package or a development directory
with a `conformance.json`) or ``awere component check scenario.json``. A scenario
that cannot be run raises `ScenarioFault`. The scenario file is described in
`scenario.py`.
"""

from __future__ import annotations

from awere.component_conformance.faults import ScenarioFault
from awere.component_conformance.report import (
    CHECKS,
    DESCRIPTIONS,
    CheckResult,
    ComponentReport,
)
from awere.component_conformance.scenario import (
    RunOptions,
    check_package,
    check_scenario,
    check_scenario_file,
)

__all__ = [
    "CHECKS",
    "DESCRIPTIONS",
    "CheckResult",
    "ComponentReport",
    "RunOptions",
    "ScenarioFault",
    "check_package",
    "check_scenario",
    "check_scenario_file",
]
