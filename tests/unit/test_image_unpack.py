"""The layer unpacker against hostile archives: every unpacking rule of S9 9.4.9 has a test that
tries to break it (and checks that a victim outside the root is untouched)."""

from __future__ import annotations

import os
import stat
import tarfile
import zlib
from pathlib import Path

import pytest

from awere.base.refusal import Refused
from awere.image.stream import Budget
from awere.image.unpack import Unpacker, normalise, remove_tree
from tests.support.image_fixtures import (
    M,
    directory,
    end,
    file,
    gz,
    hardlink,
    pad,
    pax_path,
    raw_header,
    symlink,
    tar_bytes,
)


def unpack(
    tmp_path: Path,
    *layers: bytes,
    kind: str = "tar",
    max_bytes: int = 1 << 30,
    max_entries: int = 10_000,
) -> tuple[Path, Unpacker]:
    root = tmp_path / "root"
    root.mkdir(exist_ok=True)
    unpacker = Unpacker(os.fsencode(root), Budget(max_bytes, max_entries))
    with unpacker:
        for layer in layers:
            with (tmp_path / "layer").open("w+b") as stream:
                stream.write(layer)
                stream.seek(0)
                unpacker.apply_layer(stream, kind)
        unpacker.add_mount_points()
    return root, unpacker


def refused(tmp_path: Path, *layers: bytes, code: str, **options: object) -> None:
    with pytest.raises(Refused) as caught:
        unpack(tmp_path, *layers, **options)  # ty: ignore[invalid-argument-type]
    assert caught.value.refusals[0].code == code


@pytest.fixture
def victim(tmp_path: Path) -> Path:
    """A host directory with a file that no layer may touch."""
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "victim").write_text("secret")
    (outside / "victim").chmod(0o644)
    return outside


def intact(victim: Path) -> None:
    assert sorted(p.name for p in victim.iterdir()) == ["victim"]
    assert (victim / "victim").read_text() == "secret"
    assert stat.S_IMODE((victim / "victim").stat().st_mode) == 0o644


# -- ordinary content ------------------------------------------------------------------


def test_ordinary_layers_unpack_with_modes_links_and_mount_points(
    tmp_path: Path,
) -> None:
    layer = tar_bytes(
        [
            directory("usr/", 0o755),
            file("usr/bin/tool", b"#!/bin/sh\n", 0o755),
            file("etc/conf", b"a=1", 0o640, mtime=1_600_000_000),
            symlink("bin", "usr/bin"),
            symlink("abs", "/etc/conf"),
            hardlink("etc/conf2", "etc/conf"),
        ]
    )
    root, unpacker = unpack(tmp_path, layer)
    assert (root / "usr/bin/tool").read_bytes() == b"#!/bin/sh\n"
    assert stat.S_IMODE((root / "usr/bin/tool").stat().st_mode) == 0o755
    assert stat.S_IMODE((root / "etc/conf").stat().st_mode) == 0o640
    assert (root / "etc/conf").stat().st_mtime == 1_600_000_000
    assert os.readlink(root / "bin") == "usr/bin"
    assert os.readlink(root / "abs") == "/etc/conf"
    assert (root / "etc/conf").samefile(root / "etc/conf2")
    for name in ("awere", "proc", "dev", "tmp"):
        assert (root / name).is_dir() and not os.listdir(root / name)
    assert stat.S_IMODE((root / "tmp").stat().st_mode) == 0o1777
    assert unpacker.stats.entries == 6


def test_later_layers_replace_earlier_ones(tmp_path: Path) -> None:
    one = tar_bytes(
        [
            file("a/f", b"1"),
            file("a/g", b"1"),
            file("d/inner", b"1"),
            file("x", b"file"),
            symlink("l", "a"),
        ]
    )
    two = tar_bytes(
        [
            file("a/f", b"2"),
            file("d", b"now a file"),
            directory("x"),
            file("x/y", b"in dir"),
            file("l", b"a file over a link"),
        ]
    )
    root, _ = unpack(tmp_path, one, two)
    assert (root / "a/f").read_bytes() == b"2"
    assert (root / "a/g").read_bytes() == b"1"
    assert (root / "d").read_bytes() == b"now a file"
    assert (root / "x/y").read_bytes() == b"in dir"
    assert (root / "l").read_bytes() == b"a file over a link"


def test_compressed_layer_with_several_members(tmp_path: Path) -> None:
    first = raw_header(b"one", size=1) + pad(b"1")
    second = raw_header(b"two", size=1) + pad(b"2") + end()
    root, _ = unpack(tmp_path, gz(first) + gz(second), kind="gzip")
    assert (root / "one").read_bytes() == b"1" and (root / "two").read_bytes() == b"2"


def test_unreadable_directories_are_walkable_and_removable(tmp_path: Path) -> None:
    layer = tar_bytes([directory("closed", 0), file("closed/inner", b"1", 0)])
    root, _ = unpack(tmp_path, layer)
    assert stat.S_IMODE((root / "closed").stat().st_mode) == 0o700
    fd = os.open(root.parent, os.O_RDONLY)
    remove_tree(b"root", fd)
    os.close(fd)
    assert not root.exists()


# -- paths -----------------------------------------------------------------------------


def test_paths_are_normalised() -> None:
    assert normalise(b"./a//b/./c/") == (b"a", b"b", b"c")
    assert normalise(b"/abs/x") == (b"abs", b"x")
    assert normalise(b"a/b/../c") == (b"a", b"c")
    assert normalise(b".") == ()


def test_odd_names_land_inside_the_root(tmp_path: Path, victim: Path) -> None:
    layer = tar_bytes(
        [file("/abs/x", b"1"), file("./y//z", b"2"), file("a/../b", b"3")]
    )
    root, _ = unpack(tmp_path, layer)
    assert (root / "abs/x").read_bytes() == b"1"
    assert (root / "y/z").read_bytes() == b"2"
    assert (root / "b").read_bytes() == b"3"
    intact(victim)


@pytest.mark.parametrize("name", ["../escape", "a/../../escape", "/../escape", ".."])
def test_dotdot_out_of_the_root_is_refused(tmp_path: Path, name: str) -> None:
    refused(tmp_path, tar_bytes([file(name)]), code="image_layer_unsafe")
    assert not (tmp_path / "escape").exists()


def test_nul_in_a_name_is_refused(tmp_path: Path) -> None:
    refused(tmp_path, pax_path(b"fine\0../../escape"), code="image_layer_unsafe")


def test_the_root_cannot_be_a_file(tmp_path: Path) -> None:
    refused(tmp_path, tar_bytes([file("./")]), code="image_layer_unsafe")


def test_long_names_and_deep_paths_are_refused(tmp_path: Path) -> None:
    refused(tmp_path, tar_bytes([file("a" * 300)]), code="image_layer_malformed")
    refused(
        tmp_path,
        tar_bytes([file("/".join(["d"] * 250) + "/f")]),
        code="image_layer_malformed",
    )
    refused(
        tmp_path,
        tar_bytes([file("/".join(["d" * 100] * 50) + "/f")]),
        code="image_layer_malformed",
    )


# -- symbolic links on the way ---------------------------------------------------------


@pytest.mark.parametrize("target", ["{outside}", "../outside", "../../outside", "."])
def test_a_symlink_is_never_followed_by_a_later_entry(
    tmp_path: Path, victim: Path, target: str
) -> None:
    link = target.format(outside=victim)
    layer = tar_bytes([symlink("evil", link), file("evil/planted", b"x")])
    refused(tmp_path, layer, code="image_layer_unsafe")
    intact(victim)


def test_a_symlink_from_an_earlier_layer_is_not_followed_either(
    tmp_path: Path, victim: Path
) -> None:
    one = tar_bytes([symlink("evil", str(victim))])
    two = tar_bytes([file("evil/planted", b"x")])
    refused(tmp_path, one, two, code="image_layer_unsafe")
    intact(victim)


def test_a_directory_entry_over_a_symlink_replaces_the_link(
    tmp_path: Path, victim: Path
) -> None:
    layer = tar_bytes([symlink("evil", str(victim)), directory("evil", 0o700)])
    root, _ = unpack(tmp_path, layer)
    assert (root / "evil").is_dir() and not (root / "evil").is_symlink()
    intact(victim)


def test_a_file_entry_over_a_symlink_replaces_the_link_not_its_target(
    tmp_path: Path, victim: Path
) -> None:
    layer = tar_bytes([symlink("evil", str(victim / "victim")), file("evil", b"mine")])
    root, _ = unpack(tmp_path, layer)
    assert (root / "evil").read_bytes() == b"mine"
    intact(victim)


def test_a_file_in_the_path_is_refused(tmp_path: Path) -> None:
    refused(tmp_path, tar_bytes([file("f"), file("f/g")]), code="image_layer_unsafe")


# -- hard links ------------------------------------------------------------------------


@pytest.mark.parametrize(
    "target", ["{outside}/victim", "/etc/passwd", "../outside/victim"]
)
def test_a_hard_link_to_a_host_file_is_refused(
    tmp_path: Path, victim: Path, target: str
) -> None:
    layer = tar_bytes([hardlink("stolen", target.format(outside=victim))])
    refused(tmp_path, layer, code="image_layer_unsafe")
    intact(victim)
    assert (victim / "victim").stat().st_nlink == 1


@pytest.mark.parametrize(
    "members",
    [
        [symlink("s", "/etc/passwd"), hardlink("h", "s")],
        [directory("d"), hardlink("h", "d")],
        [hardlink("h", "missing")],
        [hardlink("h", "")],
        [symlink("via", "/etc"), hardlink("h", "via/passwd")],
    ],
)
def test_a_hard_link_needs_a_regular_file_found_by_the_walk(
    tmp_path: Path, members: list[M]
) -> None:
    refused(tmp_path, tar_bytes(members), code="image_layer_unsafe")


def test_an_absolute_hard_link_source_is_read_in_the_root(tmp_path: Path) -> None:
    layer = tar_bytes([file("etc/passwd", b"inside"), hardlink("copy", "/etc/passwd")])
    root, _ = unpack(tmp_path, layer)
    assert (root / "copy").read_bytes() == b"inside"
    assert (root / "copy").samefile(root / "etc/passwd")


def test_a_hard_link_to_a_setuid_file_shares_the_stripped_mode(tmp_path: Path) -> None:
    layer = tar_bytes([file("su", b"x", 0o4755), hardlink("su2", "su")])
    root, _ = unpack(tmp_path, layer)
    assert stat.S_IMODE((root / "su2").stat().st_mode) == 0o755


# -- whiteouts -------------------------------------------------------------------------


def test_whiteouts_delete_what_lower_layers_made(tmp_path: Path) -> None:
    one = tar_bytes(
        [
            file("a/x"),
            file("a/y"),
            file("b"),
            file("tree/deep/f"),
            file("o/old1"),
            file("o/old2"),
        ]
    )
    two = tar_bytes(
        [
            file("a/.wh.x", b""),
            file(".wh.b", b""),
            file(".wh.tree", b""),
            file("o/new"),
            file("o/.wh..wh..opq", b""),
            file(".wh.never-existed", b""),
            file(".wh..wh.plnk", b""),
        ]
    )
    root, unpacker = unpack(tmp_path, one, two)
    assert sorted(p.name for p in (root / "a").iterdir()) == ["y"]
    assert not (root / "b").exists() and not (root / "tree").exists()
    assert sorted(p.name for p in (root / "o").iterdir()) == ["new"]
    assert not any(p.name.startswith(".wh.") for p in root.rglob("*"))
    assert unpacker.stats.whiteouts == 5


def test_a_whiteout_does_not_delete_what_its_own_layer_made(tmp_path: Path) -> None:
    layer = tar_bytes(
        [file("a/x", b"new"), file("a/.wh.x", b""), file("a/.wh..wh..opq", b"")]
    )
    root, _ = unpack(tmp_path, layer)
    assert (root / "a/x").read_bytes() == b"new"


def test_a_whiteout_cannot_walk_through_a_symlink(tmp_path: Path, victim: Path) -> None:
    one = tar_bytes([symlink("s", str(victim))])
    two = tar_bytes([file("s/.wh.victim", b"")])
    refused(tmp_path, one, two, code="image_layer_unsafe")
    intact(victim)


def test_an_opaque_marker_cannot_walk_through_a_symlink(
    tmp_path: Path, victim: Path
) -> None:
    one = tar_bytes([symlink("s", str(victim))])
    two = tar_bytes([file("s/.wh..wh..opq", b"")])
    refused(tmp_path, one, two, code="image_layer_unsafe")
    intact(victim)


def test_a_whiteout_of_a_symlink_removes_the_link_only(
    tmp_path: Path, victim: Path
) -> None:
    one = tar_bytes([symlink("s", str(victim))])
    two = tar_bytes([file(".wh.s", b"")])
    root, _ = unpack(tmp_path, one, two)
    assert not os.path.lexists(root / "s")
    intact(victim)


def test_a_whiteout_that_escapes_with_dotdot_is_refused(tmp_path: Path) -> None:
    refused(tmp_path, tar_bytes([file("../.wh.x", b"")]), code="image_layer_unsafe")


def test_an_empty_whiteout_name_is_refused(tmp_path: Path) -> None:
    refused(tmp_path, tar_bytes([file(".wh.", b"")]), code="image_layer_malformed")


# -- ownership, privilege, devices -----------------------------------------------------


def test_ownership_is_flattened_to_the_user(tmp_path: Path) -> None:
    layer = tar_bytes(
        [file("f", uid=1234, gid=4321), M("d", tarfile.DIRTYPE, uid=77, gid=77)]
    )
    root, _ = unpack(tmp_path, layer)
    for name in ("f", "d"):
        info = (root / name).lstat()
        assert (info.st_uid, info.st_gid) == (os.getuid(), os.getgid())


def test_privilege_bits_are_dropped(tmp_path: Path) -> None:
    layer = tar_bytes(
        [
            file("suid", b"x", 0o4755),
            file("sgid", b"x", 0o2755),
            file("both", b"x", 0o6777),
            file("sticky", b"x", 0o1644),
            directory("gdir", 0o2775),
            directory("tdir", 0o1777),
            directory("sdir", 0o4755),
        ]
    )
    root, unpacker = unpack(tmp_path, layer)
    mode = lambda name: stat.S_IMODE((root / name).stat().st_mode)  # noqa: E731
    assert mode("suid") == 0o755 and mode("sgid") == 0o755 and mode("both") == 0o777
    assert mode("sticky") == 0o644
    assert mode("gdir") == 0o775 and mode("sdir") == 0o755
    assert mode("tdir") == 0o1777
    assert unpacker.stats.dropped_privilege_bits == 5


def test_devices_and_fifos_are_skipped(tmp_path: Path) -> None:
    layer = tar_bytes(
        [
            M("dev/null", tarfile.CHRTYPE),
            M("dev/sda", tarfile.BLKTYPE),
            M("pipe", tarfile.FIFOTYPE),
            file("kept"),
        ]
    )
    root, unpacker = unpack(tmp_path, layer)
    assert not (root / "dev/null").exists() and not (root / "pipe").exists()
    assert not (root / "dev/sda").exists()
    assert (root / "kept").exists() and unpacker.stats.skipped_devices == 3


def test_no_extended_attributes_are_applied(tmp_path: Path) -> None:
    out = tmp_path / "xattr.tar"
    info = tarfile.TarInfo("ping")
    info.pax_headers = {"SCHILY.xattr.security.capability": "\x01\x00"}
    with tarfile.open(out, "w", format=tarfile.PAX_FORMAT) as archive:
        archive.addfile(info)
    root, _ = unpack(tmp_path, out.read_bytes())
    assert (root / "ping").exists()
    assert "security.capability" not in os.listxattr(root / "ping")


# -- mount points ----------------------------------------------------------------------


def test_mount_points_keep_a_directory_and_replace_anything_else(
    tmp_path: Path, victim: Path
) -> None:
    layer = tar_bytes(
        [
            file("tmp/keep", b"1"),
            symlink("proc", str(victim)),
            file("dev", b"a file"),
            file("awere", b"a file"),
        ]
    )
    root, _ = unpack(tmp_path, layer)
    assert (root / "tmp/keep").exists()
    for name in ("proc", "dev", "awere"):
        assert (root / name).is_dir() and not (root / name).is_symlink()
    intact(victim)


def test_the_root_always_has_a_var_tmp_mount_point(tmp_path: Path) -> None:
    """Unpack supplies a sticky `/var/tmp` and preserves any existing contents."""
    root, _ = unpack(tmp_path, tar_bytes([file("usr/x", b"1")]))
    assert (root / "var/tmp").is_dir() and not os.listdir(root / "var/tmp")
    assert stat.S_IMODE((root / "var/tmp").stat().st_mode) == 0o1777
    kept = tmp_path / "kept"
    kept.mkdir()
    root, _ = unpack(kept, tar_bytes([file("var/tmp/keep", b"1")]))
    assert (root / "var/tmp/keep").exists()
    linked = tmp_path / "linked"
    linked.mkdir()
    root, _ = unpack(linked, tar_bytes([symlink("var", "usr/var")]))
    assert os.readlink(root / "var") == "usr/var"


# -- limits and malformed archives -----------------------------------------------------


def test_total_size_is_limited(tmp_path: Path) -> None:
    layer = tar_bytes([file("big", bytes(3 << 20))])
    refused(tmp_path, layer, code="image_too_large", max_bytes=1 << 20)


def test_size_is_counted_across_layers(tmp_path: Path) -> None:
    layer = tar_bytes([file("big", bytes(600_000))])
    refused(tmp_path, layer, layer, code="image_too_large", max_bytes=1_000_000)


def test_a_compression_bomb_stops_at_the_limit(tmp_path: Path) -> None:
    compressor = zlib.compressobj(9, zlib.DEFLATED, 31)
    bomb = compressor.compress(raw_header(b"zeros", size=1 << 30))
    for _ in range(1024):
        bomb += compressor.compress(bytes(1 << 20))
    bomb += compressor.flush()
    assert len(bomb) < 4 << 20
    refused(tmp_path, bomb, kind="gzip", code="image_too_large", max_bytes=8 << 20)
    assert not (tmp_path / "root" / "zeros").exists()  # rejected during the scan


def test_the_entry_count_is_limited(tmp_path: Path) -> None:
    layer = tar_bytes([file(f"f{i}", b"") for i in range(50)])
    refused(tmp_path, layer, code="image_too_large", max_entries=10)


def test_bad_gzip_is_refused(tmp_path: Path) -> None:
    refused(
        tmp_path,
        gz(tar_bytes([file("f")]))[:-9],
        kind="gzip",
        code="image_layer_malformed",
    )
    refused(tmp_path, b"not gzip at all", kind="gzip", code="image_layer_malformed")


def test_a_bad_checksum_is_refused(tmp_path: Path) -> None:
    refused(
        tmp_path,
        raw_header(b"f", checksum_ok=False) + end(),
        code="image_layer_malformed",
    )


def test_a_truncated_member_is_refused(tmp_path: Path) -> None:
    layer = raw_header(b"f", size=5000) + b"short"
    refused(tmp_path, layer, code="image_layer_malformed")


def test_sparse_and_unknown_types_are_refused(tmp_path: Path) -> None:
    refused(
        tmp_path,
        raw_header(b"f", kind=b"S", size=0) + end(),
        code="image_layer_malformed",
    )
    refused(tmp_path, raw_header(b"f", kind=b"M") + end(), code="image_layer_malformed")


def test_a_directory_with_a_size_is_refused(tmp_path: Path) -> None:
    refused(
        tmp_path,
        raw_header(b"d/", kind=b"5", size=512) + pad(b"x") + end(),
        code="image_layer_malformed",
    )


def test_a_huge_extended_header_is_refused_without_reading_it(tmp_path: Path) -> None:
    refused(
        tmp_path,
        raw_header(b"PaxHeader", kind=b"x", size=2 << 30) + end(),
        code="image_layer_malformed",
    )
    refused(
        tmp_path,
        raw_header(b"LongLink", kind=b"L", size=2 << 30) + end(),
        code="image_layer_malformed",
    )


def test_a_long_gnu_name_is_read_and_checked_like_any_other(tmp_path: Path) -> None:
    name = b"../" * 3 + b"x" * 150
    body = name + b"\0"
    layer = (
        raw_header(b"././@LongLink", kind=b"L", size=len(body))
        + pad(body)
        + raw_header(b"short")
        + end()
    )
    refused(tmp_path, layer, code="image_layer_unsafe")


def test_pax_paths_and_sizes_are_honoured(tmp_path: Path) -> None:
    root, _ = unpack(tmp_path, pax_path(b"deep/er/file"))
    assert (root / "deep/er/file").exists()


def test_a_tar_with_no_end_marker_and_trailing_padding_reads(tmp_path: Path) -> None:
    layer = raw_header(b"f", size=1) + pad(b"1")
    root, _ = unpack(tmp_path, layer)
    assert (root / "f").read_bytes() == b"1"


def test_gnu_format_reads(tmp_path: Path) -> None:
    layer = tar_bytes([file("f" * 120, b"1")], fmt=tarfile.GNU_FORMAT)
    root, _ = unpack(tmp_path, layer)
    assert (root / ("f" * 120)).read_bytes() == b"1"


def test_a_directory_replaced_by_a_symlink_in_one_layer_is_not_walked(
    tmp_path: Path, victim: Path
) -> None:
    layer = tar_bytes([file("d/f"), symlink("d", str(victim)), file("d/planted", b"x")])
    refused(tmp_path, layer, code="image_layer_unsafe")
    intact(victim)


def test_a_directory_removed_by_a_whiteout_is_not_written_through_a_stale_handle(
    tmp_path: Path,
) -> None:
    layer = tar_bytes([file("a/b/f"), file("a/.wh.b", b""), file("a/b/g")])
    root, _ = unpack(tmp_path, layer)
    assert sorted(p.name for p in (root / "a/b").iterdir()) == ["f", "g"]


def test_sparse_files_are_refused(tmp_path: Path) -> None:
    body = b" GNU.sparse.major=1\n"
    record = b"%d" % (len(body) + 2) + body
    assert len(record) == len(body) + 2
    layer = (
        raw_header(b"PaxHeader", b"x", len(record))
        + pad(record)
        + raw_header(b"sparse", size=0)
        + end()
    )
    refused(tmp_path, layer, code="image_layer_malformed")


def test_the_prefix_field_is_read_for_posix_headers_only(tmp_path: Path) -> None:
    posix = bytearray(raw_header(b"name"))
    posix[345:350] = b"inner"
    gnu = bytearray(raw_header(b"gnu"))
    gnu[257:265] = b"ustar  \0"
    gnu[345:356] = b"12345674321"  # a GNU header keeps other fields here
    for block in (posix, gnu):
        block[148:156] = b" " * 8
        block[148:156] = b"%06o\0 " % sum(block)
    root, _ = unpack(tmp_path, bytes(posix) + bytes(gnu) + end())
    assert (root / "inner/name").exists() and (root / "gnu").exists()


def test_a_directory_that_cannot_be_written_is_a_refusal_not_a_crash(
    tmp_path: Path,
) -> None:
    from awere.image.store import Store

    blocked = tmp_path / "blocked"
    blocked.write_text("a file where the store should be")
    with pytest.raises(Refused) as caught:
        with Store(blocked / "images").workspace():
            pass
    assert caught.value.refusals[0].code == "image_store_unwritable"


@pytest.mark.parametrize("name", [b"", b".", b"..", b"a/b", b"/a", b"a\0b"])
def test_single_child_guards_precede_all_filesystem_access(
    monkeypatch, name: bytes
) -> None:
    from unittest.mock import Mock

    from awere.image import unpack as module

    fake = Mock()
    monkeypatch.setattr(module, "os", fake)
    unpacker = Unpacker(b"unused", Budget(10000, 10))
    marker = b".wh." + name
    for operation in (
        lambda: unpacker._whiteout((b"sub", marker), marker),
        lambda: remove_tree(name, 42),
        lambda: unpacker._directory((name,), True),
        lambda: unpacker._mount_point(name, 42),
        lambda: unpacker._file(name, 42, Mock()),
        lambda: unpacker._directory_entry(name, 42, Mock()),
        lambda: unpacker._symlink(name, 42, Mock(linkname=b"target")),
        lambda: unpacker._hardlink(name, 42, Mock(linkname=b"target")),
    ):
        with pytest.raises(Refused):
            operation()
        assert not fake.mock_calls


@pytest.mark.parametrize("marker", ["etc/.wh..wh..opq", "etc/.wh.conf"])
@pytest.mark.parametrize("position", range(3))
def test_whiteout_removes_only_lower_descendants(
    tmp_path: Path, marker: str, position: int
) -> None:
    upper = [file("etc/conf/current"), file("etc/conf/deeper/new")]
    upper.insert(position, file(marker, b""))
    lower = [file("etc/conf/previous"), file("etc/conf/deeper/old")]
    root, _ = unpack(tmp_path, tar_bytes(lower), tar_bytes(upper))
    assert sorted(str(p.relative_to(root)) for p in root.rglob("*") if p.is_file()) == [
        "etc/conf/current",
        "etc/conf/deeper/new",
    ]


def test_extension_whiteouts_are_validated_without_lookups(monkeypatch) -> None:
    from io import BytesIO
    from unittest.mock import Mock

    from awere.image import unpack as module

    fake = Mock()
    monkeypatch.setattr(module, "os", fake)
    name = b"sub/.wh...\0"
    gnu = (
        raw_header(b"LongLink", kind=b"L", size=len(name))
        + pad(name)
        + raw_header(b"short")
        + end()
    )
    for data in [gnu, pax_path(name[:-1])]:
        with pytest.raises(Refused):
            Unpacker(b"unused", Budget(100000, 10)).apply_layer(BytesIO(data), "tar")
        assert not fake.mock_calls


def test_sif_symlink_target_cannot_be_truncated_by_tar() -> None:
    from io import BytesIO

    from awere.image import sif

    data = b"link S 1 777 0 0 target\0other\n#\n# START OF DATA - DO NOT MODIFY\n#\n"
    with pytest.raises(Refused):
        sif._listing(BytesIO(data), Budget(1000, 10))


@pytest.mark.parametrize("reverse", [True, False])
def test_parent_whiteout_precedes_nested_markers(tmp_path: Path, reverse: bool) -> None:
    markers = [file(".wh.conf", b""), file("conf/.wh..wh..opq", b"")]
    if reverse:
        markers.reverse()
    root, _ = unpack(
        tmp_path,
        tar_bytes([file("conf")]),
        tar_bytes([*markers, file("conf/current", b"new")]),
    )
    assert (root / "conf/current").read_bytes() == b"new"


def test_layer_zero_padding_cannot_hide_a_later_member() -> None:
    from io import BytesIO

    from awere.image.stream import CHUNK, Decompressed

    data = gz(b"first") + bytes(2 * CHUNK) + gz(b"second")
    stream = Decompressed(BytesIO(data), "gzip", Budget(100, 1))
    assert b"".join(iter(stream.read, b"")) == b"firstsecond"
