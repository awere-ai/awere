"""SDK grades and the layers that the verifier claims for their recorded runs."""

from __future__ import annotations

import json
import shlex
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any, cast

import pytest
from awere_sdk.runs import ConformanceComponent

from tests.support.adoption import adoption_image, adoption_project
from tests.support.processes import captured_command
from tests.support.run_recordings import ROUTE
from tests.support.sandbox_image import needs_bubblewrap

AWERE = shlex.join((sys.executable, "-m", "awere"))
CASES = [
    ("Recorded", "1 Recorded", (True, False, False)),
    ("Continuable", "2 Continuable", (True, False, False)),
    ("Deterministic", "3 Deterministic", (True, True, True)),
    (
        "Snapshotless",
        "1 Recorded (deterministic, no snapshots: re-execution is possible in a sandbox"
        " (L2) with recorded inputs; restore and derive are refused)",
        (True, True, False),
    ),
    (
        "Network",
        "1 Recorded (2 and 3 not tested: snapshot_round_trip, capture_every_boundary, "
        "determinism, non_causal_handles (no result))",
        (True, True, True),
    ),
]


def _cli(project: Path, module: str, *args: str) -> subprocess.CompletedProcess[str]:
    return captured_command(
        [sys.executable, "-B", "-m", module, *args],
        cwd=project,
        timeout=90,
    )


def _ok(project: Path, *args: str, module: str = "awere") -> str:
    result = _cli(project, module, *args)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    return adoption_project(tmp_path_factory.mktemp("grades") / "project")


@pytest.fixture(scope="module")
def l2_project(project: Path) -> Path:
    root = shutil.copytree(project, project.parent / "l2")
    adoption_image(root, project.parent / "images")
    return root


@pytest.fixture(scope="module")
def packed_project(project: Path, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("grade-release") / "packed"
    _ok(
        project,
        "pack",
        "--out",
        str(out),
        "--awere",
        AWERE,
        module="awere_sdk._authoring.cli",
    )
    return out


def _sdk_check(project: Path, component: str, grade: str, *options: str) -> str:
    text = _ok(
        project,
        "check",
        f"adoption.counter:{component}",
        "--timeout",
        "15",
        *options,
        "--awere",
        AWERE,
        module="awere_sdk._authoring.cli",
    )
    assert [line for line in text.splitlines() if line.startswith("grade:")] == [
        f"grade: {grade}"
    ]
    return text


@pytest.mark.parametrize(
    ("component", "grade", "_layers"), CASES[:-1], ids=[c[0] for c in CASES[:-1]]
)
def test_both_commands_report_the_same_grade(
    project, packed_project, component, grade, _layers
):
    sdk = _sdk_check(project, component, grade)
    awere = _ok(
        project,
        "component",
        "check",
        str(packed_project / "components" / component.lower()),
        "--schemas",
        str(packed_project),
    )
    assert f"grade: {grade}" in awere.splitlines()
    digest_line = next(
        line for line in awere.splitlines() if line.startswith("package digest: ")
    )
    assert digest_line.replace("digest: ", "digest ", 1) in sdk.splitlines()
    if component in ("Recorded", "Snapshotless"):
        assert 'set "snapshot": true in the manifest' in awere
        assert "set restorable = True" in sdk
    elif component == "Continuable":
        assert 'declare "deterministic": true in the manifest' in awere
        assert "declare deterministic = True" in sdk


def test_a_run_spec_gets_one_grade_per_subject(packed_project: Path) -> None:
    root = packed_project.parent
    components = ("recorded", "deterministic")
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {
            name: {"path": f"packed/components/{name}"} for name in components
        },
        "instances": {name: {"component": name, "config": {}} for name in components},
        "options": {"isolation": "debug", "end": {"logical_end": "3"}},
    }
    (root / "spec.json").write_text(json.dumps(spec))
    (root / "scenario.json").write_text(
        json.dumps(
            {
                "format": "awere.conformance-scenario",
                "version": 1,
                "run_spec": "spec.json",
            }
        )
    )
    args = ("component", "check", "scenario.json", "--schemas", str(packed_project))
    text = _ok(root, *args)
    assert "grade [recorded]: 1 Recorded" in text.splitlines()
    assert "grade [deterministic]: 3 Deterministic" in text.splitlines()

    report = ConformanceComponent.decode(
        _ok(root, *args, "--check", "run", "--json").encode()
    ).report
    assert set(report.grades) == set(components)
    assert report.grades["recorded"].number == 1
    assert report.grades["recorded"].next_step_code == "snapshot_off"
    assert report.grades["recorded"].untested == ()
    deterministic = report.grades["deterministic"]
    assert deterministic.number == 1
    assert deterministic.next_step_code == "snapshot_untested"
    (untested,) = deterministic.untested
    assert untested.checks == (
        "snapshot_round_trip",
        "capture_every_boundary",
        "determinism",
        "non_causal_handles",
    )
    assert untested.reason == "no result"


@pytest.fixture(scope="module")
def installed(l2_project: Path) -> dict[str, str]:
    _ok(l2_project, "pack", "--awere", AWERE, module="awere_sdk._authoring.cli")
    _ok(l2_project, "init")
    release = json.loads(_ok(l2_project, "install", "build", "--json"))
    packages = {item["name"]: item["digest"] for item in release["components"]}
    return packages


@needs_bubblewrap
@pytest.mark.parametrize(
    ("component", "_grade", "layers"), CASES, ids=[c[0] for c in CASES]
)
def test_l2_replayed_export_claims_the_expected_layers(
    l2_project, installed, monkeypatch, component, _grade, layers
):
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(l2_project.parent / "images"))
    name = component.lower()
    packages = installed
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"counter": {"digest": packages[name]}},
        "instances": {
            "subject": {
                "component": "counter",
                "config": {"fetch": True},
                "network": [ROUTE],
                "launch": {"launcher": "local"},
            }
        },
        "connections": [],
        "network": {
            "routes": {
                ROUTE: {
                    "scheme": "http",
                    "duration_source": {"kind": "declared", "duration": "0"},
                }
            }
        },
        "options": {
            "isolation": "L2",
            "end": {"logical_end": "3"},
            "checkpoints": ["1"],
        },
    }
    from copy import deepcopy

    from tests.support.network_servers import Destination

    source: dict[str, Any] = deepcopy(spec)
    server = Destination(lambda request: (200, [], b""))
    try:
        route = source["network"]["routes"][ROUTE]
        route.update(
            target="real",
            timeout="5",
            limits={"requests": 2, "bytes": "none"},
            side_effects=False,
            pin={"address": "127.0.0.1", "port": server.port},
        )
        path = l2_project / f"{name}-source.json"
        path.write_text(json.dumps(source))
        recorded = json.loads(
            _ok(
                l2_project,
                "run",
                path.name,
                "--name",
                f"{name}-source",
                "--seed",
                "1",
                "--json",
            )
        )
    finally:
        server.close()
    path = l2_project / f"{name}.json"
    route = cast(dict[str, Any], spec["network"]["routes"][ROUTE])
    route["target"] = {"recording": {"run": recorded["run_id"]}}
    path.write_text(json.dumps(spec))
    _ok(l2_project, "run", path.name, "--name", name, "--seed", "1")
    output = f"{name}.awere-run"
    _ok(l2_project, "export", "run", name, "-o", output)
    verified = json.loads(_ok(l2_project, output, "--json", module="awere_verify"))
    assert verified["verdict"] == "valid"
    assert (
        tuple(
            verified["layers"][key]["claimable"]
            for key in ("replay", "reexecution", "continuation")
        )
        == layers
    )
    hypotheses = {item["id"]: item for item in verified["hypotheses"]}
    assert hypotheses["recorded_inputs"]["evidence"] == [
        "2 settlement(s), all recorded"
    ]
    if component in ("Recorded", "Snapshotless"):
        assert hypotheses["complete_snapshots"]["status"] == "fails"
        for command in ("restore", "derive"):
            refused = _cli(l2_project, "awere", command, name, "cp-1-1")
            assert (
                refused.returncode == 2 and "snapshot_unavailable" in refused.stderr
            ), refused.stdout + refused.stderr
