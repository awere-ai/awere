"""Development directories and data are read safely.

- The files of a development directory are listed with a descriptor walk and opened
  again below its root, never through a link at any segment, and checked to be the
  file that was listed; the same opened file feeds the digest and the package.
- A subtree that cannot be read fails `pack` and the digest, and a data part that
  cannot be copied fails the launch with `data_unavailable`; nothing is skipped.
- Schema detection reads only its candidates whole.
- Cleanup survives a component that made its directories unreadable, and unpacking
  removes exactly the directories it created.
"""

from __future__ import annotations

import asyncio
import json
import os
import tracemalloc
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from awere.base.filesystem import remove_tree
from awere.base.tar import BundleError, TreeFile, source_entries, write_tar_file
from awere.cli import main
from awere.launch.interface import LaunchFailure, LaunchSpec
from awere.launch.local import LocalProcessLauncher
from awere.launch.unpack import unpack
from awere.package.content import FileInfo, content_digest
from awere.package.development import development_content
from awere.package.inspection import bundle_schema_content, package_digest
from tests.unit.test_launch import bootstrap, host_script, make_package, pack_files


@pytest.fixture
def template(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    """A development directory written by `awere component init`, with two more
    files in `bundle/lib/`."""
    directory = tmp_path / "pilot"
    assert main(["component", "init", str(directory)]) == 0
    capsys.readouterr()
    (directory / "bundle" / "lib").mkdir()
    (directory / "bundle" / "lib" / "a.txt").write_text("a\n")
    (directory / "bundle" / "lib" / "b.txt").write_text("b\n")
    return directory


@pytest.fixture
def secret(tmp_path: Path) -> Path:
    path = tmp_path / "outside" / "secret.txt"
    path.parent.mkdir()
    path.write_text("not for the package\n")
    return path


def _code(error: pytest.ExceptionInfo[BundleError]) -> str:
    return error.value.code


def test_a_file_swapped_for_a_link_after_it_was_listed_is_never_packed(
    template: Path, secret: Path, tmp_path: Path
) -> None:
    entries = source_entries(template, below="bundle")
    assert all(isinstance(entry.source, TreeFile) for entry in entries)
    target = template / "bundle" / "lib" / "a.txt"
    target.unlink()
    target.symlink_to(secret)
    with pytest.raises(BundleError) as raised:
        write_tar_file(tmp_path / "bundle.tar", entries)
    assert _code(raised) == "source_link_present"


def test_a_parent_swapped_for_a_link_after_listing_is_never_followed(
    template: Path, secret: Path, tmp_path: Path
) -> None:
    entries = source_entries(template, below="bundle")
    library = template / "bundle" / "lib"
    library.rename(tmp_path / "moved")
    (secret.parent / "a.txt").write_text("not for the package either\n")
    library.symlink_to(secret.parent)
    (entry,) = [entry for entry in entries if entry.path == "lib/a.txt"]
    assert isinstance(entry.source, TreeFile)
    with pytest.raises(BundleError) as raised:
        entry.source.open()
    assert _code(raised) == "source_link_present"


def test_a_file_replaced_by_another_after_listing_is_refused(template: Path) -> None:
    entries = source_entries(template, below="bundle")
    target = template / "bundle" / "lib" / "a.txt"
    replacement = target.with_name("a.new")
    replacement.write_text("another file\n")
    os.replace(replacement, target)
    (entry,) = [entry for entry in entries if entry.path == "lib/a.txt"]
    assert isinstance(entry.source, TreeFile)
    with pytest.raises(BundleError) as raised:
        entry.source.open()
    assert _code(raised) == "bundle_unreadable"


def test_the_digest_reads_the_files_it_listed_or_nothing(
    template: Path, secret: Path
) -> None:
    """The digest (and the unpacking that writes from it) opens each file as it
    reaches it: a later file swapped for a link while an earlier one is hashed is
    refused, not followed."""
    content = development_content(template)
    swapped: list[str] = []

    def swap(part: str, info: FileInfo, chunks: Iterator[bytes]) -> Iterator[bytes]:
        if not swapped and part == "bundle":
            later = template / "bundle" / "lib" / "b.txt"
            later.unlink()
            later.symlink_to(secret)
            swapped.append(info.path)
        return chunks

    with pytest.raises(BundleError) as raised:
        content_digest(content, swap)
    assert _code(raised) == "source_link_present" and swapped


@pytest.fixture
def locked(template: Path) -> Iterator[Path]:
    """`data/example/` with a readable file and an unreadable subtree beside it."""
    subtree = template / "data" / "example" / "locked"
    subtree.mkdir()
    (subtree / "inside.txt").write_text("x\n")
    subtree.chmod(0)
    try:
        yield subtree
    finally:
        subtree.chmod(0o755)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
def test_an_unreadable_subtree_fails_pack_and_the_digest(
    template: Path, locked: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    assert main(["component", "pack", str(template), "-o", str(out), "--json"]) == 2
    (document,) = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    refusal = document["refusals"][0]
    assert refusal["code"] == "bundle_unreadable" and "locked" in refusal["why"]
    assert not out.exists()
    with pytest.raises(BundleError) as raised:
        package_digest(template)
    assert _code(raised) == "bundle_unreadable"


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads every directory")
def test_a_data_part_that_cannot_be_copied_fails_the_launch(tmp_path: Path) -> None:
    code = make_package(tmp_path / "code")
    part = tmp_path / "part"
    (part / "locked").mkdir(parents=True)
    (part / "README.md").write_text("readable\n")
    (part / "locked" / "inside.txt").write_text("x\n")
    (part / "locked").chmod(0)
    attempts = tmp_path / "attempts"
    launcher = LocalProcessLauncher(attempts, command=("true",))
    spec = LaunchSpec(
        "local", "sha256:" + "0" * 64, code, ("host",), data=(("data/x", part),)
    )
    try:
        with pytest.raises(LaunchFailure) as failed:
            asyncio.run(launcher.start(spec, bootstrap()))
    finally:
        (part / "locked").chmod(0o755)
    assert failed.value.refusal.code == "data_unavailable"
    assert list(attempts.iterdir()) == []


def test_schema_detection_reads_only_its_candidates_whole(template: Path) -> None:
    """With one candidate in the bundle, a large
    file beside it is still streamed, never joined."""
    bundle = template / "bundle"
    (bundle / "notes.json").write_text(
        json.dumps({"comment": "awere.schema documents live elsewhere"})
    )
    (bundle / "model.bin").write_bytes(bytes(24 << 20))
    tracemalloc.start()
    try:
        tracemalloc.reset_peak()
        found = bundle_schema_content(template)
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert found is None
    assert peak < 8 << 20, f"schema detection held {peak} bytes at once"


def test_cleanup_survives_a_component_that_locks_its_scratch(tmp_path: Path) -> None:
    code = make_package(tmp_path / "code")
    command = host_script(
        tmp_path,
        """
        os.makedirs("data/x/locked")
        open("data/x/locked/f", "w").write("x")
        os.chmod("data/x/locked", 0)
        os.chmod("data/x", 0o500)
        """,
    )
    attempts = tmp_path / "attempts"
    launcher = LocalProcessLauncher(attempts, command=command)

    async def scenario() -> Any:
        spec = LaunchSpec("local", "sha256:" + "0" * 64, code, ("host",))
        handle = await launcher.start(spec, bootstrap())
        assert await handle.wait_exit() == 0
        await handle.collect()
        return handle

    handle = asyncio.run(scenario())
    assert not handle.attempt.exists()
    assert list(attempts.iterdir()) == []


def test_unpacking_removes_exactly_what_it_created(tmp_path: Path) -> None:
    package = pack_files(tmp_path / "p")
    digest = package_digest(package)
    # The data directory cannot be made: the code directory made before it goes.
    with pytest.raises(OSError):
        unpack(package, tmp_path / "code", digest, tmp_path / "no" / "data")
    assert not (tmp_path / "code").exists()
    # A code directory that exists already is not this unpacking's to remove.
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "keep.txt").write_text("keep\n")
    with pytest.raises(FileExistsError):
        unpack(package, existing, digest)
    assert (existing / "keep.txt").read_text() == "keep\n"
    remove_tree(existing)
