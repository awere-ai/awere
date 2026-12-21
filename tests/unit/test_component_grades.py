"""Grades use the component manifest and the results of the scenario (S2 2.13)."""

from __future__ import annotations

import pytest
from awere_sdk._authoring.build import _NEXT_STEPS as SDK_NEXT_STEPS

from awere.base.lock.manifest import HostDecl, Manifest, ProtocolDecl
from awere.base.schema.compat import SchemaRef
from awere.component_conformance.report import (
    DETERMINISM_CHECKS,
    NEXT_STEPS,
    NO_GRADE,
    SNAPSHOT_CHECKS,
    CheckResult,
    ComponentGrade,
    grade_subject,
)


def manifest(
    *, snapshot: bool, deterministic: bool, duration: str = "declared"
) -> Manifest:
    return Manifest(
        entry="component",
        ports=(),
        config_schema=SchemaRef.parse("test.config", "1.0"),
        protocol=ProtocolDecl({1: (0, 0)}),
        host=HostDecl(("host",)),
        snapshot=snapshot,
        deterministic=deterministic,
        duration_source=duration,
    )


@pytest.mark.parametrize(
    ("snapshot", "deterministic", "duration", "number", "name", "code", "next_step"),
    [
        (False, False, "declared", 1, "Recorded", "snapshot_off", '"snapshot": true'),
        (False, True, "declared", 1, "Recorded", "snapshot_off", '"snapshot": true'),
        (
            True,
            False,
            "declared",
            2,
            "Continuable",
            "not_deterministic",
            '"deterministic": true',
        ),
        (
            True,
            True,
            "measured",
            2,
            "Continuable",
            "duration_not_declared",
            '"duration_source": "declared"',
        ),
        (
            True,
            True,
            "declared",
            3,
            "Deterministic",
            "rerun_after_changes",
            "rerun check",
        ),
    ],
)
def test_grade_requires_manifest_declarations_and_passing_checks(
    snapshot, deterministic, duration, number, name, code, next_step
):
    results = [
        CheckResult(check, "subject", "pass")
        for check in SNAPSHOT_CHECKS + DETERMINISM_CHECKS
    ]
    grade = grade_subject(
        manifest(snapshot=snapshot, deterministic=deterministic, duration=duration),
        results,
    )
    assert (grade.number, grade.name) == (number, name)
    assert grade.to_json()["next_step_code"] == code
    assert next_step in grade.next_step
    assert not grade.untested
    assert ("deterministic, no snapshots" in grade.summary) == (
        deterministic and not snapshot
    )


def test_skipped_and_omitted_checks_are_grouped_by_reason():
    reason = "the scenario uses the network"
    results = [
        CheckResult(check, "subject", "skip", reason)
        for check in (*SNAPSHOT_CHECKS, "non_causal_handles")
    ]
    grade = grade_subject(manifest(snapshot=True, deterministic=True), results)
    assert grade.number == 1
    assert grade.to_json()["next_step_code"] == "snapshot_untested"
    assert grade.to_json()["untested"] == [
        {"checks": [*SNAPSHOT_CHECKS, "non_causal_handles"], "reason": reason},
        {"checks": ["determinism"], "reason": "no result"},
    ]
    assert grade.summary == (
        "1 Recorded (2 and 3 not tested: snapshot_round_trip, capture_every_boundary, "
        "non_causal_handles (the scenario uses the network); determinism (no result))"
    )


def test_an_omitted_determinism_check_caps_the_grade():
    results = [
        CheckResult(check, "subject", "pass")
        for check in (*SNAPSHOT_CHECKS, "determinism")
    ]
    grade = grade_subject(manifest(snapshot=True, deterministic=True), results)
    assert grade.to_json()["next_step_code"] == "determinism_untested"
    assert (
        grade.summary == "2 Continuable (3 not tested: non_causal_handles (no result))"
    )


def test_snapshotless_determinism_reports_only_its_incomplete_determinism_checks():
    grade = grade_subject(manifest(snapshot=False, deterministic=True), [])
    assert grade.number == 1
    assert grade.to_json()["untested"] == [
        {"checks": list(DETERMINISM_CHECKS), "reason": "no result"}
    ]
    assert "determinism checks not completed" in grade.summary
    assert "with recorded inputs" in grade.summary


def test_next_step_codes_cover_failed_checks_and_omit_absent_advice() -> None:
    assert NO_GRADE.to_json()["next_step_code"] == "fix_failed_checks"
    grade = ComponentGrade(3).to_json()
    assert "next_step_code" not in grade
    assert grade["next_step"] == ""


def test_every_next_step_code_has_an_sdk_sentence() -> None:
    assert NEXT_STEPS.keys() == SDK_NEXT_STEPS.keys()
    assert all(SDK_NEXT_STEPS.values())
