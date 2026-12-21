"""When an installed tree can reuse a previous full digest check."""

from __future__ import annotations

import io
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from awere.directories import verification
from awere.directories.sources import walk


@pytest.fixture
def tree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, str]:
    path = tmp_path / "data" / "tree"
    path.mkdir(parents=True)
    path.parent.chmod(0o755)
    path.chmod(0o755)
    (path / "file").write_bytes(b"input")
    (path / "file").chmod(0o644)
    monkeypatch.delenv("AWERE_DATA_CHECK", raising=False)
    monkeypatch.setattr(verification, "_filesystem", lambda _: "ext4")
    monkeypatch.setattr(verification, "_MIN_SIZE", 1)
    monkeypatch.setattr(
        verification,
        "time",
        SimpleNamespace(time_ns=lambda: time.time_ns() + 3 * 10**9),
    )
    digest = walk(path, check_writable=False)
    assert digest is not None
    return path, digest


@pytest.mark.parametrize(
    "bypass",
    [
        "small",
        "recent",
        "nfs",
        "unknown",
        "override",
        "damaged",
        "missing",
        "unreadable",
    ],
)
def test_full_check_when_record_cannot_be_used(
    tree: tuple[Path, str], monkeypatch: pytest.MonkeyPatch, bypass: str
) -> None:
    root, digest = tree
    assert verification.installed_digest(root, digest) == digest
    record = verification.verification_record(root)
    saved = record.read_bytes()
    if bypass == "small":
        monkeypatch.setattr(verification, "_MIN_SIZE", 64 * 1024**2)
    elif bypass == "recent":
        document = json.loads(saved)
        document["checked_ns"] = (root / "file").stat().st_ctime_ns + 1
        record.write_text(json.dumps(document))
    elif bypass in ("nfs", "unknown"):
        monkeypatch.setattr(
            verification, "_filesystem", lambda _: "nfs" if bypass == "nfs" else None
        )
    elif bypass == "override":
        monkeypatch.setenv("AWERE_DATA_CHECK", "full")
    elif bypass == "damaged":
        record.write_bytes(saved + b" " * 512 + b"invalid")
    elif bypass == "missing":
        record.unlink()
    else:
        original_open = os.open

        def guarded_open(path, *args, **kwargs):
            if path == record:
                raise PermissionError("record cannot be read")
            return original_open(path, *args, **kwargs)

        monkeypatch.setattr(verification.os, "open", guarded_open)

    hashes = []

    def counted(path: Path, *, check_writable: bool) -> str | None:
        hashes.append(path)
        return walk(path, check_writable=check_writable)

    monkeypatch.setattr(verification, "walk", counted)
    assert verification.installed_digest(root, digest) == digest
    assert hashes == [root]


def test_metadata_only_change_renews_record(
    tree: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, digest = tree
    assert verification.installed_digest(root, digest) == digest
    record = verification.verification_record(root)
    original = record.read_bytes()
    (root / "file").chmod(0o444)
    assert verification.installed_digest(root, digest) == digest
    assert record.read_bytes() != original

    def no_hash(*args, **kwargs):
        pytest.fail("the renewed record should avoid a full hash")

    monkeypatch.setattr(verification, "walk", no_hash)
    assert verification.installed_digest(root, digest) == digest


def test_change_during_full_walk_cannot_seed_a_record(
    tree: tuple[Path, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, digest = tree

    def changed(path: Path, *, check_writable: bool) -> str | None:
        actual = walk(path, check_writable=check_writable)
        (path / "file").write_bytes(b"changed")
        return actual

    monkeypatch.setattr(verification, "walk", changed)
    assert verification.installed_digest(root, digest) != digest
    assert not verification.verification_record(root).exists()
    monkeypatch.setattr(verification, "walk", walk)
    assert verification.installed_digest(root, digest) != digest


def test_mountinfo_uses_most_specific_mount_and_rejects_nested_mounts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = tmp_path / "a space" / "tree"
    tree.mkdir(parents=True)
    dev = tree.stat().st_dev
    device = f"{os.major(dev)}:{os.minor(dev)}"
    point = str(tree.parent).replace(" ", r"\040")
    table = (
        "1 0 0:42 / / rw - nfs source rw\n"
        f"2 1 {device} / {point} rw shared:1 - ext4 source rw\n"
        f"3 1 0:43 / {point}-elsewhere rw - fuse source rw\n"
    )

    def mountinfo(path: str, mode: str) -> io.BytesIO:
        assert path == "/proc/self/mountinfo" and mode == "rb"
        return io.BytesIO(table.encode())

    monkeypatch.setattr(verification, "open", mountinfo, raising=False)
    assert verification._filesystem(tree) == "ext4"
    table += rf"4 2 0:44 / {point}/tree/child rw - nfs source rw" + "\n"
    assert verification._filesystem(tree) is None


@pytest.mark.parametrize("shared", ["pool", "record", "tree", "file", "owner"])
def test_a_matching_record_cannot_certify_shared_data(tree, shared, monkeypatch):
    root, digest = tree
    assert verification.installed_digest(root, digest) == digest
    record = verification.verification_record(root)
    file = root / "file"
    file.write_bytes(b"other")
    if shared == "owner":
        inode = record.stat().st_ino
        fstat = os.fstat

        def other_owner(fd):
            info = fstat(fd)
            if info.st_ino == inode:
                return SimpleNamespace(st_mode=info.st_mode, st_uid=os.geteuid() + 1)
            return info

        monkeypatch.setattr(os, "fstat", other_owner)
    else:
        location = {"pool": root.parent, "record": record, "tree": root, "file": file}[
            shared
        ]
        location.chmod(location.stat().st_mode | 0o020)
    document = json.loads(record.read_bytes())
    metadata = verification._metadata(root)
    assert metadata is not None
    document.update(
        metadata=metadata.digest, checked_ns=metadata.latest_ns + 2_500_000_000
    )
    record.write_text(json.dumps(document))
    assert (
        verification.installed_digest(root, digest)
        == walk(root, check_writable=False)
        != digest
    )
