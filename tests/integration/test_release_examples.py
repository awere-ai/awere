"""Subprocess, clean-copy, and build-object release-readiness tests."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import tarfile
import tomllib
import zipfile
from collections.abc import Mapping
from pathlib import Path
from typing import Self

import pytest

from awere.evidence import EvidenceKind, open_evidence
from awere.export.construction import create_run_export
from awere.export.protection import ExportProtection
from awere.values.recording import WeakerSettingWarning
from docs._tools.sessions import locked_wheel_venv
from examples.__main__ import (
    DRAFT_SPECS,
    EXAMPLES,
    SDK_SOURCE,
    example_source,
    pack_tree,
)
from tests.support.run_fixture import real_run

PROJECT_ROOT = Path(__file__).parents[2]
_UV_EXECUTABLE_ENV = "AWERE_UV_EXECUTABLE"


def _resolve_uv_executable(
    environment: Mapping[str, str] | None = None,
) -> str:
    values = os.environ if environment is None else environment
    explicit = values.get(_UV_EXECUTABLE_ENV)
    candidate = explicit if explicit is not None else "uv"
    resolved = shutil.which(candidate, path=values.get("PATH"))
    if resolved is None:
        source = f"${_UV_EXECUTABLE_ENV}" if explicit is not None else "PATH"
        raise RuntimeError(
            f"uv executable from {source} is unavailable; "
            f"set {_UV_EXECUTABLE_ENV} to an executable uv path"
        )
    return resolved


def _install_release_wheels(venv: Path, *wheels: Path) -> dict[str, str]:
    environment = os.environ.copy()
    environment.pop("PYTHONPATH", None)
    environment["UV_OFFLINE"] = "1"
    uv = _resolve_uv_executable(environment)
    locked_wheel_venv(venv, environment, uv=uv)
    subprocess.run(
        (uv, "pip", "install", "--python", venv / "bin/python", *wheels),
        env=environment,
        check=True,
        timeout=120,
    )
    environment["PATH"] = str(venv / "bin") + os.pathsep + environment["PATH"]
    return environment


def test_uv_executable_resolution_supports_path_override_and_clear_failure(
    tmp_path: Path,
) -> None:
    executable = tmp_path / "uv"
    executable.write_text("#!/bin/sh\nexit 0\n")
    executable.chmod(0o700)

    assert _resolve_uv_executable({"PATH": str(tmp_path)}) == str(executable)
    assert _resolve_uv_executable(
        {"PATH": "", _UV_EXECUTABLE_ENV: str(executable)}
    ) == str(executable)
    with pytest.raises(RuntimeError, match="set AWERE_UV_EXECUTABLE"):
        _resolve_uv_executable({"PATH": ""})


@pytest.fixture(scope="module")
def release_distributions(tmp_path_factory: pytest.TempPathFactory) -> Path:
    output = tmp_path_factory.mktemp("release-distributions")
    completed = subprocess.run(
        (
            _resolve_uv_executable(),
            "build",
            "--python",
            sys.executable,
            "--out-dir",
            str(output),
        ),
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    sdk_source = PROJECT_ROOT / "packages/awere-sdk"
    sdk_copy = tmp_path_factory.mktemp("sdk-build") / "awere-sdk"
    shutil.copytree(
        sdk_source,
        sdk_copy,
        ignore=shutil.ignore_patterns("build", ".venv", "*.egg-info", "__pycache__"),
    )
    project = sdk_copy / SDK_SOURCE.relative_to(sdk_source) / "turn-based"
    for directory in ("build", ".venv", "turn_based.egg-info"):
        artifact = project / directory / "local-output"
        artifact.parent.mkdir()
        artifact.touch()
    package_build = subprocess.run(
        (
            _resolve_uv_executable(),
            "build",
            "--python",
            sys.executable,
            str(sdk_copy),
            "--out-dir",
            str(output),
        ),
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert package_build.returncode == 0, package_build.stderr
    verifier_build = subprocess.run(
        (
            _resolve_uv_executable(),
            "build",
            "--python",
            sys.executable,
            "--package",
            "awere-verify",
            "--out-dir",
            str(output),
        ),
        cwd=PROJECT_ROOT,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert verifier_build.returncode == 0, verifier_build.stderr
    return output


class _PaxTarInfo(tarfile.TarInfo):
    @classmethod
    def frombuf(cls, buf: bytes | bytearray, encoding: str, errors: str) -> Self:
        member = super().frombuf(buf, encoding, errors)
        assert buf[257:265] != tarfile.GNU_MAGIC and member.type not in (
            tarfile.GNUTYPE_LONGNAME,
            tarfile.GNUTYPE_LONGLINK,
            tarfile.GNUTYPE_SPARSE,
        ), f"{member.name} has a GNU tar header"
        return member


def test_source_distributions_use_pax(release_distributions: Path) -> None:
    for distribution in ("awere", "awere_sdk", "awere_verify"):
        source = next(release_distributions.glob(f"{distribution}-*.tar.gz"))
        with tarfile.open(source, tarinfo=_PaxTarInfo) as archive:
            assert archive.getmembers()


def test_dependency_cooldown_is_recorded_in_project_and_lock() -> None:
    project = tomllib.loads((PROJECT_ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((PROJECT_ROOT / "uv.lock").read_text())
    assert project["tool"]["uv"]["exclude-newer"] == "30 days"
    assert lock["options"]["exclude-newer-span"] == "P30D"
    dependabot = (PROJECT_ROOT / ".github/dependabot.yml").read_text()
    for entry in dependabot.split("  - package-ecosystem: ")[1:]:
        assert "\n    cooldown:\n      default-days: 30\n" in entry


def test_source_and_wheel_build_contain_declared_release_resources(
    tmp_path: Path,
    release_distributions: Path,
) -> None:
    output = release_distributions
    wheel = next(output.glob("awere-*.whl"))
    source = next(output.glob("awere-*.tar.gz"))
    sdk_wheel = next(output.glob("awere_sdk-*.whl"))

    for distribution in ("awere", "awere_sdk", "awere_verify"):
        with zipfile.ZipFile(next(output.glob(f"{distribution}-*.whl"))) as archive:
            metadata_name = next(
                name
                for name in archive.namelist()
                if name.endswith(".dist-info/METADATA")
            )
            metadata = archive.read(metadata_name).decode()
            assert "License-Expression: Apache-2.0\n" in metadata
            for filename in ("LICENSE", "NOTICE"):
                assert f"License-File: {filename}\n" in metadata
                archive_name = metadata_name.replace("METADATA", f"licenses/{filename}")
                assert (
                    archive.read(archive_name) == (PROJECT_ROOT / filename).read_bytes()
                )

    with zipfile.ZipFile(wheel) as archive:
        names = archive.namelist()
        assert "awere/py.typed" in names
        assert "awere/evidence.py" in names
        assert {
            "awere/cli/__init__.py",
            "awere/launch/local.py",
            "awere/runs/__init__.py",
            "awere/experiment/directory.py",
        } <= set(names)
        assert not any(value.startswith("awere_sdk/") for value in names)
        assert not any("examples" in Path(value).parts for value in names)
        metadata_name = next(value for value in names if value.endswith("METADATA"))
        metadata = archive.read(metadata_name).decode()
        assert "Requires-Dist: awere-sdk" not in metadata  # no SDK dependency
        assert "Provides-Extra: chess" not in metadata
        assert "python-chess" not in metadata
        entry_name = next(
            value for value in names if value.endswith("entry_points.txt")
        )
        assert "awere = awere.cli:main" in archive.read(entry_name).decode()
    with tarfile.open(source) as archive:
        files = {Path(member.name).parts[1] for member in archive if member.isfile()}
        # uv_build may retain the project file when it rewrites workspace settings.
        if "pyproject.toml.orig" in files:
            original = archive.extractfile(
                f"{source.name.removesuffix('.tar.gz')}/pyproject.toml.orig"
            )
            assert original is not None
            with original:
                assert original.read() == (PROJECT_ROOT / "pyproject.toml").read_bytes()
            files.remove("pyproject.toml.orig")
        assert files == {
            "CHANGELOG.md",
            "LICENSE",
            "NOTICE",
            "PKG-INFO",
            "README.md",
            "pyproject.toml",
            "src",
        }

    with tarfile.open(next(output.glob("awere_verify-*.tar.gz"))) as archive:
        names = {Path(member.name).parts[1:] for member in archive if member.isfile()}
        assert {("README.md",), ("LICENSE",), ("NOTICE",)} <= names
        assert {
            ("tests", path.name)
            for path in (PROJECT_ROOT / "packages/awere-verify/tests").glob("*.py")
        } <= names

    with zipfile.ZipFile(sdk_wheel) as archive:
        names = archive.namelist()
        assert {
            "awere_sdk/__init__.py",
            "awere_sdk/py.typed",
            "awere_sdk/host.py",
            "awere_sdk/_schemas/declarations.py",
            "awere_sdk/_protocol/codec.py",
        } <= set(names)
        assert not any(value.startswith("awere/") for value in names)
        prefix = "awere_sdk/_authoring/examples/"
        assert {
            name.removeprefix(prefix).split("/")[0]
            for name in names
            if name.startswith(prefix) and name.endswith("/pyproject.toml")
        } == {*EXAMPLES, "model-bot"}
        assert {
            f"{prefix}{name}/{DRAFT_SPECS.get(name, 'run-spec.json')}"
            for name in EXAMPLES
        } <= set(names)
        assert {
            f"{prefix}model-bot/drafts/model-live.json",
            f"{prefix}model-bot/drafts/model-recorded.json",
            f"{prefix}model-bot/src/model_bot/bot.py",
            f"{prefix}model-bot/tests/test_bot.py",
            "awere_sdk/_authoring/templates/turn-based/world.py.tmpl",
        } <= set(names)
        assert not any(name.endswith("/local-output") for name in names)
        metadata_name = next(value for value in names if value.endswith("METADATA"))
        assert "Requires-Dist" not in archive.read(metadata_name).decode()
        assert f"{prefix}model-bot/model-live.awere-run" in names
    with tarfile.open(next(output.glob("awere_sdk-*.tar.gz"))) as archive:
        assert not any(name.endswith("/local-output") for name in archive.getnames())

    venv = tmp_path / "venv"
    environment = _install_release_wheels(venv, wheel, sdk_wheel)
    awere = venv / "bin/awere"
    # The installed command runs an example with real host processes.
    experiment = tmp_path / "experiment"
    (experiment / ".awere").mkdir(parents=True)  # a freshly cloned descriptor
    (experiment / ".awere" / "experiment.json").write_text(
        '{"format": "awere.experiment", "version": 1}'
    )
    # The SDK packs the example's components and schemas into a release beside its spec.
    packed = pack_tree(example_source("turn-based"), tmp_path / "packed")
    imported = subprocess.run(
        (
            awere,
            "install",
            str(packed / "build"),
            "-e",
            str(experiment),
            "--json",
        ),
        cwd=PROJECT_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert imported.returncode == 0, imported.stdout + imported.stderr
    release = json.loads(imported.stdout)
    assert release["kind"] == "release"
    assert {row["name"] for row in release["components"]} == {
        "turn-based-world",
        "turn-based-agent",
        "turn-based-task-agent",
    }
    pool = experiment / ".awere" / "components"
    installed_packages = set(pool.iterdir())
    assert len(installed_packages) == 3
    example = subprocess.run(
        (
            awere,
            "run",
            str(packed / "run-spec.json"),
            "-e",
            str(experiment),
        ),
        cwd=PROJECT_ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert example.returncode == 0, example.stderr
    assert "succeeded" in example.stdout
    assert set(pool.iterdir()) == installed_packages

    # A real run (SDK hosts) exported to a run export; the installed evidence API
    # reads the first three records of its first journal stream.
    storage = tmp_path / "evidence-storage"
    evidence = tmp_path / "evidence.awere-run"
    base = real_run(storage, "evidence-run", protect_data=True)
    with pytest.warns(WeakerSettingWarning, match="protected data, unprotected export"):
        expected = create_run_export(
            base.store, evidence, protection=ExportProtection(accept_unprotected=True)
        ).content_root
    with open_evidence(evidence) as exported:
        stream = next(
            iter(exported.records(kind=EvidenceKind.JOURNAL_RECORD))
        ).reference.stream_id
    outside = tmp_path / "outside-checkout"
    outside.mkdir()
    script = (
        """
import json
from pathlib import Path
from awere.evidence import EvidenceKind, open_evidence

with open_evidence(Path(EVIDENCE), expected_content_root=EXPECTED) as archive:
    ordinals = [
        record.reference.ordinal
        for record in archive.records(kind=EvidenceKind.JOURNAL_RECORD)
        if record.reference.stream_id == STREAM and record.reference.ordinal <= 3
    ]
print(json.dumps({"ordinals": sorted(ordinals)}))
""".replace("EVIDENCE", repr(str(evidence)))
        .replace("EXPECTED", repr(expected))
        .replace("STREAM", repr(stream))
    )
    installed_environment = environment | {"PYTHONSAFEPATH": "1"}
    installed = subprocess.run(
        (venv / "bin/python", "-I", "-c", script),
        cwd=outside,
        env=installed_environment,
        check=False,
        capture_output=True,
        text=True,
        timeout=120,
    )
    assert installed.returncode == 0, installed.stderr
    smoke = json.loads(installed.stdout)
    # Three records of the stream, read with the content root pinned.
    assert smoke["ordinals"] == [1, 2, 3]


def test_an_example_from_the_sdk_wheel_packs_and_runs(
    tmp_path: Path, release_distributions: Path
) -> None:
    wheel = next(release_distributions.glob("awere-*.whl"))
    sdk_wheel = next(release_distributions.glob("awere_sdk-*.whl"))
    venv = tmp_path / "venv"
    scripts = venv / "bin"
    environment = _install_release_wheels(venv, wheel, sdk_wheel)

    def call(*args: str | Path, cwd: Path = tmp_path, status: int = 0) -> str:
        result = subprocess.run(
            args,
            cwd=cwd,
            env=environment,
            capture_output=True,
            text=True,
            timeout=300,
        )
        assert result.returncode == status, result.stdout + result.stderr
        return result.stdout

    sdk, awere = scripts / "awere-sdk", scripts / "awere"
    listed = call(sdk, "example", "--list")
    assert listed.splitlines() == sorted((*EXAMPLES, "model-bot"))
    call(sdk, "example", "turn-based", status=64)
    call(sdk, "example", "turn-based", "source", "--source-only")
    call(sdk, "example", "turn-based", "source", status=2)
    call(sdk, "example", "memory-bot", "memory-bot")
    assert not (tmp_path / "memory-bot/memory-bot/build").exists()
    call(sdk, "pack", "memory-bot", cwd=tmp_path / "memory-bot")
    call(awere, "install", "memory-bot/build/", cwd=tmp_path / "memory-bot")
    assert (
        tmp_path / "memory-bot/memory-bot/build/schemas/memory-bot.message/1.0.json"
    ).is_file()
    assert "memory-bot-setup" in call(
        awere, "list", "specs", cwd=tmp_path / "memory-bot"
    )
    source = tmp_path / "source"
    assert {"build/", ".venv/"} <= set((source / ".gitignore").read_text().splitlines())
    assert not (source / "build").exists()
    call(
        sdk,
        "pack",
        "--component",
        "turn_based.world:TurnBasedWorld",
        "--component",
        "turn_based.agent:TurnBasedAgent",
        cwd=source,
    )
    call(awere, "init", "study")
    call(awere, "install", str(source / "build"), "-e", "study")
    result = call(awere, "run", "source/run-spec.json", "-e", "study")
    assert result.startswith("isolation: debug (no sandbox)\n")
    assert ": succeeded" in result
