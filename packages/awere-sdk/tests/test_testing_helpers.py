"""`awere_sdk.testing.pack`, `scratch_experiment` and `assert_succeeded`, against the
real `awere` (one experiment for the module)."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest
from release_support import scratch_with_release

from awere_sdk import runs, testing
from awere_sdk._authoring import build
from awere_sdk._refusal import Refused

pytestmark = pytest.mark.integration

EXAMPLE = (
    Path(__file__).resolve().parents[1] / "src/awere_sdk/_authoring/examples/turn-based"
)
ENTRIES = ("turn_based.world:TurnBasedWorld", "turn_based.agent:TurnBasedAgent")


@pytest.fixture(scope="module")
def project(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """The example with an agent that fails at its first observation."""
    root = tmp_path_factory.mktemp("helpers") / "turn-based"
    shutil.copytree(
        EXAMPLE, root, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    agent = root / "src" / "turn_based" / "agent.py"
    text = agent.read_text()
    marker = "        self.state.count += 1\n"
    assert marker in text
    agent.write_text(
        text.replace(
            marker, marker + '        raise RuntimeError("deliberate failure")\n'
        )
    )
    return root


@pytest.fixture(scope="module")
def packed(project: Path, tmp_path_factory: pytest.TempPathFactory) -> testing.Packed:
    return testing.pack(project, *ENTRIES, out=tmp_path_factory.mktemp("out") / "build")


@pytest.fixture(scope="module")
def experiment(
    packed: testing.Packed, tmp_path_factory: pytest.TempPathFactory
) -> runs.Experiment:
    return scratch_with_release(tmp_path_factory.mktemp("exp"), packed)


def test_pack_returns_the_packages(packed: testing.Packed) -> None:
    assert sorted(packed.components) == ["turn-based-agent", "turn-based-world"]
    assert packed.schemas is not None and packed.schemas.name == "schemas"
    for package in packed.packages():
        assert package.is_dir()
    assert packed.packages() == [packed.schemas.parent]
    assert (packed.schemas.parent / "awere-release.json").is_file()
    assert (packed.components["turn-based-agent"] / "manifest.json").is_file()


def test_pack_is_memoized_and_made_again_when_the_packages_are_gone(
    project: Path,
    packed: testing.Packed,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[object] = []
    real = build.pack

    def counting(*arguments: object, **options: object):  # type: ignore[no-untyped-def]
        calls.append(arguments[1])
        return real(*arguments, **options)  # type: ignore[arg-type]

    monkeypatch.setattr(build, "pack", counting)
    out = packed.schemas.parent if packed.schemas else tmp_path
    assert testing.pack(project, *ENTRIES, out=out) is packed
    assert calls == []
    other = tmp_path / "elsewhere"
    second = testing.pack(project, *ENTRIES, out=other)
    assert second is not packed and len(calls) == 1
    assert testing.pack(project, *ENTRIES, out=other) is second and len(calls) == 1
    shutil.rmtree(other)
    third = testing.pack(project, *ENTRIES, out=other)
    assert len(calls) == 2 and all(p.exists() for p in third.packages())


def test_pack_defaults_to_the_projects_build_directory(tmp_path: Path) -> None:
    project = tmp_path / "turn-based"
    shutil.copytree(
        EXAMPLE, project, ignore=shutil.ignore_patterns("build", "__pycache__")
    )
    done = testing.pack(project, ENTRIES[0])
    assert (
        done.components["turn-based-world"]
        == project / "build" / "components" / "turn-based-world"
    )


def test_pack_without_entries_packs_the_projects_components(
    project: Path, tmp_path: Path
) -> None:
    """As `awere-sdk pack` does: the `components` list of `[tool.awere-sdk]`."""
    done = testing.pack(project, out=tmp_path / "build")
    assert sorted(done.components) == [
        "turn-based-agent",
        "turn-based-task-agent",
        "turn-based-world",
    ]


def test_pack_refusals_are_the_sdks(project: Path, tmp_path: Path) -> None:
    with pytest.raises(Refused) as caught:
        testing.pack(project, "turn_based.world:NoSuchClass", out=tmp_path / "b")
    assert caught.value.refusal.code
    with pytest.raises(Refused) as unfound:
        testing.pack(project, ENTRIES[0], out=tmp_path / "c", awere=["/no/such/awere"])
    assert unfound.value.refusal.code == "awere_not_found"


def test_scratch_experiment_installs_the_packages_in_order(
    experiment: runs.Experiment, packed: testing.Packed
) -> None:
    assert experiment.path.name == "experiment"
    assert {s.id for s in experiment.list_schemas().schemas} == {
        "turn-based.action",
        "turn-based.config",
        "turn-based.observation",
    }


def test_scratch_experiment_takes_paths_too(
    packed: testing.Packed, tmp_path: Path
) -> None:
    component = packed.components["turn-based-agent"]
    exp = testing.scratch_experiment(tmp_path, install=[component])
    assert not exp.install(component).added


def test_assert_succeeded_lists_a_real_failure(
    experiment: runs.Experiment, packed: testing.Packed
) -> None:
    spec = json.loads((EXAMPLE / "run-spec.json").read_text())
    spec["components"] = {
        "agent": {"path": str(packed.components["turn-based-agent"])},
        "world": {"path": str(packed.components["turn-based-world"])},
    }
    result = experiment.run(spec)
    assert result.state == "failed"
    with pytest.raises(AssertionError) as caught:
        testing.assert_succeeded(result)
    text = str(caught.value)
    assert f"run {result.run_id} failed, not succeeded" in text
    assert "failure of agent: component_error" in text
    assert "deliberate failure" in text
    assert "found by" in text and "message:" in text
    assert "  hold: failure: " in text


def result_of(state: str, **members: object) -> runs.RunResult:
    return runs.RunResult.decode(
        json.dumps(
            {
                "format": "awere.cli.run",
                "version": 1,
                "run_id": "r",
                "state": state,
                "lock_digest": "sha256:" + "0" * 64,
                "failures": {},
                "logs": {},
                "counts": {"batches": 0, "outputs": 0, "evidence": 0},
                "notices": [],
                **members,
            }
        ).encode()
    )


def test_assert_succeeded_says_what_each_failure_is() -> None:
    testing.assert_succeeded(result_of("succeeded"))
    failed = result_of(
        "failed",
        failures={
            "a": {
                "class": "launch_failure",
                "finder": "launcher",
                "message": "no host",
                "code": "host_not_started",
                "call": {"kind": "initialize"},
                "component_diagnosis": {"why": "disk"},
            },
            "b": {"class": "host_lost", "finder": "framework", "message": "gone"},
        },
        logs={"b": {"exit_status": 3, "stderr_tail": ["x", "last words"]}},
    )
    with pytest.raises(AssertionError) as caught:
        testing.assert_succeeded(failed)
    lines = str(caught.value).splitlines()
    assert lines[0] == "run r failed, not succeeded"
    assert "  failure of a: launch_failure (found by launcher) in initialize" in lines
    assert "    code: host_not_started" in lines
    assert "    diagnosis: {'why': 'disk'}" in lines
    assert "  failure of b: host_lost (found by framework)" in lines
    assert "  host log of b (exit 3), last lines of stderr:" in lines
    assert "    | last words" in lines
    stopped = result_of("stopped")
    with pytest.raises(AssertionError, match="stopped, not succeeded"):
        testing.assert_succeeded(stopped)


def test_pack_rechecks_command_cache_and_release(project, tmp_path):
    out = tmp_path / "out"
    first = testing.pack(project, *ENTRIES, out=out)
    with pytest.raises(Refused, match="awere_not_found"):
        testing.pack(project, *ENTRIES, out=out, awere="missing-awere-command")
    second = testing.pack(project, *ENTRIES, out=out, cache=tmp_path / "other")
    assert second is not first
    from awere_sdk._authoring.framework import find_awere
    from awere_sdk._authoring.project import find_project

    build.pack(
        find_project(project, "packing"),
        list(ENTRIES),
        out,
        find_awere(None, "packing"),
        tmp_path / "other",
        gzip=True,
        release_version="2.0.0",
    )
    assert (
        testing.pack(project, *ENTRIES, out=out, cache=tmp_path / "other") is not second
    )
