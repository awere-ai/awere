"""The contributor gate accepts the default environment and keeps scratch outside it."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def gate_environment(tmp_path: Path) -> tuple[Path, dict[str, str]]:
    checkout = tmp_path / "checkout"
    gate = checkout / "tools/check.sh"
    gate.parent.mkdir(parents=True)
    shutil.copy2(ROOT / "tools/check.sh", gate)
    (checkout / ".venv/lib/__pycache__").mkdir(parents=True)
    (checkout / "tests").mkdir()
    (checkout / "src/awere").mkdir(parents=True)
    (checkout / "packages/awere-sdk/src").mkdir(parents=True)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    uv = bin_dir / "uv"
    uv.write_text(
        "#!/bin/sh\n"
        'case " $* " in\n'
        '  *" python find "*) for value do :; done; printf "/mock/python-%s\\n" "$value"; exit 0 ;;\n'
        '  *" --check-recordings "*) exit "${RECORDINGS_STATUS:-0}" ;;\n'
        '  *"test_explorer.py::test_explorer_recording "*) echo "landing session selected"; exit 0 ;;\n'
        '  *"test_import_limits.py "*) printf "compatibility interpreter: %s\\n" "$UV_PYTHON"; exit 0 ;;\n'
        '  *" packages/awere-verify/tests "*) printf "verifier interpreter: %s\\n" "$UV_PYTHON"; exit 0 ;;\n'
        '  *" --lf "*)\n'
        '    [ -z "${RERUN_FAILURE:-}" ] || echo "FAILED tests/test_case.py::test_case"\n'
        '    exit "${RERUN_STATUS:-0}" ;;\n'
        '  *" -n "*)\n'
        '    case " $* " in *" --group docs "*) echo "docs group selected";; esac\n'
        '    if [ -n "${MISSING_GATE_TOOL:-}" ]; then\n'
        '      echo "SKIPPED [1] tests/test_case.py:1: gate dependency missing: test tool"; exit 0; fi\n'
        '    [ -z "${PARALLEL_FAILURE:-}" ] || echo "FAILED tests/test_case.py::test_case"\n'
        '    printf "suite interpreter: %s\\n" "$UV_PYTHON"\n'
        '    exit "${PARALLEL_STATUS:-0}" ;;\n'
        "esac\n"
        "exit 0\n"
    )
    uv.chmod(0o755)
    environment = os.environ.copy()
    environment["PATH"] = f"{bin_dir}:{os.environ['PATH']}"
    environment.pop("TMPDIR", None)
    environment["XDG_CACHE_HOME"] = str(tmp_path)
    environment["CHECK_PATHS"] = "tests"
    environment.pop("UV_PROJECT_ENVIRONMENT", None)
    environment.pop("PYTHON312_MIN", None)
    environment.pop("PYTHON_NEWEST", None)
    return gate, environment


def _run_gate(
    gate: Path, environment: dict[str, str], *arguments: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ("bash", "-u", str(gate), *arguments),
        cwd=gate.parents[1],
        env=environment,
        capture_output=True,
        text=True,
    )


def test_branch_gate_accepts_the_default_environment(
    tmp_path: Path, gate_environment: tuple[Path, dict[str, str]]
) -> None:
    gate, environment = gate_environment
    checkout = gate.parents[1]

    result = _run_gate(gate, environment, "branch", "--workers", "2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert f"(scratch {tmp_path}/chk." in result.stdout
    for version in ("3.12.3", "3.13", "3.14", "3.15"):
        assert f"compatibility interpreter: /mock/python-{version}\n" in result.stdout
    assert result.stdout.endswith("exit=0\n")
    assert result.stdout.count("docs group selected") == 1

    (checkout / "__pycache__").mkdir()
    result = _run_gate(gate, environment, "branch", "--workers", "2")
    assert result.returncode == 1, result.stdout + result.stderr
    assert "./__pycache__" in result.stdout
    (checkout / "__pycache__").rmdir()

    environment["TMPDIR"] = str(checkout)
    result = _run_gate(gate, environment, "branch", "--workers", "2")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "TMPDIR must be outside the checkout" in result.stderr


def test_release_gate_runs_both_suites_on_the_default_and_endpoints(
    gate_environment: tuple[Path, dict[str, str]],
) -> None:
    gate, environment = gate_environment
    environment.update(UV_PYTHON="3.12", CHECK_QUIET_LOAD="1000000")
    result = _run_gate(gate, environment, "release", "--workers", "2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("docs group selected") == 3
    for suite in ("suite", "verifier"):
        prefix = f"{suite} interpreter: "
        assert [
            line.removeprefix(prefix)
            for line in result.stdout.splitlines()
            if line.startswith(prefix)
        ] == ["3.12", "/mock/python-3.12.3", "/mock/python-3.15"]


def test_release_tests_include_the_docs_group(
    gate_environment: tuple[Path, dict[str, str]],
) -> None:
    gate, environment = gate_environment
    result = _run_gate(gate, environment, "step", "release-tests", "--workers", "2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("docs group selected") == 1


def test_stale_recordings_fail_the_release_checks(
    gate_environment: tuple[Path, dict[str, str]],
) -> None:
    gate, environment = gate_environment
    environment["RECORDINGS_STATUS"] = "1"
    for arguments in (("step", "release-tests"), ("release",)):
        result = _run_gate(gate, environment, *arguments, "--workers", "2")
        assert result.returncode == 1, result.stdout + result.stderr
        assert "recorded documentation versions" in result.stdout
        assert "suite interpreter" not in result.stdout


def test_docs_step_selects_the_landing_session_once(
    gate_environment: tuple[Path, dict[str, str]],
) -> None:
    gate, environment = gate_environment
    result = _run_gate(gate, environment, "step", "docs", "--workers", "2")
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.count("landing session selected") == 1


def test_help_and_layering_work_without_uv(
    gate_environment: tuple[Path, dict[str, str]],
) -> None:
    gate, environment = gate_environment
    (Path(environment["PATH"].split(":", 1)[0]) / "uv").unlink()
    result = _run_gate(gate, environment, "step", "layering", "--workers", "2")
    assert result.returncode == 0, result.stdout + result.stderr
    help_result = _run_gate(gate, environment, "--help")
    assert help_result.returncode == 0
    for setting in (
        "--workers",
        "--python-min",
        "--python-newest",
        "CHECK_PATHS",
        "CHECK_QUIET_WAIT",
        "UV_PROJECT_ENVIRONMENT",
    ):
        assert setting in help_result.stdout


@pytest.mark.parametrize("status", [2, 3, 4, 5])
def test_incomplete_parallel_run_does_not_rerun(
    gate_environment: tuple[Path, dict[str, str]], status: int
) -> None:
    gate, environment = gate_environment
    environment["PARALLEL_STATUS"] = str(status)
    result = _run_gate(gate, environment, "step", "unit", "--workers", "2")
    assert result.returncode == status, result.stdout + result.stderr
    assert f"pytest status {status}: not a test failure); no rerun" in result.stdout
    assert f"FAILED ({status})" in result.stdout
    assert result.stdout.endswith(f"exit={status}\n")
    assert result.stderr == ""


@pytest.mark.parametrize("status", [2, 3, 4, 5])
def test_incomplete_serial_rerun_keeps_the_tier_failed(
    gate_environment: tuple[Path, dict[str, str]], status: int
) -> None:
    gate, environment = gate_environment
    environment.update(
        PARALLEL_STATUS="1", PARALLEL_FAILURE="1", RERUN_STATUS=str(status)
    )
    result = _run_gate(gate, environment, "branch", "--workers", "2")
    assert result.returncode == 1, result.stdout + result.stderr
    assert f"serial rerun did not complete (pytest status {status})" in result.stdout
    assert "LOAD-SENSITIVE" not in result.stdout
    assert result.stdout.endswith("exit=1\n")
    assert result.stderr == ""


@pytest.mark.parametrize(
    ("parallel_failure_reported", "rerun_status", "note", "exit_status"),
    [
        (True, 0, "LOAD-SENSITIVE", 0),
        (False, 0, "parallel run failed without a test failure", 1),
        (True, 1, "failed serially too (status 1)", 1),
    ],
)
def test_parallel_test_failure_reruns_serially(
    gate_environment: tuple[Path, dict[str, str]],
    parallel_failure_reported: bool,
    rerun_status: int,
    note: str,
    exit_status: int,
) -> None:
    gate, environment = gate_environment
    environment.update(PARALLEL_STATUS="1", RERUN_STATUS=str(rerun_status))
    if parallel_failure_reported:
        environment["PARALLEL_FAILURE"] = "1"
    if rerun_status:
        environment["RERUN_FAILURE"] = "1"
    result = _run_gate(gate, environment, "branch", "--workers", "2")
    assert result.returncode == exit_status, result.stdout + result.stderr
    assert "rerunning the failures once, serially" in result.stdout
    assert note in result.stdout
    assert result.stdout.endswith(f"exit={exit_status}\n")
    assert result.stderr == ""


def test_gate_rejects_a_skip_for_a_required_tool(
    gate_environment: tuple[Path, dict[str, str]],
) -> None:
    gate, environment = gate_environment
    environment["MISSING_GATE_TOOL"] = "1"
    result = _run_gate(gate, environment, "step", "unit", "--workers", "2")
    assert result.returncode == 2, result.stdout + result.stderr
    assert "required gate dependency was unavailable" in result.stdout
