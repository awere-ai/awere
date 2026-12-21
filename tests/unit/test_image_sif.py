"""SIF conversion through the same verified image import and unpack path."""

from __future__ import annotations

import io
import json
import os
import struct
import tarfile
from pathlib import Path

import pytest

from awere.base.refusal import Refused
from awere.cli import main
from awere.image import sif
from awere.image.operations import import_file
from awere.image.store import Store
from awere.image.stream import Budget
from awere.sandbox.apptainer import _check_root
from tests.support.cli_documents import check
from tests.support.sif_fixtures import (
    RUNTIME_SCRIPTS,
    build_sif,
    environment,
    needs_squashfs,
    runtime_scripts,
    write_sif,
)

pytestmark = needs_squashfs


@pytest.fixture
def root(tmp_path: Path) -> Path:
    root = tmp_path / "root"
    root.mkdir(mode=0o755)
    (root / "hello").write_bytes(b"hello\n")
    (root / "hello").chmod(0o4755)
    for name in ("proc", "sys", "dev", "etc"):
        (root / name).mkdir(mode=0o755)
    for name in ("hosts", "resolv.conf"):
        (root / "etc" / name).touch(mode=0o644)
    environment(root, '#!/bin/sh\nexport A="one"\nexport B=two\n')
    runtime_scripts(root)
    return root


def config(info) -> dict:
    return json.loads((info.path / "config.json").read_bytes())


def test_digest_rebuilt_sif_and_metadata_are_stable(root: Path, tmp_path: Path) -> None:
    store = Store(tmp_path / "store")
    path = build_sif(root, tmp_path / "first.any-extension")
    info, added = import_file(store, path)
    assert added and info.source == "sif"
    assert (info.os, info.architecture, info.layers) == ("linux", "amd64", 1)
    again, added = import_file(store, path)
    assert not added and again.digest == info.digest
    rebuilt = build_sif(root, tmp_path / "rebuilt.sif", stamp=2)
    assert rebuilt.read_bytes() != path.read_bytes()
    other, added = import_file(Store(tmp_path / "other"), rebuilt)
    assert added and other.digest == info.digest
    assert (
        info.digest
        == "sha256:a05d4219186615871ccd07ddd780edd857598578639653aaf0eefb4f588fa718"
    )
    assert "created" not in config(info) and "history" not in config(info)
    assert sorted(config(info)["config"]["Env"]) == ["A=one", "B=two"]
    assert not list(tmp_path.glob(".sif-*"))
    assert not list(store.root.glob(".tmp-*"))
    assert not os.path.lexists(info.path / "rootfs/.singularity.d")
    assert (info.path / "rootfs/etc/hosts").read_bytes() == b""


def test_tar_preserves_metadata_and_sorted_entries(root: Path, tmp_path: Path) -> None:
    path = build_sif(root, tmp_path / "image.sif")
    work = tmp_path / "work"
    work.mkdir(mode=0o700)
    layout = sif.convert(
        path,
        work,
        environment=(),
        no_image_environment=False,
        max_bytes=1 << 20,
        max_entries=100,
    )
    blobs = layout / "blobs/sha256"
    manifest = json.loads(
        (
            blobs
            / json.loads((layout / "index.json").read_text())["manifests"][0]["digest"][
                7:
            ]
        ).read_text()
    )
    layer = blobs / manifest["layers"][0]["digest"][7:]
    with tarfile.open(layer) as archive:
        entries = archive.getmembers()
    names = [entry.name for entry in entries]
    assert names == sorted(names)
    assert names == [
        ".",
        "dev",
        "etc",
        "etc/hosts",
        "etc/resolv.conf",
        "hello",
        "proc",
        "sys",
    ]
    assert all(
        (e.uid, e.gid, e.uname, e.gname, e.mtime) == (0, 0, "", "", 1234567890)
        for e in entries
    )
    assert next(e for e in entries if e.name == "hello").mode == 0o4755
    assert not any(e.pax_headers for e in entries)


def test_env_forms_order_overrides_and_no_default_path(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    environment(
        root,
        'export A="${A:-"three"}"\nexport C="${C:-four}"\nexport EMPTY=""\nexport EQ=a=b\n',
        "90-environment.sh",
    )
    monkeypatch.setenv("A", "host-must-not-leak")
    path = build_sif(root, tmp_path / "image")
    info, _ = import_file(
        Store(tmp_path / "store"), path, environment=("C=flag", "D=a=b", "C=last")
    )
    assert config(info)["config"]["Env"] == [
        "A=three",
        "B=two",
        "C=last",
        "D=a=b",
        "EMPTY=",
        "EQ=a=b",
    ]
    info, _ = import_file(
        Store(tmp_path / "clean"),
        path,
        environment=("PATH=/bin",),
        no_image_environment=True,
    )
    assert config(info)["config"]["Env"] == ["PATH=/bin"]


@pytest.mark.parametrize(
    "line",
    [
        "echo dangerous",
        "export A=$HOME",
        'export A="$(touch /bad)"',
        "export A=ok;true",
        "export A='literal'",
        'export A="${B:-x}"',
    ],
)
def test_unsupported_environment_names_file_and_line(
    root: Path, tmp_path: Path, line: str
) -> None:
    environment(root, "# comment\n" + line + "\n", "90-environment.sh")
    path = build_sif(root, tmp_path / "image")
    store = Store(tmp_path / "store")
    with pytest.raises(Refused) as error:
        import_file(store, path)
    refusal = error.value.refusals[0]
    assert refusal.code == "image_environment_unsupported"
    assert "/.singularity.d/env/90-environment.sh:2" in refusal.why
    assert "%environment" in refusal.fix and "--env" in refusal.fix
    info, _ = import_file(store, path, no_image_environment=True, environment=("X=1",))
    assert config(info)["config"]["Env"] == ["X=1"]
    assert not list(tmp_path.glob(".sif-*"))


def test_apptainer_runtime_scripts_are_skipped_by_name(
    root: Path, tmp_path: Path
) -> None:
    names = sorted(script.name for script in RUNTIME_SCRIPTS.iterdir())
    assert names == [
        "01-base.sh",
        "94-appsbase.sh",
        "95-apps.sh",
        "99-base.sh",
        "99-runtimevars.sh",
    ]
    # The real scripts are shell code that the export rules would refuse.
    assert "PS1=" in (root / ".singularity.d/env/99-base.sh").read_text()
    store = Store(tmp_path / "store")
    info, _ = import_file(store, build_sif(root, tmp_path / "real"))
    assert config(info)["config"]["Env"] == ["A=one", "B=two"]
    # Skipping is by name: not even a plain export there enters Env.
    for name in names:
        environment(root, "export LEAK=1\n", name)
    other, _ = import_file(store, build_sif(root, tmp_path / "exports"))
    assert other.digest == info.digest


@pytest.mark.parametrize(
    "name", ["10-docker.sh", "50-site.sh", "91-environment.sh", "99-base.sh.sh"]
)
def test_other_environment_scripts_refuse_naming_the_file(
    root: Path, tmp_path: Path, name: str
) -> None:
    environment(root, "# only a comment\n", name)
    path = build_sif(root, tmp_path / "image")
    store = Store(tmp_path / "store")
    with pytest.raises(Refused) as error:
        import_file(store, path)
    refusal = error.value.refusals[0]
    assert refusal.code == "image_environment_unsupported"
    assert refusal.why.startswith(f"/.singularity.d/env/{name}: ")
    assert "--env" in refusal.fix
    info, _ = import_file(store, path, no_image_environment=True, environment=("X=1",))
    assert config(info)["config"]["Env"] == ["X=1"]


@pytest.mark.parametrize(
    "parts,code",
    [
        ((), "image_source_invalid"),
        (((1, 2), (1, 2)), "image_source_invalid"),
        (((1, 1),), "image_source_invalid"),
        (((5, 2),), "image_unsupported"),
        (((6, 2),), "image_unsupported"),
        (((2, 2),), "image_unsupported"),
        (((1, 2), (1, 4)), "image_unsupported"),
    ],
)
def test_partition_refusals(
    tmp_path: Path, parts: tuple[tuple[int, int], ...], code: str
) -> None:
    path = write_sif(tmp_path / "image", partitions=parts)
    with pytest.raises(Refused) as error:
        import_file(Store(tmp_path / "store"), path)
    assert error.value.refusals[0].code == code


@pytest.mark.parametrize(
    "arch,expected", [(b"02\0", "amd64"), (b"04\0", "arm64"), (b"12\0", "riscv64")]
)
def test_partition_architecture(tmp_path: Path, arch: bytes, expected: str) -> None:
    superblock = bytearray(96)
    superblock[:4] = b"hsqs"
    struct.pack_into("<Q", superblock, 40, 96)
    path = write_sif(tmp_path / "image", bytes(superblock), arch=arch)
    assert sif.partition(path) == (4096, expected)


@pytest.mark.parametrize(
    "change", ["truncated", "table", "object", "version", "unknown-arch"]
)
def test_malformed_header_or_descriptor(tmp_path: Path, change: str) -> None:
    path = write_sif(tmp_path / "image")
    raw = bytearray(path.read_bytes())
    if change == "truncated":
        raw = raw[:50]
    elif change == "table":
        struct.pack_into("<q", raw, 96, -1)
    elif change == "object":
        struct.pack_into("<q", raw, 128 + 17, -1)
    elif change == "version":
        raw[42:45] = b"99\0"
    else:
        raw[128 + 201 + 8 : 128 + 201 + 11] = b"99\0"
    path.write_bytes(raw)
    with pytest.raises(Refused) as error:
        import_file(Store(tmp_path / "store"), path)
    assert error.value.refusals[0].code in ("image_source_invalid", "image_unsupported")


@pytest.mark.parametrize("version", [None, "4.4", "4.5", "4.5.0", "unrecognised"])
def test_missing_or_old_tool(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str | None
) -> None:
    path = build_sif(root, tmp_path / "image")
    tools = tmp_path / "tools"
    tools.mkdir()
    if version:
        tool = tools / "unsquashfs"
        tool.write_text(f"#!/bin/sh\necho 'unsquashfs version {version}'\n")
        tool.chmod(0o755)
    monkeypatch.setenv("PATH", str(tools))
    with pytest.raises(Refused) as error:
        import_file(Store(tmp_path / "store"), path)
    assert error.value.refusals[0].code == "image_unsupported"
    assert "squashfs-tools" in error.value.refusals[0].fix


def test_hostile_links_modes_and_awkward_names(root: Path, tmp_path: Path) -> None:
    sentinel = tmp_path / "outside"
    sentinel.write_bytes(b"untouched")
    (root / "absolute").symlink_to(sentinel)
    (root / "parent").symlink_to("../../outside")
    (root / "space name").write_bytes(b"space")
    (root / "new\nline").write_bytes(b"newline")
    (root / "back\\slash").write_bytes(b"slash")
    os.link(root / "hello", root / "hard")
    info, _ = import_file(
        Store(tmp_path / "store"), build_sif(root, tmp_path / "image")
    )
    out = info.path / "rootfs"
    assert os.readlink(out / "absolute") == str(sentinel)
    assert os.readlink(out / "parent") == "../../outside"
    assert sentinel.read_bytes() == b"untouched"
    assert (out / "hello").stat().st_mode & 0o7777 == 0o755
    assert (out / "hard").read_bytes() == b"hello\n"
    assert (out / "new\nline").read_bytes() == b"newline"
    assert (out / "space name").read_bytes() == b"space"
    assert (out / "back\\slash").read_bytes() == b"slash"


def test_max_size_and_no_partial_install(root: Path, tmp_path: Path) -> None:
    store = Store(tmp_path / "store")
    with pytest.raises(Refused) as error:
        import_file(store, build_sif(root, tmp_path / "image"), max_bytes=10)
    assert error.value.refusals[0].code == "image_too_large"
    assert store.images() == []
    assert not list(tmp_path.glob(".sif-*"))


def test_cli_documents_and_flag_usage(
    root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "store"))
    path = str(build_sif(root, tmp_path / "image"))
    assert main(["install", path, "--env", "X=1", "--env", "X=2", "--json"]) == 0
    document = json.loads(capsys.readouterr().out)
    check(document)
    assert document["images"][0]["source"] == "sif" and document["added"]
    assert main(["install", path, "--env", "X=2", "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["added"] is False
    for flags in (
        ["--digest", "sha256:" + "0" * 64],
        ["--no-image-environment"],
        ["--env", "BAD"],
        ["--env", "1BAD=x"],
    ):
        assert main(["install", path, *flags]) == 64
    from tests.support.image_fixtures import build_image, file, tar_bytes, write_layout

    layout = write_layout(tmp_path / "layout", [build_image([tar_bytes([file("a")])])])
    assert main(["install", str(layout), "--env", "X=1"]) == 64
    assert (
        main(["install", str(layout), "--no-image-environment", "--env", "X=1"]) == 64
    )


def test_pseudo_refuses_traversal_and_skips_devices() -> None:
    raw = b"/ D 1 755 0 0\n../outside R 1 644 0 0 1 0 0\n#\n# START OF DATA - DO NOT MODIFY\n#\nx"
    with pytest.raises(Refused):
        sif._listing(io.BytesIO(raw), Budget(100, 10))
    raw = raw.replace(b"../outside R 1 644 0 0 1 0 0", b"dev C 1 600 0 0 1 3")
    entries, _ = sif._listing(io.BytesIO(raw), Budget(100, 10))
    assert entries[-1].kind == b"C"


@pytest.mark.parametrize("version", ["4.5.1", "4.6.1", "4.7.5"])
def test_supported_tool_spellings_preserve_pinned_digest(
    root: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, version: str
) -> None:
    # Exercise the 4.5.1 /dev/stdout spelling and the newer '-' spelling with the
    # installed decompressor. Real 4.6.1 execution is also required on an Apptainer host.
    import shutil

    real = shutil.which("unsquashfs")
    path = build_sif(root, tmp_path / "image")
    tool = tmp_path / "unsquashfs"
    tool.write_text(
        '#!/bin/sh\nif [ "$1" = "-version" ]; then\n'
        f"echo 'unsquashfs version {version}'\nelse\n"
        f'exec "{real}" "$@"\nfi\n'
    )
    tool.chmod(0o755)
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PATH", ".")
    monkeypatch.setenv("SQFS_CMDLINE", str(tmp_path / "unwanted-command-log"))
    info, _ = import_file(Store(tmp_path / "images"), path)
    assert (
        info.digest
        == "sha256:a05d4219186615871ccd07ddd780edd857598578639653aaf0eefb4f588fa718"
    )
    # The child does not inherit tool-specific knobs or write outside its workspace.
    assert not (tmp_path / "unwanted-command-log").exists()


def test_empty_environment_and_unreadable_inode_modes(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir(mode=0o755)
    (root / "hidden").mkdir(mode=0o755)
    (root / "hidden/file").write_bytes(b"still readable from Squashfs")
    # Build through pseudo definitions, since a non-root mksquashfs cannot itself
    # read a host file of mode 000. Unsquashfs must preserve these original modes.
    definitions = tmp_path / "definitions"
    definitions.write_text("hidden m 0000 0 0\nhidden/file m 0000 0 0\n")
    import subprocess

    squash = tmp_path / "root.squashfs"
    subprocess.run(
        [
            "mksquashfs",
            str(root),
            str(squash),
            "-noappend",
            "-no-progress",
            "-processors",
            "1",
            "-pf",
            str(definitions),
        ],
        capture_output=True,
        check=True,
    )
    path = write_sif(tmp_path / "image", squash.read_bytes())
    info, _ = import_file(Store(tmp_path / "images"), path)
    assert config(info)["config"]["Env"] == []
    assert (info.path / "rootfs/hidden").stat().st_mode & 0o777 == 0o700
    hidden = info.path / "rootfs/hidden/file"
    assert hidden.stat().st_mode & 0o777 == 0
    hidden.chmod(0o400)
    assert hidden.read_bytes() == b"still readable from Squashfs"


def test_symlinked_env_is_not_followed(root: Path, tmp_path: Path) -> None:
    outside = tmp_path / "outside.sh"
    outside.write_text("export LEAK=host\n")
    script = root / ".singularity.d/env/90-environment.sh"
    script.symlink_to(outside)
    path = build_sif(root, tmp_path / "image")
    with pytest.raises(Refused) as error:
        import_file(Store(tmp_path / "images"), path)
    assert error.value.refusals[0].code == "image_environment_unsupported"
    info, _ = import_file(
        Store(tmp_path / "images"),
        path,
        environment=("X=1",),
        no_image_environment=True,
    )
    assert config(info)["config"]["Env"] == ["X=1"]
    assert not os.path.lexists(info.path / "rootfs/.singularity.d")
    assert outside.read_text() == "export LEAK=host\n"


@pytest.mark.parametrize(
    "raw,expected",
    [
        ('"a \\"quote\\""', 'a "quote"'),
        ('"a\\nb"', "a\\nb"),
        ('"\\$literal"', "$literal"),
        ('"\\\\$EXPANSION"', None),
        ('"`id`"', None),
    ],
)
def test_literal_quoting_never_expands(raw: str, expected: str | None) -> None:
    assert sif._value("K", raw) == expected


def test_partition_size_bounds_the_squashfs(root: Path, tmp_path: Path) -> None:
    path = build_sif(root, tmp_path / "image")
    raw = bytearray(path.read_bytes())
    struct.pack_into("<q", raw, 128 + 25, 96)
    path.write_bytes(raw)
    with pytest.raises(Refused) as error:
        import_file(Store(tmp_path / "images"), path)
    assert error.value.refusals[0].code == "image_source_invalid"
    assert "outside its partition" in error.value.refusals[0].why


def test_xattrs_do_not_enter_the_layer(root: Path, tmp_path: Path) -> None:
    plain = build_sif(root, tmp_path / "plain")
    try:
        os.setxattr(root / "hello", "user.awere_test", b"ignored")
    except OSError:
        pytest.skip("this filesystem does not permit user xattrs")
    with_xattr = build_sif(root, tmp_path / "with-xattr", xattrs=True)
    assert plain.read_bytes() != with_xattr.read_bytes()
    store = Store(tmp_path / "images")
    first, _ = import_file(store, plain)
    second, added = import_file(store, with_xattr)
    assert second.digest == first.digest and not added
    assert os.listxattr(first.path / "rootfs/hello") == []


def test_devices_are_omitted_without_creating_them(root: Path, tmp_path: Path) -> None:
    import subprocess

    squash = tmp_path / "root.squashfs"
    subprocess.run(
        [
            "mksquashfs",
            str(root),
            str(squash),
            "-noappend",
            "-no-progress",
            "-processors",
            "1",
            "-p",
            "dev/char c 0600 0 0 1 3",
            "-p",
            "dev/block b 0600 0 0 8 0",
        ],
        capture_output=True,
        check=True,
    )
    path = write_sif(tmp_path / "image", squash.read_bytes())
    info, _ = import_file(Store(tmp_path / "images"), path)
    assert not os.path.lexists(info.path / "rootfs/dev/char")
    assert not os.path.lexists(info.path / "rootfs/dev/block")


def test_apptainer_files_are_dropped_after_reading_env_and_root_passes_guard(
    root: Path,
    tmp_path: Path,
) -> None:
    targets = {
        ".exec": ".singularity.d/actions/exec",
        ".run": "/.singularity.d/actions/run",
        ".shell": "./.singularity.d/actions/shell",
        ".test": ".singularity.d/./actions/test",
        "environment": ".singularity.d/env/90-environment.sh",
        "singularity": ".singularity.d",
    }
    for name, target in targets.items():
        (root / name).symlink_to(target)
    (root / ".singularity.d/actions").mkdir()
    (root / ".singularity.d/actions/exec").write_text("must not reach the OCI root")
    (root / ".singularity.d.extra").mkdir()
    (root / ".singularity.d.extra/keep").write_bytes(b"keep")
    (root / "nested").mkdir()
    (root / "nested/.exec").symlink_to("/.singularity.d/actions/exec")
    info, _ = import_file(
        Store(tmp_path / "images"), build_sif(root, tmp_path / "image")
    )
    out = info.path / "rootfs"
    assert config(info)["config"]["Env"] == ["A=one", "B=two"]
    assert not os.path.lexists(out / ".singularity.d")
    assert all(not os.path.lexists(out / name) for name in targets)
    assert (out / ".singularity.d.extra/keep").read_bytes() == b"keep"
    assert os.readlink(out / "nested/.exec") == "/.singularity.d/actions/exec"
    for name in ("proc", "sys", "dev"):
        assert (out / name).is_dir()
    for name in ("hosts", "resolv.conf"):
        assert (out / "etc" / name).read_bytes() == b""
    _check_root(str(out))


@pytest.mark.parametrize(
    "name", [".exec", ".run", ".shell", ".test", "environment", "singularity"]
)
@pytest.mark.parametrize("kind", ["file", "directory", "other-symlink"])
def test_root_alias_names_keep_entries_that_are_not_apptainer_links(
    root: Path,
    tmp_path: Path,
    name: str,
    kind: str,
) -> None:
    entry = root / name
    if kind == "file":
        entry.write_bytes(b"ordinary file")
    elif kind == "directory":
        entry.mkdir()
        (entry / "keep").write_bytes(b"ordinary directory")
    else:
        # A textual .singularity.d prefix is insufficient: the target is elsewhere.
        target = {
            ".exec": "/.singularity.d.extra/keep",
            ".run": ".singularity.d/../hello",
            ".shell": "/hello",
            ".test": ".singularity.different",
            "environment": "other/.singularity.d/env/90-environment.sh",
            "singularity": "../hello",
        }[name]
        entry.symlink_to(target)
    info, _ = import_file(
        Store(tmp_path / "images"), build_sif(root, tmp_path / "image")
    )
    out = info.path / "rootfs"
    if kind == "file":
        assert (out / name).read_bytes() == b"ordinary file"
    elif kind == "directory":
        assert (out / name / "keep").read_bytes() == b"ordinary directory"
    else:
        assert os.readlink(out / name) == target
    _check_root(str(out))


def test_dropped_startup_file_data_does_not_consume_layer_size_limit(
    root: Path,
    tmp_path: Path,
) -> None:
    (root / ".singularity.d/startup-data").write_bytes(b"x" * 20000)
    info, _ = import_file(
        Store(tmp_path / "images"),
        build_sif(root, tmp_path / "image"),
        max_bytes=10240,
    )
    assert info.bytes <= 10240
    assert not os.path.lexists(info.path / "rootfs/.singularity.d")
    assert config(info)["config"]["Env"] == ["A=one", "B=two"]
