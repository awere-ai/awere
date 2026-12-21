"""The release format and the schema consumer boundary."""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from copy import deepcopy
from pathlib import Path
from typing import Any

import pytest

from awere.base.refusal import Refused
from awere.base.tar import Entry, write_tar_file
from awere.cli import main
from awere.release.packing import pack
from awere.release.reader import verify
from tests.support.cli_documents import check
from tests.support.schema_packages import schema, write_package

VECTORS = json.loads(
    (Path(__file__).parents[2] / "spec/vectors/release-1.json").read_text()
)


def _json(path: Path, value: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value, sort_keys=True, separators=(",", ":")))


def _cli(
    capsys: pytest.CaptureFixture[str], *args: object
) -> tuple[int, dict[str, Any]]:
    result = main([*map(str, args), "--json"])
    document = json.loads(capsys.readouterr().out)
    check(document)
    return result, document


def _input(case: dict[str, Any]) -> dict[str, Any]:
    if "input" in case:
        return case["input"]
    parent = next(item for item in VECTORS["cases"] if item["name"] == case["base"])
    result = deepcopy(parent["input"])
    for change in case["changes"]:
        pointer = change.get("set", change.get("remove"))
        entries = pointer.split("/")[1:]
        current = result
        for segment in entries[:-1]:
            key = segment.replace("~1", "/").replace("~0", "~")
            current = current[int(key) if isinstance(current, list) else key]
        key = entries[-1].replace("~1", "/").replace("~0", "~")
        index = int(key) if isinstance(current, list) else key
        if "set" in change:
            current[index] = change["value"]
        else:
            del current[index]
    return result


def _layout(
    directory: Path, contents: dict[str, Any], *, develop: bool = False
) -> None:
    directory.mkdir()
    if contents["manifest"] is not None:
        _json(directory / "awere-release.json", contents["manifest"])
    for path, value in contents["files"].items():
        _json(directory / path, value)
    for name, manifest in contents["components"].items():
        package = directory / "components" / name
        _json(package / "manifest.json", manifest)
        host = VECTORS["host"].encode()
        if develop:
            (package / "bundle").mkdir()
            path = package / "bundle/host"
            path.write_bytes(host)
            path.chmod(0o755)
        else:
            write_tar_file(package / "bundle.tar", [Entry("host", True, host)])


@pytest.mark.parametrize("case", VECTORS["cases"], ids=lambda c: c["name"])
def test_release_vector(tmp_path: Path, case: dict[str, Any]) -> None:
    directory = tmp_path / "release"
    _layout(directory, _input(case))
    expected = case["expected"]
    if "error" in expected:
        with pytest.raises(Refused) as caught:
            verify(directory)
        assert caught.value.refusal.code == expected["error"]
    else:
        assert verify(directory).digest == expected["digest"]


@pytest.mark.parametrize("name", ["awere", "awere.toolkit"])
def test_pack_and_check_refuse_the_reserved_release_namespace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    manifest = {
        "format": "awere.release",
        "version": 1,
        "name": name,
        "release_version": "1.0.0",
    }
    source = tmp_path / "source"
    _json(source / "awere-release.json", manifest)
    packed = tmp_path / "packed"
    _json(packed / "awere-release.json", {**manifest, "components": {}, "schemas": []})
    out = tmp_path / "out"
    for args in (("pack", source, "-o", out), ("check", packed)):
        status, result = _cli(capsys, "release", *args)
        assert status == 2
        [refusal] = result["refusals"]
        assert refusal["code"] == "release_name_reserved"
        assert refusal["pointer"] == "/name"
        assert "reserved segment 'awere'" in refusal["why"]
        assert "choose a different first segment" in refusal["fix"]
    assert not out.exists()


@pytest.mark.parametrize("name", ["awere-toolkit", "alice.awere"])
def test_only_the_first_exact_segment_is_reserved(tmp_path: Path, name: str) -> None:
    source = tmp_path / "source"
    _json(
        source / "awere-release.json",
        {
            "format": "awere.release",
            "version": 1,
            "name": name,
            "release_version": "1.0.0",
        },
    )
    packed = pack(source, tmp_path / "packed")
    assert verify(packed.path).manifest["name"] == name


@pytest.mark.parametrize("link_failure", [None, "EXDEV", "EPERM"])
def test_pack_is_reproducible_and_deduplicates_bundles(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_failure: str | None
) -> None:
    import errno

    source = tmp_path / "source"
    case = deepcopy(VECTORS["cases"][0]["input"])
    for index in ("components", "schemas"):
        del case["manifest"][index]
    _layout(source, case, develop=True)
    (source / ".ignored").mkdir()
    (source / "schemas/alice.echo.config/.ignored").write_bytes(b"ignored")
    if link_failure is not None:

        def fail(*args: object) -> None:
            raise OSError(getattr(errno, link_failure), link_failure)

        monkeypatch.setattr("awere.release.packing.os.link", fail)
    packed = pack(source, tmp_path / "one")
    two = pack(source, tmp_path / "two")
    gzipped = pack(source, tmp_path / "gzip", compress=True)
    assert (
        packed.digest
        == two.digest
        == gzipped.digest
        == VECTORS["cases"][0]["expected"]["digest"]
    )
    assert verify(packed.path).digest == verify(gzipped.path).digest
    a = packed.components["first"].path / "bundle.tar"
    b = packed.components["second"].path / "bundle.tar"
    assert a.read_bytes() == b.read_bytes()
    assert a.samefile(b) == (link_failure is None)
    assert a.stat().st_mode & 0o222 == 0
    assert not (packed.path / ".ignored").exists()


def test_packing_leaves_an_occupied_destination_alone(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _layout(source, _input(VECTORS["cases"][1]))
    target = tmp_path / "loop"
    target.symlink_to(target.name)
    with pytest.raises(Refused) as caught:
        pack(source, target)
    assert caught.value.refusal.code == "destination_not_empty"
    assert target.is_symlink()


def test_publishing_reaps_only_unlocked_stages(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.release import packing

    parent = tmp_path / "out"
    stale = parent / ".awere-release-stale"
    (stale / "release").mkdir(parents=True)
    (stale / "release" / "partial").touch()
    (stale / packing._STAGE_MARKER).write_bytes(packing._STAGE_OWNER)
    live = parent / ".awere-release-live"
    live.mkdir()
    (live / packing._STAGE_MARKER).write_bytes(packing._STAGE_OWNER)
    unrelated = parent / ".awere-release-notes"
    unrelated.mkdir()
    (unrelated / "notes.txt").touch()
    alias = parent / ".awere-release-link"
    alias.symlink_to(live, target_is_directory=True)

    write_index = packing._write_index

    def assert_locked(stage: Path, manifest: dict[str, Any]):
        descriptor = os.open(stage.parent, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)
        return write_index(stage, manifest)

    monkeypatch.setattr(packing, "_write_index", assert_locked)
    target = parent / "release"
    descriptor = os.open(live, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        source = tmp_path / "source"
        _layout(source, _input(VECTORS["cases"][1]))
        pack(source, target)
    finally:
        os.close(descriptor)
    assert set(parent.iterdir()) == {target, live, alias, unrelated}
    assert live.is_dir() and alias.is_symlink()


def test_packing_retries_when_cleanup_wins_the_stage_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.release import packing

    source = tmp_path / "source"
    _layout(source, _input(VECTORS["cases"][1]))
    allocated: list[Path] = []
    mkdtemp = tempfile.mkdtemp

    def allocate_stage(*, prefix: str, dir: Path) -> str:
        stage = Path(mkdtemp(prefix=prefix, dir=dir))
        allocated.append(stage)
        if len(allocated) == 1:
            stage.rmdir()
        return str(stage)

    monkeypatch.setattr(packing.tempfile, "mkdtemp", allocate_stage)
    assert pack(source, tmp_path / "release").path.is_dir()
    assert len(allocated) == 2 and not any(stage.exists() for stage in allocated)


def test_interrupted_release_cleanup_leaves_a_reapable_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.release import packing

    source, target = tmp_path / "source", tmp_path / "target"
    with monkeypatch.context() as patch:

        def interrupt(path: Path) -> None:
            assert path == stage / "release"
            assert (stage / packing._STAGE_MARKER).is_file()
            raise OSError("interrupted cleanup")

        with pytest.raises(OSError, match="interrupted cleanup"):
            with packing._staging(source, target) as stage:
                (stage / "release").mkdir()
                patch.setattr(packing.shutil, "rmtree", interrupt)

    assert (stage / packing._STAGE_MARKER).is_file()
    packing._remove_stale_stages(source, target)
    assert not stage.exists()


def test_schema_commands_accept_both_release_forms(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    host = tmp_path / "host"
    status, created = _cli(
        capsys, "component", "init", host, "--release-name", "7lab.host"
    )
    assert status == 0 and created["version"] == 1
    source = Path(created["schemas"])
    assert (source / "schemas/7lab.host.value/1.0.json").is_file()
    manifest = (source / "awere-release.json").read_bytes()
    assert (
        _cli(capsys, "component", "init", tmp_path / "other", "--schemas", source)[0]
        == 0
    )
    assert (source / "awere-release.json").read_bytes() == manifest
    assert (source / "schemas/7lab.host.other.config/1.0.json").is_file()
    status, refusal = _cli(
        capsys, "component", "init", tmp_path / "again/other", "--schemas", source
    )
    assert status == 2 and refusal["refusals"][0]["code"] == "schema_duplicate"
    packed = tmp_path / "packed"
    assert _cli(capsys, "release", "pack", source, "-o", packed)[0] == 0
    assert _cli(capsys, "release", "check", packed)[0] == 0
    value = tmp_path / "value.json"
    _json(value, "ok")
    for location in (source, packed):
        assert _cli(capsys, "schema", "check", location)[1]["ok"]
        assert _cli(
            capsys, "schema", "validate", location, "7lab.host.value", "1.0", value
        )[1]["ok"]
    status, refusal = _cli(
        capsys, "component", "init", tmp_path / "later", "--schemas", packed
    )
    assert status == 2 and "name the release source" in refusal["refusals"][0]["fix"]


@pytest.mark.parametrize("sdk_build", [False, True])
def test_release_consumers_require_a_release_manifest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], sdk_build: bool
) -> None:
    old = tmp_path / ("old build" if sdk_build else "old package")
    write_package(
        old / "schemas" if sdk_build else old,
        "alice.echo",
        [schema("alice.echo.config")],
    )
    component = tmp_path / "host"
    assert _cli(capsys, "component", "init", component)[0] == 0
    for args in (
        ("schema", "check", old),
        (
            "schema",
            "validate",
            old,
            "alice.echo.config",
            "1.0",
            tmp_path / "value.json",
        ),
        ("component", "init", tmp_path / "other", "--schemas", old),
        ("component", "check", component, "--schemas", old),
        ("release", "pack", old, "-o", tmp_path / "packed"),
    ):
        status, document = _cli(capsys, *args)
        assert status == 2
        [refusal] = document["refusals"]
        assert refusal["code"] == "release_invalid"
        assert "awere-release.json" in refusal["why"]


def test_pack_preserves_unowned_release_shaped_directory(tmp_path: Path) -> None:
    source = tmp_path / "source"
    _layout(source, _input(VECTORS["cases"][1]))
    notes = tmp_path / ".awere-release-archive" / "release" / "notes"
    notes.parent.mkdir(parents=True)
    notes.write_text("owner's notes")

    pack(source, tmp_path / "packed")

    assert notes.read_text() == "owner's notes"


def test_install_ignores_dot_entries_checked_by_release(tmp_path: Path) -> None:
    from awere.experiment.directory import Experiment

    source = tmp_path / "source"
    _layout(source, _input(VECTORS["cases"][0]))
    packed = pack(source, tmp_path / "packed")
    component = next(iter(packed.components.values())).path
    (component / ".DS_Store").write_text("extra metadata")
    assert verify(packed.path).digest == packed.digest

    project = Experiment.create(tmp_path / "project")
    assert project.install_path(packed.path).digest == packed.digest
    assert all(
        not (path / ".DS_Store").exists() for path in project.pool.directory.iterdir()
    )


@pytest.mark.parametrize("release", [False, True])
def test_install_limits_are_engineering_refusals(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, release: bool
) -> None:
    from awere.base.refusal import RefusalClass
    from awere.base.tar import TarBudget
    from awere.experiment.directory import Experiment
    from awere.package import content
    from awere.release import reader

    source = tmp_path / "source"
    _layout(source, _input(VECTORS["cases"][0]))
    packed = pack(source, tmp_path / "packed")
    component = next(iter(packed.components.values())).path
    project = Experiment.create(tmp_path / "project")
    with monkeypatch.context() as patch:
        patch.setattr(
            reader if release else content,
            "TarBudget",
            lambda: TarBudget(max_entries=0),
        )
        with pytest.raises(Refused, match="package_too_large") as refusal:
            project.install_path(packed.path if release else component)
        assert refusal.value.refusal.refusal_class is RefusalClass.ENGINEERING
    assert not project.pool.packages()
    manifest = component / "manifest.json"
    _json(manifest, {**json.loads(manifest.read_bytes()), "image": None})
    with pytest.raises(Refused, match="image"):
        project.install_path(packed.path if release else component)
    assert not project.pool.packages()


def test_release_hash_and_schema_check_decode_each_bundle_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import gzip

    from awere.release import reader

    case = VECTORS["cases"][0]
    directory = tmp_path / "release"
    _layout(directory, _input(case))
    paths = list(directory.glob("components/*/bundle.tar"))
    assert len(paths) == 2
    for path in paths:
        path.with_suffix(".tar.gz").write_bytes(gzip.compress(path.read_bytes()))
        path.unlink()

    opened = []
    original = reader.directory_opener

    def opener(root: Path):
        def read(name: str):
            if name.endswith(".gz"):
                opened.append(root / name)
            return original(root)(name)

        return read

    monkeypatch.setattr(reader, "directory_opener", opener)
    assert verify(directory).digest == case["expected"]["digest"]
    assert sorted(opened) == sorted(p.with_suffix(".tar.gz") for p in paths)
