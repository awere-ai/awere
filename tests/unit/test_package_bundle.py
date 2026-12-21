"""Component packages as manifest plus bundle (S2 2.3).

A package is `manifest.json` and one bundle (`bundle.tar` or `bundle.tar.gz`), with an
optional scenario. The bundle is a deterministic POSIX tar of regular files and
directories; a reader refuses anything else. The package digest frames the manifest and
the bundle's files, not the tar's bytes, so another writer's tar of the same files has
the same digest.
"""

from __future__ import annotations

import gzip
import hashlib
import io
import json
import os
import tarfile
from collections.abc import Callable
from pathlib import Path

import pytest

from awere.base.tar import BundleError, Entry, TarReader, path_problem, write_tar
from awere.cli import main
from awere.localrun.component_pool import ComponentPool, PoolError
from awere.package.inspection import PackageError, package_digest, package_files
from tests.support.lock_fixtures import manifest

HOST = "#!/bin/sh\nexit 0\n"


def source(root: Path) -> Path:
    """A small source with a host program, a nested file and a non-ASCII name."""
    (root / "lib").mkdir(parents=True)
    (root / "host").write_text(HOST)
    (root / "host").chmod(0o755)
    (root / "lib" / "data.txt").write_text("rows\n")
    (root / "ü.txt").write_text("unicode\n")
    return root


def manifest_file(path: Path) -> Path:
    path.write_text(json.dumps(manifest([], entry="host", host={"command": ["host"]})))
    return path


def development(root: Path) -> Path:
    """A development directory: `manifest.json` and the source as `bundle/`."""
    if not root.exists():
        source(root / "bundle")
        manifest_file(root / "manifest.json")
    return root


def pack(tmp_path: Path, out: str, *extra: str) -> Path:
    root = development(tmp_path / "dev")
    arguments = ["-o", str(tmp_path / out)]
    assert main(["component", "pack", str(root), *arguments, *extra]) == 0
    return tmp_path / out


def other_writer(
    package: Path,
    target: Path,
    *,
    edit: Callable[[tarfile.TarInfo], None] | None = None,
    extra: list[tuple[tarfile.TarInfo, bytes]] | None = None,
    order: Callable[[list[str]], list[str]] = lambda paths: sorted(paths, reverse=True),
    compress: bool = False,
    tar_format: int = tarfile.GNU_FORMAT,
) -> Path:
    """A copy of `package` whose bundle another tool wrote: another order, other times
    and owners, no directory entries, `edit` applied to each member, `extra` added."""
    target.mkdir()
    (target / "manifest.json").write_bytes((package / "manifest.json").read_bytes())
    with (package / "bundle.tar").open("rb") as stream:
        with TarReader(stream, compressed=False) as reader:
            files = {m.path: (m.executable, reader.read(m)) for m in reader.members}
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w", format=tar_format) as archive:
        for path in order(list(files)):
            executable, data = files[path]
            info = tarfile.TarInfo(path)
            info.size, info.mode = len(data), 0o755 if executable else 0o644
            info.mtime, info.uid, info.gid = 1_700_000_000, 1000, 1000
            info.uname = info.gname = "someone"
            if edit is not None:
                edit(info)
            archive.addfile(info, io.BytesIO(data))
        for info, data in extra or []:
            archive.addfile(info, io.BytesIO(data) if data else None)
    data = raw.getvalue()
    name = "bundle.tar.gz" if compress else "bundle.tar"
    (target / name).write_bytes(gzip.compress(data) if compress else data)
    return target


# Deterministic bundles -----------------------------------------------------------------


def test_two_packs_give_equal_bytes_and_equal_digests(tmp_path: Path) -> None:
    one, two = pack(tmp_path, "one"), pack(tmp_path, "two")
    assert sorted(path.name for path in one.iterdir()) == [
        "bundle.tar",
        "manifest.json",
    ]
    for name in ("bundle.tar", "manifest.json"):
        assert (one / name).read_bytes() == (two / name).read_bytes()
    assert package_digest(one) == package_digest(two)
    compressed = pack(tmp_path, "gz", "--gzip")
    again = pack(tmp_path, "gz2", "--gzip")
    assert (compressed / "bundle.tar.gz").read_bytes() == (
        again / "bundle.tar.gz"
    ).read_bytes()
    # The compressed bundle holds the same content: the digest is the same.
    assert package_digest(compressed) == package_digest(one)


def test_the_bundle_is_in_the_deterministic_form(tmp_path: Path) -> None:
    package = pack(tmp_path, "one")
    with tarfile.open(package / "bundle.tar") as archive:
        members = archive.getmembers()
    assert [m.name for m in members] == sorted(m.name for m in members)
    assert [m.name for m in members] == ["host", "lib", "lib/data.txt", "ü.txt"]
    for member in members:
        assert member.type in (tarfile.REGTYPE, tarfile.DIRTYPE)
        assert (member.mtime, member.uid, member.gid) == (0, 0, 0)
        assert (member.uname, member.gname) == ("", "")
    modes = {m.name: m.mode for m in members}
    assert modes == {"host": 0o755, "lib": 0o755, "lib/data.txt": 0o644, "ü.txt": 0o644}


def test_the_digest_is_independent_of_the_tool_that_wrote_the_tar(
    tmp_path: Path,
) -> None:
    package = pack(tmp_path, "one")
    expected = package_digest(package)
    assert package_digest(other_writer(package, tmp_path / "gnu")) == expected
    assert (
        package_digest(
            other_writer(package, tmp_path / "ustar", tar_format=tarfile.USTAR_FORMAT)
        )
        == expected
    )
    assert (
        package_digest(other_writer(package, tmp_path / "gz", compress=True))
        == expected
    )
    # The digest is the framing of the content, not a hash of the tar's bytes.
    assert (
        expected
        != "sha256:" + hashlib.sha256((package / "bundle.tar").read_bytes()).hexdigest()
    )


def test_the_digest_frames_the_manifest_the_files_and_the_scenario(
    tmp_path: Path,
) -> None:
    """The package digest of S5 5.2.1 item 3, computed here independently."""
    package = pack(tmp_path, "p")
    scenario = package / "conformance.json"
    scenario.write_text('{"format": "awere.conformance-scenario"}')
    with (package / "conformance-objects.tar").open("xb") as stream:
        write_tar(stream, [Entry("sha256-ab", False, b"object")])

    def frame(digest: hashlib._Hash, path: str, executable: bool, data: bytes) -> None:
        name = path.encode()
        digest.update(len(name).to_bytes(8, "big") + name)
        digest.update(b"\x01" if executable else b"\x00")
        digest.update(len(data).to_bytes(8, "big") + data)

    digest = hashlib.sha256()
    data = (tmp_path / "dev" / "manifest.json").read_bytes()
    digest.update(len(data).to_bytes(8, "big") + data)
    frame(digest, "host", True, HOST.encode())
    frame(digest, "lib/data.txt", False, b"rows\n")
    frame(digest, "ü.txt", False, b"unicode\n")
    frame(digest, "/conformance.json", False, scenario.read_bytes())
    frame(digest, "/conformance-objects/sha256-ab", False, b"object")
    assert package_digest(tmp_path / "p") == f"sha256:{digest.hexdigest()}"


# Refusals -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "name", ["notes.txt", ".hidden", "awere-manifest.json", "code", "bundle.zip"]
)
def test_an_unknown_file_of_a_package_is_refused(tmp_path: Path, name: str) -> None:
    package = pack(tmp_path, "one")
    if name == "code":
        (package / name).mkdir()
    else:
        (package / name).write_text("x")
    with pytest.raises(PackageError) as raised:
        package_digest(package)
    assert raised.value.code == "package_entry_unknown" and name in raised.value.why
    with pytest.raises(PoolError) as imported:
        ComponentPool(tmp_path / "components").place(package)
    assert imported.value.code == "package_entry_unknown"


def test_a_package_has_one_bundle_a_manifest_and_objects_only_with_a_scenario(
    tmp_path: Path,
) -> None:
    package = pack(tmp_path, "one")
    (package / "bundle.tar.gz").write_bytes(gzip.compress(b""))
    with pytest.raises(PackageError, match="both bundles"):
        package_files(package)
    (package / "bundle.tar.gz").unlink()
    (package / "conformance-objects.tar").write_bytes(b"")
    with pytest.raises(PackageError, match="no conformance.json"):
        package_files(package)
    (package / "conformance-objects.tar").unlink()
    (package / "manifest.json").unlink()
    with pytest.raises(PackageError, match="no manifest.json"):
        package_files(package)
    with pytest.raises(PackageError) as source_directory:
        package_files(source(tmp_path / "source"))
    assert source_directory.value.code == "package_invalid"


def _link(kind: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo("link")
    info.type, info.linkname, info.mode = kind, "host", 0o644
    return info, b""


def _special(kind: bytes) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo("device")
    info.type, info.mode = kind, 0o644
    return info, b""


def _file(
    name: str, mode: int = 0o644, data: bytes = b"x"
) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.size, info.mode = len(data), mode
    return info, data


def _directory(name: str, mode: int = 0o755) -> tuple[tarfile.TarInfo, bytes]:
    info = tarfile.TarInfo(name)
    info.type, info.mode = tarfile.DIRTYPE, mode
    return info, b""


@pytest.mark.parametrize(
    ("extra", "match"),
    [
        ([_link(tarfile.SYMTYPE)], "link or a special entry"),
        ([_link(tarfile.LNKTYPE)], "link or a special entry"),
        ([_special(tarfile.CHRTYPE)], "link or a special entry"),
        ([_special(tarfile.FIFOTYPE)], "link or a special entry"),
        ([_file("/etc/passwd")], "absolute"),
        ([_file("../outside")], "'..'"),
        ([_file("lib/../host2")], "'..'"),
        ([_file("./lib/x")], "'.'"),
        ([_file("lib//x")], "empty"),
        ([_file("host")], "appears twice"),
        ([_file("lib")], "holds other entries"),
        ([_directory("lib"), _directory("lib")], "appears twice"),
        ([_file("x", 0o600)], "mode 0600"),
        ([_file("x", 0o4755)], "mode 4755"),
        ([_directory("empty")], "holds no file"),
        ([_directory("lib", 0o700)], "mode 0700"),
        ([_file("host/inner")], "holds other entries"),
    ],
)
def test_a_bundle_entry_outside_the_form_is_refused(
    tmp_path: Path, extra: list[tuple[tarfile.TarInfo, bytes]], match: str
) -> None:
    package = pack(tmp_path, "one")
    changed = other_writer(package, tmp_path / "changed", extra=extra)
    with pytest.raises(PackageError, match=match) as raised:
        package_digest(changed)
    assert raised.value.code == "bundle_entry_invalid"
    with pytest.raises(PoolError) as imported:
        ComponentPool(tmp_path / "components").place(changed)
    assert imported.value.code == "bundle_entry_invalid"
    assert not (tmp_path / "components").exists() or not any(
        (tmp_path / "components").iterdir()
    )


def test_a_file_that_is_no_tar_is_unreadable(tmp_path: Path) -> None:
    package = pack(tmp_path, "one")
    (package / "bundle.tar").write_bytes(b"not a tar at all" * 100)
    with pytest.raises(PackageError) as raised:
        package_digest(package)
    assert raised.value.code == "bundle_unreadable"


@pytest.mark.parametrize(
    "path", ["", "/a", "a/../b", "..", ".", "a//b", "a/", "a/./b", "a\0b"]
)
def test_unsafe_paths_are_not_bundle_paths(path: str) -> None:
    assert path_problem(path) is not None
    with pytest.raises(BundleError) as raised:
        write_tar(io.BytesIO(), [Entry(path, False, b"")])
    assert raised.value.code == "bundle_entry_invalid"


def test_the_writer_refuses_duplicates_and_a_file_that_is_also_a_directory() -> None:
    for entries in (
        [Entry("a", False, b""), Entry("a", True, b"")],
        [Entry("a", False, b""), Entry("a/b", False, b"")],
    ):
        with pytest.raises(BundleError):
            write_tar(io.BytesIO(), entries)
    assert path_problem("a/b.c d/é") is None


def test_a_link_in_a_source_is_refused_by_both_pack_routes(tmp_path: Path) -> None:
    from awere.base.tar import source_entries

    root = source(tmp_path / "src")
    (root / "lib" / "link").symlink_to(root / "host")
    with pytest.raises(BundleError) as raised:
        source_entries(root)
    assert raised.value.code == "source_link_present"
    os.unlink(root / "lib" / "link")
    os.mkfifo(root / "pipe")
    with pytest.raises(BundleError) as special:
        source_entries(root)
    assert special.value.code == "source_link_present"
