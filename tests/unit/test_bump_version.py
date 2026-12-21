"""The release tool updates the three distributions in lockstep."""

import os
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

from tools.bump_version import check_recordings

ROOT = Path(__file__).resolve().parents[2]
PROJECT_FILES = (
    "pyproject.toml",
    "packages/awere-sdk/pyproject.toml",
    "packages/awere-verify/pyproject.toml",
)
VERSION_FILES = (
    *PROJECT_FILES,
    "src/awere/version.py",
    "packages/awere-sdk/src/awere_sdk/_version.py",
    "packages/awere-verify/src/awere_verify/__init__.py",
)
EXAMPLE_FILES = (
    *sorted(
        str(path.relative_to(ROOT))
        for path in (
            ROOT / "packages/awere-sdk/src/awere_sdk/_authoring/examples"
        ).glob("*/pyproject.toml")
    ),
)


def test_recording_check_reports_every_stale_version(tmp_path: Path) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nversion = "0.9.0rc1"\n')
    transcript = tmp_path / "docs/_snippets/out/0-version.txt"
    transcript.parent.mkdir(parents=True)
    transcript.write_text("awere 0.9.0.dev0\n")
    summary = transcript.with_name("1-summary.txt")
    summary.write_text("run meeting-setup: succeeded\n  AWERE version: 0.9.0.dev0\n")
    assets = tmp_path / "docs/assets/explorer"
    assets.mkdir(parents=True)
    for example in ("chess", "meeting", "warehouse"):
        (assets / f"{example}.json").write_text('{"awere_version": "0.9.0.dev0"}')
    with pytest.raises(ValueError) as error:
        check_recordings(tmp_path)
    assert all(
        name in str(error.value)
        for name in (
            "0-version.txt",
            "1-summary.txt",
            "chess.json",
            "meeting.json",
            "warehouse.json",
        )
    )
    transcript.write_text("awere 0.9.0rc1\n")
    summary.write_text("run meeting-setup: succeeded\n  AWERE version: 0.9.0rc1\n")
    for path in assets.iterdir():
        path.write_text('{"awere_version": "0.9.0rc1"}')
    check_recordings(tmp_path)


def test_shipped_examples_pin_the_release_version() -> None:
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    assert EXAMPLE_FILES
    for name in EXAMPLE_FILES:
        document = tomllib.loads((ROOT / name).read_text())
        dependencies = document["project"]["dependencies"]
        assert dependencies.count(f"awere-sdk=={version}") == 1, name
        for group in (
            dependencies,
            *document["project"].get("optional-dependencies", {}).values(),
            *document.get("dependency-groups", {}).values(),
        ):
            for requirement in group:
                # Dependency groups can also include another group by name.
                if isinstance(requirement, str):
                    package = re.split(r"[^a-zA-Z0-9._-]", requirement, maxsplit=1)[0]
                    if package in {"awere", "awere-sdk", "awere-verify"}:
                        assert requirement == f"{package}=={version}", name


def test_bump_updates_the_release_versions_example_pins_and_lock(
    tmp_path: Path,
) -> None:
    script = "tools/bump_version.py"
    for name in (*VERSION_FILES, *EXAMPLE_FILES, script):
        target = tmp_path / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(ROOT / name, target)
    # uv lock resolves every Python split. Use a workspace with only local packages
    # so the real release commands run even with an empty resolver cache.
    for name in PROJECT_FILES:
        path = tmp_path / name
        project = tomllib.loads(path.read_text())["project"]
        path.write_text(
            "[project]\n"
            f'name = "{project["name"]}"\n'
            f'version = "{project["version"]}"\n'
            f'requires-python = "{project["requires-python"]}"\n'
        )
    with (tmp_path / "pyproject.toml").open("a") as project_file:
        project_file.write('\n[tool.uv.workspace]\nmembers = ["packages/*"]\n')
    originals = {
        name: (tmp_path / name).read_text() for name in (*VERSION_FILES, *EXAMPLE_FILES)
    }
    version = tomllib.loads(originals["pyproject.toml"])["project"]["version"]
    release = "9.8.7rc1"
    environment = os.environ.copy()
    environment["UV_OFFLINE"] = "1"
    environment["UV_CACHE_DIR"] = str(tmp_path / "uv-cache")
    environment["UV_PYTHON"] = sys.executable
    environment.pop("UV_PROJECT_ENVIRONMENT", None)
    subprocess.run(("uv", "lock"), cwd=tmp_path, env=environment, check=True)
    lock_path = tmp_path / "uv.lock"
    original_lock = lock_path.read_bytes()

    def bump(value: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            (sys.executable, str(tmp_path / script), value),
            cwd=tmp_path.parent,
            env=environment,
            capture_output=True,
            text=True,
        )

    invalid = bump("not-a-version")
    assert invalid.returncode != 0
    assert "version" in invalid.stderr.casefold()
    for name, original in originals.items():
        assert (tmp_path / name).read_text() == original
    assert lock_path.read_bytes() == original_lock

    result = bump(release)
    assert result.returncode == 0, result.stdout + result.stderr
    for name in VERSION_FILES:
        assert (tmp_path / name).read_text() == originals[name].replace(
            f'= "{version}"', f'= "{release}"', 1
        )
    for name in EXAMPLE_FILES:
        expected = originals[name].replace(
            f'"awere-sdk=={version}"', f'"awere-sdk=={release}"', 1
        )
        expected = expected.replace(
            f'"awere-verify=={version}"', f'"awere-verify=={release}"'
        )
        if f"awere=={version}" in originals[name]:
            expected = expected.replace(f'"awere=={version}"', f'"awere=={release}"', 1)
            assert (
                f"awere=={release}"
                in tomllib.loads(expected)["dependency-groups"]["dev"]
            )
        expected = expected.replace(
            f'"awere-verify=={version}"', f'"awere-verify=={release}"'
        )
        assert (tmp_path / name).read_text() == expected
    lock = tomllib.loads(lock_path.read_text())
    assert {
        item["name"]: item["version"]
        for item in lock["package"]
        if item["name"] in {"awere", "awere-sdk", "awere-verify"}
    } == dict.fromkeys(("awere", "awere-sdk", "awere-verify"), release)
