"""`awere.protocol_conformance` works from an installed wheel (vectors and probe are package data).

The wheel is built from the checkout, unpacked into a directory of its own and put first
on the path of a process that runs elsewhere, so nothing is found through the checkout.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

import pytest

pytestmark = pytest.mark.release

ROOT = Path(__file__).parents[2]


@pytest.fixture(scope="module")
def installed(tmp_path_factory: pytest.TempPathFactory) -> Path:
    uv = shutil.which("uv")
    if uv is None:
        pytest.skip("uv is not available")
    work = tmp_path_factory.mktemp("wheel")
    site = work / "site"
    # `awere` depends on no SDK; the SDK's wheel is unpacked beside it because the
    # suite is run against the SDK's host here.
    for arguments, pattern in (
        ((str(ROOT),), "awere-*.whl"),
        (("--package", "awere-sdk"), "awere_sdk-*.whl"),
    ):
        subprocess.run(
            [
                uv,
                "build",
                "--python",
                sys.executable,
                "--wheel",
                "--out-dir",
                str(work / "dist"),
                *arguments,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=600,
            cwd=ROOT,
        )
        (wheel,) = (work / "dist").glob(pattern)
        with zipfile.ZipFile(wheel) as archive:
            archive.extractall(site)
    return site


def run(site: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    elsewhere = site.parent / "elsewhere"
    elsewhere.mkdir(exist_ok=True)
    environment = {**os.environ, "PYTHONPATH": str(site)}
    return subprocess.run(
        [sys.executable, *arguments],
        cwd=elsewhere,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
        timeout=600,
    )


def test_the_wheel_carries_the_vectors_and_the_probe(installed: Path) -> None:
    code = (
        "import json, pathlib, awere, awere.protocol_conformance as p;"
        "print(json.dumps({'awere': awere.__file__, 'vectors': str(p.DEFAULT_VECTORS),"
        " 'files': sorted(f.name for f in p.DEFAULT_VECTORS.glob('*.json')),"
        " 'probe': sorted(f.name for f in p.PROBE_DIRECTORY.iterdir()"
        " if f.suffix in ('.json', '.py')),"
        " 'cases': [c.name for c in p.all_cases(p.DEFAULT_VECTORS)"
        " if c.name.startswith('vector/')]}))"
    )
    process = run(installed, "-c", code)
    assert process.returncode == 0, process.stderr
    found = json.loads(process.stdout)
    assert Path(found["awere"]).is_relative_to(installed)
    assert Path(found["vectors"]).is_relative_to(installed)
    expected = sorted(
        path.name for path in (ROOT / "spec/vectors").glob("host-protocol-1-*.json")
    )
    assert expected
    assert found["files"] == expected
    # The probe's manifest is the contract's; each host brings the probe's code.
    assert found["probe"] == ["manifest.json"]
    assert len(found["cases"]) > 40


def test_the_suite_runs_the_vector_cases_against_the_sdk_host_from_the_wheel(
    installed: Path,
) -> None:
    # The probe's code directory as the wheel's `awere-sdk probe DIR` writes it: its
    # launcher runs the SDK that the directory carries, copied from the wheel.
    probe = installed.parent / "probe"
    written = run(installed, "-m", "awere_sdk._authoring.cli", "probe", str(probe))
    assert written.returncode == 0, written.stderr
    assert (probe / "awere_sdk" / "__init__.py").is_file()
    process = run(
        installed,
        "-m",
        "awere",
        "protocol",
        "check",
        "--command",
        str(probe / "awere-host"),
        "--bundle",
        str(probe),
        "--case",
        "vector/messages/",
        "--case",
        "handshake/hello",
        "--case",
        "violations/second-initialize",
        "--json",
    )
    assert process.returncode == 0, process.stdout + process.stderr
    report = json.loads(process.stdout)["report"]
    names = {case["name"] for case in report["cases"]}
    assert "handshake/hello" in names and "violations/second-initialize" in names
    assert any(name.startswith("vector/messages/") for name in names)
    assert report["ok"] is True
    assert {case["status"] for case in report["cases"]} == {"pass"}
