"""The package vectors (`spec/vectors/package-1.json`): the
framework reproduces the digest of every digest case in both forms, whatever wrote the
tars, and its strict reader accepts and refuses the reader cases as the file says."""

from __future__ import annotations

import base64
import io
import json
import tarfile
from pathlib import Path
from typing import Any

import pytest

from awere.base.tar import BundleError, Entry, TarReader, write_tar_file
from awere.package.inspection import package_digest
from awere.package.pack import pack
from tests.support.package_vectors import document as generated
from tests.support.vectors import VectorCase, load_vector_cases

CASES = load_vector_cases("package-1.json")
DIGESTS = [pytest.param(c, id=c.name) for c in CASES if c.name.startswith("digest-")]
READERS = [pytest.param(c, id=c.name) for c in CASES if c.name.startswith("reader-")]
CONVERTS = [pytest.param(c, id=c.name) for c in CASES if c.name.startswith("convert-")]


def _files(items: Any) -> list[tuple[str, bool, bytes]]:
    return [
        (item["path"], item["executable"], base64.b64decode(item["data"]))
        for item in items
    ]


def _other_writer(path: Path, files: list[tuple[str, bool, bytes]]) -> None:
    """A tar as another tool might write it: ustar, files in reverse order, no
    directory entries, times and owners set."""
    with tarfile.open(path, "w", format=tarfile.USTAR_FORMAT) as archive:
        for name, executable, data in sorted(files, reverse=True):
            info = tarfile.TarInfo(name)
            info.size, info.mode = len(data), 0o755 if executable else 0o644
            info.mtime, info.uid, info.uname = 1_700_000_000, 1000, "author"
            archive.addfile(info, io.BytesIO(data))


def _package(root: Path, case: VectorCase, *, other: bool, gzip: bool) -> Path:
    given = case.input
    root.mkdir()
    (root / "manifest.json").write_bytes(base64.b64decode(str(given["manifest"])))

    def tar(path: Path, files: list[tuple[str, bool, bytes]]) -> None:
        if other:
            _other_writer(path, files)
        else:
            entries = [
                Entry(name, executable, data) for name, executable, data in files
            ]
            write_tar_file(path, entries, compress=gzip)

    suffix = ".tar.gz" if gzip and not other else ".tar"
    tar(root / f"bundle{suffix}", _files(given["bundle"]))
    data = given.get("data") or {}
    assert isinstance(data, dict)
    if data:
        (root / "data").mkdir()
    for name, files in data.items():
        tar(root / "data" / f"{name}{suffix}", _files(files))
    if "scenario" in given:
        (root / "conformance.json").write_bytes(
            base64.b64decode(str(given["scenario"]))
        )
        if given.get("objects"):
            entries = [Entry(n, e, d) for n, e, d in _files(given["objects"])]
            write_tar_file(root / "conformance-objects.tar", entries)
    return root


def _development(root: Path, case: VectorCase) -> Path:
    given = case.input
    (root / "bundle").mkdir(parents=True)
    (root / "manifest.json").write_bytes(base64.b64decode(str(given["manifest"])))

    def write(base: Path, files: list[tuple[str, bool, bytes]]) -> None:
        for name, executable, data in files:
            path = base.joinpath(*name.split("/"))
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(data)
            path.chmod(0o755 if executable else 0o644)

    write(root / "bundle", _files(given["bundle"]))
    data = given.get("data") or {}
    assert isinstance(data, dict)
    for name, files in data.items():
        write(root / "data" / name, _files(files))
    if "scenario" in given:
        (root / "conformance.json").write_bytes(
            base64.b64decode(str(given["scenario"]))
        )
    return root


@pytest.mark.parametrize("case", DIGESTS)
def test_the_digest_of_a_package_is_the_vectors(
    case: VectorCase, tmp_path: Path
) -> None:
    expected = case.expected
    assert isinstance(expected, dict)
    for name, other, gzip in (
        ("ours", False, False),
        ("gz", False, True),
        ("other", True, False),
    ):
        package = _package(tmp_path / name, case, other=other, gzip=gzip)
        assert package_digest(package) == expected["digest"], name
    if not case.input.get("objects"):
        development = _development(tmp_path / "development", case)
        assert package_digest(development) == expected["digest"]


@pytest.mark.parametrize("case", CONVERTS)
def test_pack_writes_a_development_scenario_as_the_vectors_say(
    case: VectorCase, tmp_path: Path
) -> None:
    """The converted scenario is canonical JSON, so another packer writes the same
    bytes and a development directory has a digest that does not depend on this
    implementation's serializer."""
    expected = case.expected
    assert isinstance(expected, dict)
    development = _development(tmp_path / "development", case)
    write = _files(case.input["objects"])
    for name, _, data in write:
        path = development / "conformance-objects" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    assert package_digest(development) == expected["digest"]
    out = tmp_path / "packed"
    pack(development, out)
    scenario = (out / "conformance.json").read_bytes()
    assert scenario == base64.b64decode(str(expected["scenario"]))
    assert package_digest(out) == expected["digest"]


@pytest.mark.parametrize("case", READERS)
def test_the_reader_accepts_and_refuses_as_the_vectors_say(case: VectorCase) -> None:
    data = base64.b64decode(str(case.input["tar"]))
    expected = case.expected
    assert isinstance(expected, dict)
    try:
        with TarReader(
            io.BytesIO(data), compressed=bool(case.input["compressed"])
        ) as r:
            found: dict[str, object] = {
                "files": [
                    {"path": m.path, "executable": m.executable, "size": m.size}
                    for m in r.members
                ]
            }
    except BundleError as error:
        found = {"error": error.code}
    assert found == expected


def test_the_digests_of_the_file_are_those_of_the_framing() -> None:
    """The file's expected digests are what the generator computes from the framing,
    independently of the framework; the tar bytes are left out (their compression may
    differ between zlib versions)."""
    current = json.loads(
        (Path(__file__).parents[2] / "spec" / "vectors" / "package-1.json").read_text()
    )
    made: Any = generated()
    assert [c["name"] for c in current["cases"]] == [c["name"] for c in made["cases"]]
    for written, computed in zip(current["cases"], made["cases"], strict=True):
        if written["name"].startswith(("digest-", "convert-")):
            assert written == computed
