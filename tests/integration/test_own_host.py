"""A component's own host program (S2 2.3 `host`, S5 5.2.1): a host written without the
SDK, and the SDK run by a launcher of the package's own, both served through
`awere.runs`."""

from __future__ import annotations

import dataclasses
import json
import shutil
import stat
import sys
from pathlib import Path
from typing import cast

import awere_sdk
import pytest

from awere import runs as runs
from awere.base.refusal import Refused
from awere.component_conformance import check_scenario_file
from awere.package.pack import pack
from awere.protocol_conformance import HostSetup, run_suite
from tests.support.packing import bundle_files, change_bundle, pack_sdk

pytestmark = pytest.mark.integration

ROOT = Path(__file__).resolve().parents[2]
EXAMPLE = ROOT / "examples" / "own_host"
SOURCE_HOST = "probe/bundle/bin/host"
"""The host program in the example's development directory."""
HOST = "probe-source/bundle/bin/host"
"""The host program in an installed copy, beside the packed `probe`."""
PROGRAM = "bin/host"
"""The host program's path in the bundle."""


def install(destination: Path, *edits: tuple[str, str]) -> Path:
    """Copy the example, apply `edits` to the host program and pack the probe.

    `probe` is the package and `probe-source` is its development directory.
    """
    shutil.copytree(EXAMPLE, destination, ignore=shutil.ignore_patterns("__pycache__"))
    source = destination / "probe-source"
    (destination / "probe").rename(source)
    program = destination / HOST
    text = program.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env python3\n")
    for old, new in edits:
        assert old in text, old
        text = text.replace(old, new)
    program.write_text(text, encoding="utf-8")
    program.chmod(program.stat().st_mode | stat.S_IXUSR)
    pack(source, destination / "probe")
    return destination


def run_example(example: Path, root: Path) -> runs.RunResult:
    return runs.run(example / "run-spec.json", root)


def outputs(result: runs.RunResult) -> list[object]:
    return [output.value for output in result.trajectory.outputs]


def test_the_host_without_an_sdk_passes_the_protocol_conformance_suite(
    tmp_path: Path,
) -> None:
    example = install(tmp_path / "own_host")
    report = run_suite(
        HostSetup(command=(str(example / HOST),), bundle=example / "probe-source"),
        jobs=6,
    )
    assert report.ok and not report.warnings, report.format()
    # The host speaks protocol 1.0 and offers wake_on only; the case of an optional
    # feature that it does not offer is skipped (S5 5.7.2), and nothing else is.
    assert [case.name for case in report.skipped] == ["lifecycle/directed-output"], (
        report.format()
    )
    assert len(report.results) >= 80


def test_the_component_conformance_suite_runs_the_declared_host(
    tmp_path: Path,
) -> None:
    example = install(tmp_path / "own_host")
    report = check_scenario_file(example / "conformance.json", work=tmp_path / "work")
    assert report.ok, report.format(verbose=True)
    assert set(report.runs.values()) == {"succeeded"}


def test_a_run_uses_the_host_that_the_manifest_declares(tmp_path: Path) -> None:
    example = install(tmp_path / "own_host")
    manifest = json.loads((example / "probe" / "manifest.json").read_text())
    assert manifest["version"] == 1
    assert manifest["host"] == {"command": ["bin/host"]}
    result = run_example(example, tmp_path / "run")
    assert result.state == "succeeded" and result.failures == {}
    assert outputs(result) == [
        {"key": "colour", "value": "green"},
        {"fired": "alarm"},
        {"count": 5},
    ]
    assert [e.record for e in result.evidence] == [
        {"i": 0, "count": 4},
        {"i": 1, "count": 4},
    ]
    assert result.lock.instances["probe"].launch.host == ("bin/host",)
    assert result.lock.to_document()["version"] == 1
    # The journal records what the host claims to be (S5 5.15 item 1).
    (attempt,) = runs.inspect(tmp_path / "run").attempts
    (started,) = attempt.hosts
    assert started["instance"] == "probe"
    assert started["implementation"] == {
        "name": "awere-example-stdlib-host",
        "version": "1",
    }


def test_the_run_is_the_one_that_the_python_sdk_probe_makes(tmp_path: Path) -> None:
    """The declared host changes who runs the component, not what the run is: the SDK's
    probe, which has the same behaviour, makes the same trajectory and evidence."""
    own = run_example(install(tmp_path / "own"), tmp_path / "run-own")
    sdk = install(tmp_path / "sdk")
    shutil.rmtree(sdk / "probe")
    source = tmp_path / "sdk-source"
    source.mkdir()
    # The SDK's probe as a component source; match the documented own-host variant,
    # which drops the token need.
    text = (
        ROOT / "packages" / "awere-sdk" / "src" / "awere_sdk" / "probe.py"
    ).read_text()
    need = '    token = sdk.Credential(use="insecure_plaintext", scope="external-resource")\n'
    assert need in text
    (source / "awere_probe.py").write_text(text.replace(need, ""))
    # The source of an SDK component, packed: a generated launcher is its host.
    pack_sdk(source, sdk / "probe")
    reference = run_example(sdk, tmp_path / "run-sdk")
    assert reference.lock.instances["probe"].launch.host == ("awere-host",)

    # Timer ids are the implementation's (probe.md; the protocol treats them as
    # opaque): the batches are compared with the times of their timers.
    def timer_times(trajectory: str) -> object:
        document = json.loads(trajectory)
        for batch in document["batches"]:
            batch["timers"] = [at for _, at in batch["timers"]]
        return document

    assert timer_times(own.trajectory_json()) == timer_times(
        reference.trajectory_json()
    )
    assert [e.record for e in own.evidence] == [e.record for e in reference.evidence]


def test_a_host_that_offers_a_wider_minor_range_negotiates_the_common_one(
    tmp_path: Path,
) -> None:
    example = install(
        tmp_path / "own_host",
        ("MINOR_MIN, MINOR_MAX = 0, 0", "MINOR_MIN, MINOR_MAX = 0, 7"),
    )
    result = run_example(example, tmp_path / "run")
    assert result.state == "succeeded", result.failures


@pytest.mark.parametrize("offered", ["1, 1", "3, 9"])
def test_a_host_that_offers_only_a_later_minor_is_refused_with_stopped_why_fix(
    tmp_path: Path, offered: str
) -> None:
    example = install(
        tmp_path / "own_host",
        ("MINOR_MIN, MINOR_MAX = 0, 0", f"MINOR_MIN, MINOR_MAX = {offered}"),
    )
    result = run_example(example, tmp_path / "run")
    assert result.state == "failed"
    failure = result.failures["probe"]
    assert (
        failure.failure_class == "launch_failure"
        and failure.code == "version_unsupported"
    )
    for part in ("stopped", "why", "fix"):
        assert f"{part}:" in failure.message, failure.message
    assert "this release reads version 1" in failure.message


def test_a_missing_or_unrunnable_host_program_is_a_launch_failure(
    tmp_path: Path,
) -> None:
    # `awere component pack` refuses both; a bundle written otherwise reaches the run.
    gone = install(tmp_path / "gone")
    change_bundle(gone / "probe", {PROGRAM: None, "README": b"no host here"})
    result = run_example(gone, tmp_path / "run-gone")
    assert result.state == "failed"
    assert result.failures["probe"].code == "host_program_missing"
    for part in ("stopped", "why", "fix"):
        assert f"{part}:" in result.failures["probe"].message
    plain = install(tmp_path / "plain")
    program = bundle_files(plain / "probe")[PROGRAM][1]
    change_bundle(plain / "probe", {PROGRAM: (False, program)})
    result = run_example(plain, tmp_path / "run-plain")
    assert result.failures["probe"].code == "host_program_not_executable"


def test_a_lock_whose_host_differs_from_its_manifest_is_not_launched(
    tmp_path: Path,
) -> None:
    example = install(tmp_path / "own_host")
    planned = runs.plan(example / "run-spec.json", None)
    instance = planned.lock.instances["probe"]
    other = dataclasses.replace(instance.launch, host=("bin/other",))
    lock = dataclasses.replace(
        planned.lock,
        instances={"probe": dataclasses.replace(instance, launch=other)},
    )
    result = runs.run(
        dataclasses.replace(planned, lock=lock),
        tmp_path / "run",
    )
    assert result.state == "failed"
    assert result.failures["probe"].code == "host_mismatch"


def test_a_manifest_cannot_name_a_program_outside_the_package(tmp_path: Path) -> None:
    for command in (["../bin/host"], ["/bin/sh"], ["bin/../../host"]):
        example = install(tmp_path / "x".join(command).replace("/", "_"))
        path = example / "probe" / "manifest.json"
        document = json.loads(path.read_text())
        document["host"]["command"] = command
        path.write_text(json.dumps(document))
        with pytest.raises(Refused) as refused:
            run_example(example, tmp_path / "run-refused")
        assert "host" in str(refused.value), command


def test_a_program_that_is_a_link_out_of_the_package_is_refused(
    tmp_path: Path,
) -> None:
    """A bundle holds no links: a tar whose host program is one is refused when the
    run is planned, and nothing starts."""
    import tarfile

    example = install(tmp_path / "own_host")
    bundle = example / "probe" / "bundle.tar"
    bundle.unlink()
    with tarfile.open(bundle, "w", format=tarfile.PAX_FORMAT) as archive:
        directory = tarfile.TarInfo("bin")
        directory.type, directory.mode = tarfile.DIRTYPE, 0o755
        link = tarfile.TarInfo(PROGRAM)
        link.type, link.linkname, link.mode = tarfile.SYMTYPE, "/bin/sh", 0o755
        archive.addfile(directory)
        archive.addfile(link)
    with pytest.raises(Refused) as refused:
        run_example(example, tmp_path / "run")
    assert "bundle_entry_invalid" in str(refused.value)
    assert not (tmp_path / "run" / "probe").exists()


# The SDK run by the package's own launcher ---------------------------------------------

COMPONENT = """\
import awere_sdk as sdk


@sdk.schema(id="where.config", version="1.0")
class Config(sdk.Struct):
    pass


class Where(sdk.Component[Config, None]):
    lookahead = "1/10"

    look = sdk.Timer()

    def initialize(self, ctx, config):
        ctx.set_timer(self.look, after=1)

    @look.handler
    def on_look(self, ctx, fired):
        ctx.evidence({"sdk": sdk.__file__})
"""
LAUNCHER = """#!/bin/sh
bundle=$(cd "$(dirname "$0")/.." && pwd)
export PYTHONPATH="${SDK_HOME:-$bundle/vendor}:$bundle"
exec "$HOST_PYTHON" -B -m awere_sdk.host "$@"
"""


def where_run(tmp_path: Path, environment: dict[str, str]) -> runs.RunResult:
    """Run the package `where`, whose launcher `bin/run-host` starts the Python SDK
    host of the copy of `awere_sdk` that the package carries in `vendor/` (or of the
    installation named by `SDK_HOME` in `environment`)."""
    from tests.support.packing import derived_manifest, write_package
    from tests.support.schema_packages import pool_of

    package = tmp_path / "where"
    (package / "bin").mkdir(parents=True)
    shutil.copytree(
        ROOT / "packages" / "awere-sdk" / "src" / "awere_sdk",
        package / "vendor" / "awere_sdk",
        ignore=shutil.ignore_patterns("__pycache__", "_authoring", "_runs", "runs.py"),
    )
    (package / "where_component.py").write_text(COMPONENT)
    (package / "bin" / "run-host").write_text(LAUNCHER)
    (package / "bin" / "run-host").chmod(0o755)
    manifest = derived_manifest(package, "where_component:Where")
    write_package(package, manifest, host=["bin/run-host"])
    # The component's config schema is in the experiment's schema pool.
    pool_of(
        tmp_path / "study" / "schemas",
        [
            {
                "format": "awere.schema",
                "format_version": 1,
                "id": "where.config",
                "version": "1.0",
                "root": {"type": "Config"},
                "types": {"Config": {"type": "struct", "fields": {}}},
            }
        ],
    )
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"where": {"path": "where"}},
        "instances": {
            "where": {
                "component": "where",
                "config": {},
                "launch": {
                    "launcher": "local",
                    "environment": {"HOST_PYTHON": sys.executable, **environment},
                },
            }
        },
        "options": {"isolation": "debug", "end": {"logical_end": "3"}},
    }
    (tmp_path / "run-spec.json").write_text(json.dumps(spec))
    return runs.run(
        tmp_path / "run-spec.json",
        tmp_path / "run",
        pool=tmp_path / "study" / "components",
        seed=1,
    )


def test_a_launcher_of_the_package_runs_the_sdk_that_its_bundle_carries(
    tmp_path: Path,
) -> None:
    """A launcher script in the package starts the Python SDK host from a place of the
    component's choosing in its bundle: here a copy of `awere_sdk` in `vendor/`."""
    result = where_run(tmp_path, {})
    assert result.state == "succeeded", result.failures
    (item,) = result.evidence
    record = cast(dict[str, str], item.record)
    assert record["sdk"].endswith("/vendor/awere_sdk/__init__.py")
    assert record["sdk"] != awere_sdk.__file__


def test_the_sdk_host_refuses_an_sdk_from_outside_the_bundle(tmp_path: Path) -> None:
    """The host MUST NOT run code from outside the bundle: an installation of
    `awere_sdk` in another directory, put first on the path by the launcher, fails
    the launch instead of running."""
    other = tmp_path / "other-installation"
    shutil.copytree(
        ROOT / "packages" / "awere-sdk" / "src" / "awere_sdk",
        other / "awere_sdk",
        ignore=shutil.ignore_patterns("__pycache__"),
    )
    result = where_run(tmp_path, {"SDK_HOME": str(other)})
    assert result.state == "failed"
    assert not result.evidence
    assert "where" in result.failures, result.failures


def test_independent_host_bootstrap_accepts_a_later_minor(tmp_path):
    import runpy

    host = runpy.run_path(str(EXAMPLE / SOURCE_HOST), run_name="example_host_test")
    document = {
        "format": "awere.bootstrap",
        "version": "1.7",
        "protocol": {"major": 1, "minor_min": 0, "minor_max": 0},
        "connection": {"kind": "fd", "fd": 3},
        "frame_limit": 1 << 20,
        "instance": "probe",
        "entry": "probe",
        "bundle": "/bundle",
        "timebase": 10**9,
        "future": "ignored",
    }
    path = tmp_path / "bootstrap.json"
    path.write_text(json.dumps(document))
    assert host["read_bootstrap"](str(path)) == document
    for header, code, text in [
        (
            {"format": "elsewhere"},
            "bootstrap_invalid",
            "not an awere.bootstrap document",
        ),
        ({"format": "awere.bootstrap"}, "bootstrap_invalid", "missing required member"),
        (
            {"format": "awere.bootstrap", "version": "2.0"},
            "version_unsupported",
            "reads version 1.x",
        ),
    ]:
        path.write_text(json.dumps(header))
        with pytest.raises(host["Violation"]) as caught:
            host["read_bootstrap"](str(path))
        assert caught.value.code == code and text in str(caught.value)
