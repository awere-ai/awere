"""Directed delivery and protocol version refusal through the SDK run layer."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from release_support import scratch_with_release

from awere_sdk import runs, testing

pytestmark = pytest.mark.integration

PROJECT = Path(__file__).resolve().parent / "projects" / "directed"
ENTRIES = (
    "directed.components:Hub",
    "directed.components:Agent",
    "directed.components:Log",
)
LAUNCH = {"launcher": "local"}
SPEC: dict[str, Any] = {
    "format": "awere.run-spec",
    "version": 1,
    "components": {
        name: {"path": f"build/components/{name}"} for name in ("hub", "agent", "log")
    },
    "instances": {
        "hub": {"component": "hub", "config": {}, "launch": LAUNCH},
        "log": {"component": "log", "config": {}, "launch": LAUNCH},
        "tap": {"component": "log", "config": {}, "launch": LAUNCH},
    },
    "connections": [
        {"from": "hub.report", "to": "log.note"},
        {"from": "hub.report", "to": "tap.note"},
    ],
    "dynamic_instances": [
        {
            "id": "agents",
            "component": "agent",
            "launch": LAUNCH,
            "connections": [
                {"from": "hub.observation", "to": "instance.observation"},
                {"from": "instance.action", "to": "hub.action"},
                {"from": "instance.action", "to": "log.note"},
            ],
            "max_instances": 4,
            "managers": ["hub"],
        }
    ],
    "options": {
        "isolation": "debug",
        "end": {"logical_end": "8"},
        "checkpoints": ["3"],
    },
}


def check(project: Path, entry: str) -> subprocess.CompletedProcess[str]:
    """`awere-sdk check ENTRY`, with this interpreter's `awere`."""
    awere = str(Path(sys.executable).with_name("awere"))
    return subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "awere_sdk._authoring.cli",
            "check",
            entry,
            "--awere",
            awere,
        ],
        cwd=project,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )


class Study:
    def __init__(self, root: Path) -> None:
        self.base = root / "project"
        packed = testing.pack(PROJECT, *ENTRIES, out=self.base / "build")
        (self.base / "run-spec.json").write_text(json.dumps(SPEC))
        self.packed = packed
        self.experiment = scratch_with_release(root, packed)


@pytest.fixture(scope="module")
def study(tmp_path_factory: pytest.TempPathFactory) -> Study:
    return Study(tmp_path_factory.mktemp("directed-real"))


@pytest.fixture(scope="module")
def first(study: Study) -> runs.RunResult:
    return study.experiment.run(SPEC, base=study.base, seed=3, name="first")


def inputs(experiment: runs.Experiment, run: runs.RunResult) -> dict[str, list[str]]:
    """The texts that each instance received, in the order of the trajectory."""
    found: dict[str, list[str]] = {}
    for line in experiment.read_trajectory(run, batches=True, lineage=True):
        if line.part == "batches":
            record: Any = line.record
            for item in record["inputs"]:
                if isinstance(item["value"], dict) and "text" in item["value"]:
                    found.setdefault(record["component"], []).append(
                        item["value"]["text"]
                    )
    return found


def outputs(experiment: runs.Experiment, run: runs.RunResult) -> list[Any]:
    return [
        line.record
        for line in experiment.read_trajectory(run, lineage=True)
        if line.part == "outputs"
    ]


def test_each_dynamic_instance_gets_its_own_observation(
    study: Study, first: runs.RunResult
) -> None:
    assert first.state == "succeeded" and first.failures == {}
    seen = inputs(study.experiment, first)
    one, two = "agents-1", "agents-2"
    assert seen[one] == [f"hello {one} {step}" for step in (2, 3, 4, 5)]
    assert seen[two] == [f"hello {two} {step}" for step in (2, 3, 4, 5)]
    assert seen["log"].count("kept") == 1
    assert len(seen["hub"]) == 8
    # The tap of the port sees what is addressed to it, which here is nothing.
    assert "tap" not in seen
    directed = [o for o in outputs(study.experiment, first) if "receiver" in o]
    assert {o["receiver"] for o in directed} >= {one, two, "hub", "log"}


def test_restore_and_derive_continue_with_a_kept_directed_step(
    study: Study, first: runs.RunResult
) -> None:
    experiment = study.experiment
    name = experiment.read_checkpoints(first).checkpoints[0].name
    restored = experiment.rerun(first, name="again")
    assert restored.state == "succeeded"
    assert inputs(experiment, restored) == inputs(experiment, first)
    derived = experiment.derive(first, name, name="derived")
    assert derived.state == "succeeded"
    assert inputs(experiment, derived) == inputs(experiment, first)
    change = {"kind": "set_config", "instance": "hub", "config": {"greeting": "hi"}}
    changed = experiment.derive(
        first, name, changes=[change], base=study.base, name="changed"
    )
    assert changed.state == "succeeded"
    seen = inputs(experiment, changed)
    assert seen["log"].count("kept") == 1
    assert "hi agents-1 4" in seen["agents-1"]


def test_a_manifest_constrained_to_protocol_1_0_runs_alongside_other_hosts(
    study: Study, tmp_path: Path
) -> None:
    """A manifest can constrain one host to wire minor 0 in a mixed-minor run."""
    base = tmp_path / "project"
    shutil.copytree(study.base, base)
    path = base / "build" / "components" / "log" / "manifest.json"
    manifest = json.loads(path.read_text())
    manifest["protocol"] = {
        "versions": {"1": {"minor_min": 0, "minor_max": 0}},
        "features": ["wake_on"],
    }
    path.write_text(json.dumps(manifest))
    result = study.experiment.run(SPEC, base=base, seed=3, name="mixed")
    assert result.state == "succeeded" and result.failures == {}
    assert inputs(study.experiment, result)["log"].count("kept") == 1


def test_check_passes_with_receivers_and_fails_without(tmp_path: Path) -> None:
    project = tmp_path / "directed"
    shutil.copytree(PROJECT, project, ignore=shutil.ignore_patterns("build"))
    checked = check(project, "directed.components:Hub")
    assert checked.returncode == 0, checked.stdout + checked.stderr
    assert checked.stdout.splitlines()[-1] == "ok"
    scenarios = project / "conformance.py"
    scenarios.write_text(
        scenarios.read_text().replace('        receivers=("log",),\n', "")
    )
    checked = check(project, "directed.components:Hub")
    assert checked.returncode != 0
    assert "output_receiver_unknown" in checked.stdout + checked.stderr


def test_a_component_without_directed_outputs_passes_with_no_receivers(
    tmp_path: Path,
) -> None:
    project = tmp_path / "directed"
    shutil.copytree(PROJECT, project, ignore=shutil.ignore_patterns("build"))
    checked = check(project, "directed.components:Agent")
    assert checked.returncode == 0, checked.stdout + checked.stderr


def test_a_run_spec_scenario_needs_no_receivers(study: Study, tmp_path: Path) -> None:
    (study.base / "conformance-run.json").write_text(
        json.dumps(
            {
                "format": "awere.conformance-scenario",
                "version": 1,
                "run_spec": "run-spec.json",
                "deterministic": False,
            }
        )
    )
    awere = str(Path(sys.executable).with_name("awere"))
    checked = subprocess.run(
        [
            awere,
            "component",
            "check",
            str(study.base / "conformance-run.json"),
            "--experiment",
            str(study.experiment.path),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr
