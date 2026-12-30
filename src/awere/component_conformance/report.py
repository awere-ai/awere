"""Results of the component conformance checks (spec S2 2.13 item 3)."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal

from awere.base.canonical import JsonValue

if TYPE_CHECKING:
    from awere.base.lock.manifest import Manifest

PASS, FAIL, SKIP = "pass", "fail", "skip"

CHECKS = (
    "declarations",
    "run",
    "snapshot_round_trip",
    "capture_every_boundary",
    "bound_invariance",
    "policy_invariance",
    "non_causal_handles",
    "lookahead",
    "obligations",
    "determinism",
)
"""The checks in the order they appear in the report. `run` and `obligations` are
the baseline: the run completes, and no instance breaks the obligations of S2 2.5."""

DESCRIPTIONS = {
    "declarations": "the `hello` restatement matches the manifest (S5 5.6)",
    "run": "the run completes with the component in it",
    "snapshot_round_trip": "capture, restore, capture again: identical; and the identical "
    "continuation for a component or scenario declared deterministic (S2 2.7, 2.13)",
    "capture_every_boundary": "`capture` succeeds between any two calls, and changes "
    "no later result (S2 2.7)",
    "bound_invariance": "identical results under another bound for every call (S4 4.14)",
    "policy_invariance": "identical results under `never` and `threshold` (S4 4.13)",
    "non_causal_handles": "identical results with other environment, credentials, "
    "execution ids and input ids, and no such handle in a capture (S4 4.14)",
    "lookahead": "no output earlier than the declared lookahead allows (S2 2.5 R2)",
    "obligations": "results obey the bound, the stamps and the timers (S2 2.5, S4 4.5.5)",
    "determinism": "re-executing the journaled inputs reproduces the outputs, for a "
    "component or scenario declared deterministic (S2 2.3, 2.13)",
}

NEXT_STEPS = {
    "fix_failed_checks": "for 1 Recorded: fix the failed checks",
    "snapshot_off": "for 2 Continuable: put everything the future depends on in the"
    ' snapshot, set "snapshot": true in the manifest and pass the snapshot checks',
    "snapshot_untested": "for 2 Continuable: exercise capture and restore and rerun"
    " the snapshot checks",
    "duration_not_declared": 'for 3 Deterministic: use "duration_source": "declared"'
    " in the manifest and pass the determinism checks",
    "not_deterministic": 'for 3 Deterministic: declare "deterministic": true in the'
    " manifest and pass the determinism check",
    "determinism_untested": "for 3 Deterministic: pass determinism and non_causal_handles",
    "rerun_after_changes": "to keep 3 Deterministic: rerun check after component changes",
}


@dataclass(frozen=True)
class CheckResult:
    check: str
    subject: str | None
    status: str
    message: str = ""

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "check": self.check,
            "subject": self.subject,
            "status": self.status,
            "message": self.message,
        }


@dataclass(frozen=True)
class ComponentGrade:
    """The grade, incomplete checks by reason, and guidance for one subject."""

    number: Literal[1, 2, 3] | None
    next_step_code: str | None = None
    note: str = ""
    untested_label: str = ""
    untested: Mapping[str, list[str]] = field(default_factory=dict)

    @property
    def name(self) -> str:
        return ("none", "Recorded", "Continuable", "Deterministic")[self.number or 0]

    @property
    def next_step(self) -> str:
        return (
            NEXT_STEPS[self.next_step_code] if self.next_step_code is not None else ""
        )

    @property
    def summary(self) -> str:
        label = self.name if self.number is None else f"{self.number} {self.name}"
        if self.note:
            label += f" ({self.note})"
        if self.untested:
            reasons = "; ".join(
                f"{', '.join(checks)} ({why})" for why, checks in self.untested.items()
            )
            label += f" ({self.untested_label}: {reasons})"
        return label

    def to_json(self) -> dict[str, JsonValue]:
        document: dict[str, JsonValue] = {
            "name": self.name,
            "untested": [
                {"checks": list(checks), "reason": reason}
                for reason, checks in self.untested.items()
            ],
            "summary": self.summary,
            "next_step": self.next_step,
        }
        if self.number is not None:
            document["number"] = self.number
        if self.next_step_code is not None:
            document["next_step_code"] = self.next_step_code
        return document


NO_GRADE = ComponentGrade(None, "fix_failed_checks", note="conformance failed")
SNAPSHOT_CHECKS = ("snapshot_round_trip", "capture_every_boundary")
DETERMINISM_CHECKS = ("determinism", "non_causal_handles")


def _untested(
    results: list[CheckResult], checks: tuple[str, ...]
) -> dict[str, list[str]]:
    reasons: dict[str, list[str]] = {}
    for check in checks:
        found = [result for result in results if result.check == check]
        if not found:
            reasons.setdefault("no result", []).append(check)
        for result in found:
            if result.status != PASS:
                names = reasons.setdefault(result.message or result.status, [])
                if check not in names:
                    names.append(check)
    return reasons


def grade_subject(manifest: Manifest, results: list[CheckResult]) -> ComponentGrade:
    """Grade a subject of a successful report using its applicable results."""
    declared_duration = manifest.duration_source == "declared"
    if not manifest.snapshot:
        note = ""
        untested = {}
        if manifest.deterministic:
            note = (
                "deterministic, no snapshots: re-execution is possible in a sandbox (L2)"
                " with recorded inputs; restore and derive are refused"
            )
            untested = _untested(results, DETERMINISM_CHECKS)
        return ComponentGrade(
            1,
            "snapshot_off",
            note=note,
            untested_label="determinism checks not completed",
            untested=untested,
        )

    if untested := _untested(results, SNAPSHOT_CHECKS):
        if manifest.deterministic and declared_duration:
            untested = _untested(results, SNAPSHOT_CHECKS + DETERMINISM_CHECKS)
        return ComponentGrade(
            1,
            "snapshot_untested",
            untested_label="2 and 3 not tested",
            untested=untested,
        )

    if not declared_duration:
        return ComponentGrade(2, "duration_not_declared")
    if not manifest.deterministic:
        return ComponentGrade(2, "not_deterministic")
    if untested := _untested(results, DETERMINISM_CHECKS):
        return ComponentGrade(
            2,
            "determinism_untested",
            untested_label="3 not tested",
            untested=untested,
        )
    return ComponentGrade(3, "rerun_after_changes")


@dataclass
class Exercise:
    """Counts from the baseline journal and its capture replay."""

    calls: int
    inputs: dict[str, int]
    outputs: dict[str, int]
    requests: int
    boundaries: int = 0
    unchanged: bool = False

    def lines(self, name: str) -> list[str]:
        def counts(ports: dict[str, int]) -> str:
            return (
                ", ".join(f"{port}={count}" for port, count in ports.items()) or "none"
            )

        lines = [
            f"scenario [{name}]: {self.calls} calls, inputs ({counts(self.inputs)}), "
            f"outputs ({counts(self.outputs)}), {self.requests} requests, "
            f"{self.boundaries} capture boundaries"
        ]
        for port, count in self.inputs.items():
            if count == 0:
                lines.append(f"note [{name}]: input port {port} received no input")
        if not any(self.outputs.values()):
            lines.append(f"note [{name}]: the scenario produced no output")
        if self.unchanged:
            lines.append(f"note [{name}]: the captured state never changed")
        return lines


@dataclass
class ComponentReport:
    """What the checks found, per check and component instance."""

    subjects: tuple[str, ...]
    results: list[CheckResult] = field(default_factory=list)
    runs: dict[str, str] = field(default_factory=dict)
    """How each run of the suite ended (`succeeded`, `stopped`, ...)."""
    deterministic: bool = False
    """Whether the run was checked as deterministic (the scenario's `deterministic:
    true`, and nothing else): the restored host's next outputs must equal the
    original's also for a component with `deterministic: false`."""
    grades: dict[str, ComponentGrade] = field(default_factory=dict)

    exercise: dict[str, Exercise] = field(default_factory=dict)

    def add(
        self, check: str, subject: str | None, status: str, message: str = ""
    ) -> None:
        self.results.append(CheckResult(check, subject, status, message))

    def of(self, check: str, subject: str | None = None) -> list[CheckResult]:
        return [
            r
            for r in self.results
            if r.check == check and (subject is None or r.subject == subject)
        ]

    def status(self, check: str, subject: str) -> str:
        """The status of one check for one instance (`fail` if any result fails)."""
        found = [
            r.status
            for r in self.results
            if r.check == check and r.subject in (subject, None)
        ]
        if FAIL in found:
            return FAIL
        if PASS in found:
            return PASS
        return SKIP

    @property
    def failed(self) -> list[CheckResult]:
        return [r for r in self.results if r.status == FAIL]

    @property
    def ok(self) -> bool:
        return not self.failed

    def to_json(self) -> dict[str, JsonValue]:
        return {
            "format": "awere.component-conformance-report",
            "version": 1,
            "ok": self.ok,
            "deterministic": self.deterministic,
            "subjects": list(self.subjects),
            "runs": dict(self.runs),
            "results": [r.to_json() for r in self.results],
            "grades": {name: grade.to_json() for name, grade in self.grades.items()},
        }

    def format(
        self, *, verbose: bool = False, status_text: Callable[[str], str] = str
    ) -> str:
        lines = []
        for result in self.results:
            if result.status == PASS and not verbose:
                continue
            who = f" [{result.subject}]" if result.subject else ""
            status = result.status.upper()
            note = f": {result.message}" if result.message else ""
            lines.append(
                f"{status_text(status)}{' ' * (5 - len(status))}{result.check}{who}{note}"
            )
        counts = {
            s: sum(1 for r in self.results if r.status == s) for s in (PASS, FAIL, SKIP)
        }
        checked = (
            "checked as deterministic"
            if self.deterministic
            else status_text("not checked") + " as deterministic"
        )
        lines.append(
            f"{len(self.results)} checks of {', '.join(self.subjects)} ({checked}): "
            f"{counts[PASS]} passed, {counts[FAIL]} failed, {counts[SKIP]} skipped"
            + ("" if self.ok else " -- NOT CONFORMANT")
        )
        for name, exercise in self.exercise.items():
            lines.extend(exercise.lines(name))
        for name, grade in self.grades.items():
            who = f" [{name}]" if len(self.grades) > 1 else ""
            lines.append(f"grade{who}: {grade.summary}")
            if next_step := grade.next_step:
                lines.append(next_step)
        return "\n".join(lines)
