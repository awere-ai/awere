"""Snapshot directories on hostile trees (S7 7.11.1): each rule of the walk and of the
write-back, on real files, with a store of its own. Real sandboxes are in
`tests/integration/test_snapshot_directories.py`."""

from __future__ import annotations

import fcntl
import gc
import io
import json
import os
import socket
import stat
import subprocess
import sys
import tarfile
import threading
import time
import tracemalloc
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any, BinaryIO, cast

import pytest

from awere.base.canonical import canonical_bytes
from awere.base.lock.manifest import DeclarationError, Manifest
from awere.directories import capture as walking
from awere.directories import tree as trees
from awere.directories.capture import Budget, capture_tree, kind_of
from awere.directories.restore import restore_tree
from awere.directories.tree import (
    CAPTURE_REFUSED,
    CAPTURE_TORN,
    RESTORE_REFUSED,
    TREE_MEDIA_TYPE,
    Directory,
    DirectoryRefused,
    Node,
    Place,
    place_of,
    read_hierarchy,
    read_tree,
)
from awere.schemas.documents import TREE_MAX_DEPTH, TREE_MAX_PATH_BYTES, name_text
from awere.storage.objects.store import LocalObjectStore
from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError, ObjectNotFoundError
from tests.support.store_rows import delete_row, replace_row

MANIFEST: dict[str, object] = {
    "format": "awere.manifest",
    "version": 1,
    "entry": "m:C",
    "host": {"command": ["bin/host"]},
    "ports": [],
    "config_schema": {"id": "x.y", "version": "1.0"},
    "lookahead": "0",
    "snapshot": True,
    "protocol": {
        "versions": {"1": {"minor_min": 2, "minor_max": 2}},
        "features": [],
    },
}


@pytest.fixture
def store(tmp_path: Path) -> LocalObjectStore:
    (tmp_path / "store").mkdir()
    return LocalObjectStore(tmp_path / "store")


@pytest.fixture
def work(tmp_path: Path) -> Path:
    path = tmp_path / "work"
    (path / "tree").mkdir(parents=True)
    return path


def place(work: Path) -> Place:
    return Place(work, ("tree",))


def nodes(
    store: LocalObjectStore, work: Path, *, sandboxed: bool = True, **more: Any
) -> dict[str, Node]:
    reference = capture_tree(place(work), store, sandboxed=sandboxed, **more)
    return {cast(str, n["path"]): n for n in read_tree(store, reference)}


def refused(code: str, action: Callable[[], object], text: str = "") -> str:
    with pytest.raises(DirectoryRefused) as caught:
        action()
    assert caught.value.code == code
    assert text in str(caught.value)
    return str(caught.value)


def stored(store: LocalObjectStore) -> set[bytes]:
    found = set()
    for name, size in store.stored_objects():
        digest = f"sha256:{name}"
        reference = CitedObjectReference(
            "awere-object", digest, digest=digest, media_type=None, size=size
        )
        found.add(store.get(reference))
    return found


def within(seconds: float, action: Callable[[], object]) -> object:
    """Run `action` on a thread: a blocked capture fails the test and does not hang it."""
    result: list[object] = []
    failure: list[BaseException] = []

    def run() -> None:
        try:
            result.append(action())
        except BaseException as error:
            failure.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    assert not thread.is_alive(), "the capture blocked"
    if failure:
        raise failure[0]
    return result[0]


# Capture -----------------------------------------------------------------------------


def test_a_tree_holds_each_kind_and_a_file_is_an_object_by_content(
    store: LocalObjectStore, work: Path
) -> None:
    tree = work / "tree"
    (tree / "sub").mkdir(mode=0o750)
    (tree / "sub").chmod(0o750)
    (tree / "a.txt").write_bytes(b"same")
    (tree / "a.txt").chmod(0o644)
    (tree / "sub" / "b.txt").write_bytes(b"same")
    (tree / "run").write_bytes(b"#!/bin/sh\n")
    (tree / "run").chmod(0o755)
    (tree / "sub" / "up").symlink_to("../a.txt")
    os.mkfifo(tree / "pipe", 0o640)
    (tree / "pipe").chmod(0o640)
    found = nodes(store, work)
    assert sorted(found) == [
        ".",
        "a.txt",
        "pipe",
        "run",
        "sub",
        "sub/b.txt",
        "sub/up",
    ]
    assert found["a.txt"]["kind"] == "file" and found["a.txt"]["mode"] == 0o644
    assert found["run"]["mode"] == 0o755
    assert found["a.txt"]["object"] == found["sub/b.txt"]["object"]
    assert found["sub"] == {"path": "sub", "kind": "directory", "mode": 0o750}
    assert found["pipe"] == {"path": "pipe", "kind": "fifo", "mode": 0o640}
    assert found["sub/up"] == {"path": "sub/up", "kind": "link", "target": "../a.txt"}


def test_an_unchanged_directory_is_the_same_tree_and_adds_no_object(
    store: LocalObjectStore, work: Path
) -> None:
    (work / "tree" / "big").write_bytes(os.urandom(3 * 1024 * 1024))
    (work / "tree" / "small").write_bytes(b"x")
    first = capture_tree(place(work), store, sandboxed=True)
    held = sorted(store.stored_objects())
    assert capture_tree(place(work), store, sandboxed=True) == first
    assert sorted(store.stored_objects()) == held


def test_an_unchanged_subdirectory_is_the_same_object_in_the_next_capture(
    store: LocalObjectStore, work: Path
) -> None:
    tree = work / "tree"
    (tree / "keep" / "deep").mkdir(parents=True)
    (tree / "keep" / "deep" / "f").write_bytes(b"kept")
    (tree / "change").mkdir()
    (tree / "change" / "g").write_bytes(b"one")
    first = capture_tree(place(work), store, sandboxed=True)
    (tree / "change" / "g").write_bytes(b"two")

    def subtrees(reference: CitedObjectReference) -> dict[str, str]:
        document = json.loads(store.get(reference))
        return {
            node["name"]: node["tree"]["digest"]
            for node in document["nodes"]
            if node["kind"] == "directory"
        }

    second = capture_tree(place(work), store, sandboxed=True)
    assert first != second
    before, after = subtrees(first), subtrees(second)
    assert before["keep"] == after["keep"]
    assert before["change"] != after["change"]


def test_a_large_file_is_not_written_twice(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (work / "tree" / "big").write_bytes(os.urandom(2 * 1024 * 1024))
    capture_tree(place(work), store, sandboxed=True)

    def no_writer(*_: object, **__: object) -> None:
        raise AssertionError("an object the store holds was written again")

    monkeypatch.setattr(store, "writer", no_writer)
    capture_tree(place(work), store, sandboxed=True)


def test_a_directory_that_does_not_exist_is_a_tree_without_nodes(
    store: LocalObjectStore, work: Path
) -> None:
    reference = capture_tree(Place(work, ("no", "such")), store, sandboxed=True)
    assert read_tree(store, reference) == []


def test_a_link_is_never_followed(
    store: LocalObjectStore, work: Path, tmp_path: Path
) -> None:
    secret = tmp_path / "secret"
    secret.mkdir()
    (secret / "key").write_bytes(b"outside the tree")
    (work / "tree" / "file").symlink_to(secret / "key")
    (work / "tree" / "directory").symlink_to(secret)
    found = nodes(store, work, sandboxed=True)
    assert sorted(found) == [".", "directory", "file"]
    assert b"outside the tree" not in stored(store)


@pytest.mark.parametrize("parts", [("tree",), ("tree", "below")])
def test_a_link_on_the_way_to_the_directory_is_refused(
    store: LocalObjectStore, work: Path, tmp_path: Path, parts: tuple[str, ...]
) -> None:
    outside = tmp_path / "outside"
    (outside / "below").mkdir(parents=True)
    (outside / "below" / "key").write_bytes(b"outside the tree")
    (work / "tree").rmdir()
    (work / "tree").symlink_to(outside)
    refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(Place(work, parts), store, sandboxed=True),
        "is not a directory",
    )
    assert b"outside the tree" not in stored(store)


def test_a_fifo_is_kept_and_never_opened(store: LocalObjectStore, work: Path) -> None:
    os.mkfifo(work / "tree" / "pipe", 0o600)
    found = cast(dict[str, Node], within(10, lambda: nodes(store, work)))
    assert found["pipe"]["kind"] == "fifo"


def test_a_fifo_swapped_in_after_the_listing_blocks_nothing(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = work / "tree" / "file"
    target.write_bytes(b"content")
    hold = walking._hold

    def swapped(name: str, parent: int) -> int:
        target.unlink()
        os.mkfifo(target)
        monkeypatch.setattr(walking, "_hold", hold)
        return hold(name, parent)

    monkeypatch.setattr(walking, "_hold", swapped)
    try:
        found = cast(dict[str, Node], within(10, lambda: nodes(store, work)))
    except DirectoryRefused as caught:
        assert caught.code == CAPTURE_TORN
    else:
        # A swap within one tick of the clock, on a reused inode, is not seen: detection,
        # not a freeze. What is kept is then what is there, and it was never opened.
        assert found["file"]["kind"] == "fifo"


def test_a_fifo_swapped_in_after_the_descriptor_cannot_block_the_read(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """After the directory is swapped, the reopen goes through the descriptor, so it reads the
    file that was inspected, and the swap is then seen as a tear."""
    target = work / "tree" / "file"
    target.write_bytes(b"content")
    reopen = walking.reopen

    def swapped(held: int, flags: int) -> int:
        if not flags & os.O_DIRECTORY:
            target.unlink()
            os.mkfifo(target)
        return reopen(held, flags)

    monkeypatch.setattr(walking, "reopen", swapped)
    refused(
        CAPTURE_TORN,
        lambda: within(10, lambda: capture_tree(place(work), store, sandboxed=True)),
    )


def test_a_swapper_running_through_a_capture_never_blocks_it(
    store: LocalObjectStore, work: Path
) -> None:
    target = work / "tree" / "file"
    done = threading.Event()

    def swap() -> None:
        while not done.is_set():
            target.write_bytes(b"content")
            target.unlink()
            os.mkfifo(target)
            target.unlink()

    thread = threading.Thread(target=swap, daemon=True)
    thread.start()
    try:

        def many() -> int:
            for _ in range(300):
                try:
                    capture_tree(place(work), store, sandboxed=True)
                except DirectoryRefused as caught:
                    assert caught.code == CAPTURE_TORN
            return 300

        assert within(60, many) == 300
    finally:
        done.set()
        thread.join()


@pytest.mark.parametrize("kind", ["file", "directory", "fifo"])
def test_setuid_bits_are_dropped(
    store: LocalObjectStore, work: Path, kind: str
) -> None:
    path = work / "tree" / "x"
    if kind == "file":
        path.write_bytes(b"#!/bin/sh\n")
    elif kind == "directory":
        path.mkdir()
    else:
        os.mkfifo(path)
    path.chmod(0o6755)
    if kind != "fifo" and not path.stat().st_mode & stat.S_ISGID:
        pytest.skip("this file system keeps no setgid bit here")
    node = nodes(store, work)["x"]
    assert node["mode"] == 0o755
    assert "setuid" not in json.dumps(node)


def test_a_name_that_is_not_utf8_is_kept_as_an_escape_and_nothing_else_is(
    store: LocalObjectStore, work: Path
) -> None:
    base = os.fsencode(work / "tree")
    for raw in (b"bad\xff", b"caf\xe9", "caf\u00e9".encode(), b"100%", b"%FF", b"a b"):
        open(base + b"/" + raw, "wb").close()
    found = nodes(store, work)
    assert sorted(found) == sorted(
        [".", "bad\x00FF", "caf\x00E9", "caf\u00e9", "100%", "%FF", "a b"]
    )


def every_byte_name(value: int) -> bytes:
    return b"n" + bytes([value]) + b"x"


def test_every_byte_value_in_a_name_round_trips_through_a_capture_and_a_restore(
    store: LocalObjectStore, work: Path, tmp_path: Path
) -> None:
    base = os.fsencode(work / "tree")
    made = []
    for value in range(1, 256):
        if value == ord("/"):
            continue
        for raw in (every_byte_name(value), bytes([value])):
            if raw in (b".", b".."):
                continue
            with open(base + b"/" + raw, "wb") as handle:
                handle.write(raw)
            made.append(raw)
    # Two bytes that are valid UTF-8 together, and each alone.
    for raw in (b"\xc3\xa9", b"\xc3", b"\xa9", b"\xed\xa0\x80", b"\xe2\x82"):
        open(base + b"/" + raw, "wb").close()
        made.append(raw)
    made = sorted(set(made))
    os.mkdir(base + b"/dir\xff")
    open(base + b"/dir\xff/in\xfe", "wb").close()
    reference = capture_tree(place(work), store, sandboxed=True)
    again = capture_tree(place(work), store, sandboxed=True)
    assert reference == again
    target = tmp_path / "back"
    target.mkdir()
    restore_tree(
        Place(target, ("tree",)),
        read_hierarchy(store, reference),
        store,
        sandboxed=True,
    )
    restored = sorted(os.listdir(os.fsencode(target / "tree")))
    assert restored == sorted([*made, b"dir\xff"])
    assert os.listdir(os.fsencode(target / "tree") + b"/dir\xff") == [b"in\xfe"]
    for raw in made[:20]:
        path = os.fsencode(target / "tree") + b"/" + raw
        if os.path.getsize(path):
            assert open(path, "rb").read() == raw
    # A name is not normalised: the two forms of an e-acute stay two names.
    (work / "tree" / "forms").mkdir()
    for name in ("\u00e9", "e\u0301"):
        (work / "tree" / "forms" / name).write_bytes(b"")
    plain = nodes(store, work)
    assert "forms/\u00e9" in plain and "forms/e\u0301" in plain


@pytest.mark.parametrize("sandboxed", [False, True])
def test_non_utf8_link_text_round_trips_capture_restore_and_export(
    store: LocalObjectStore, work: Path, tmp_path: Path, sandboxed: bool
) -> None:
    from awere.directories.tree import display_nodes
    from awere.directories.tree_tar import write_tree_tar

    base = os.fsencode(work / "tree")
    raw = b"caf\xe9"
    with open(base + b"/" + raw, "wb") as stream:
        stream.write(b"target")
    os.symlink(raw, base + b"/link")
    reference = capture_tree(place(work), store, sandboxed=sandboxed)
    flat = read_tree(store, reference)
    link = next(n for n in flat if n["kind"] == "link")
    assert link["target"] == "caf\0E9"
    assert (
        next(n for n in display_nodes(flat) if n["kind"] == "link")["target"]
        == r"caf\xE9"
    )
    target = tmp_path / "back"
    target.mkdir()
    restore_tree(
        Place(target, ("tree",)),
        read_hierarchy(store, reference),
        store,
        sandboxed=sandboxed,
    )
    assert os.readlink(os.fsencode(target / "tree" / "link")) == raw
    assert (target / "tree" / "link").read_bytes() == b"target"
    stream = io.BytesIO()
    report = write_tree_tar(stream, read_hierarchy(store, reference), store)
    assert report.omitted == ({"path": "link", "kind": "link", "target": "caf\0E9"},)
    first = stream.getvalue()
    assert (
        exported(store, capture_tree(place(work), store, sandboxed=sandboxed)) == first
    )
    with tarfile.open(fileobj=io.BytesIO(first), errors="surrogateescape") as archive:
        assert [os.fsencode(member.name) for member in archive.getmembers()] == [raw]


def test_a_socket_is_a_node_without_content_and_is_not_recreated(
    store: LocalObjectStore,
    work: Path,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (work / "tree" / "sub").mkdir()
    here = os.getcwd()
    os.chdir(work / "tree" / "sub")
    try:
        with socket.socket(socket.AF_UNIX) as server:
            server.bind("listening")
            (work / "tree" / "file").write_bytes(b"x")
            reference = capture_tree(place(work), store, sandboxed=True)
    finally:
        # Back to where the worker was: a temporary directory may be removed after the test.
        os.chdir(here)
    found = read_tree(store, reference)
    assert {"path": "sub/listening", "kind": "socket"} in found
    target = tmp_path / "back"
    target.mkdir()
    with caplog.at_level("WARNING", logger="awere.directories"):
        left = restore_tree(
            Place(target, ("tree",)),
            read_hierarchy(store, reference),
            store,
            sandboxed=True,
        )
    assert left == ["sub/listening"]
    assert "sub/listening" in caplog.text
    assert os.listdir(target / "tree" / "sub") == []
    assert (target / "tree" / "file").read_bytes() == b"x"


def test_a_device_is_refused(store: LocalObjectStore) -> None:
    """Nobody here can make a device node, so one of the system stands in for it."""
    assert kind_of(stat.S_IFBLK) == "device"
    held = os.open("/dev/null", os.O_PATH | os.O_NOFOLLOW)
    try:
        walk = walking._Walk(store, (), Budget(1 << 30))
        refused(
            CAPTURE_REFUSED,
            lambda: walk._entry(held, os.fstat(held), "null", "null", 1),
            "is a device",
        )
    finally:
        os.close(held)


@pytest.mark.parametrize(
    ("name", "target"),
    [
        ("absolute", "/etc/passwd"),
        ("above", "../../etc/passwd"),
        ("through", "chain/../../outside"),
    ],
)
def test_outward_links_are_refused_in_debug_and_kept_in_a_sandbox(
    store: LocalObjectStore, work: Path, name: str, target: str
) -> None:
    (work / "tree" / "chain").symlink_to(".")
    (work / "tree" / name).symlink_to(target)
    refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(place(work), store, sandboxed=False),
        "leaves the directory",
    )
    assert nodes(store, work, sandboxed=True)[name]["target"] == target


def test_links_that_stay_inside_are_kept_in_debug(
    store: LocalObjectStore, work: Path
) -> None:
    tree = work / "tree"
    (tree / "sub").mkdir()
    (tree / "sub" / "back").symlink_to("../missing")
    (tree / "loop").symlink_to("sub")
    assert sorted(nodes(store, work, sandboxed=False)) == [
        ".",
        "loop",
        "sub",
        "sub/back",
    ]


def test_a_chain_of_links_with_no_end_is_outward(
    store: LocalObjectStore, work: Path
) -> None:
    (work / "tree" / "a").symlink_to("b")
    (work / "tree" / "b").symlink_to("a")
    refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(place(work), store, sandboxed=False),
        "chain",
    )


def test_a_tree_deeper_than_the_limit_is_refused_before_it_costs_descriptors(
    store: LocalObjectStore, work: Path
) -> None:
    descriptor = os.open(work / "tree", os.O_RDONLY)
    for _ in range(TREE_MAX_DEPTH + 5):
        os.mkdir("d", dir_fd=descriptor)
        inner = os.open("d", os.O_RDONLY, dir_fd=descriptor)
        os.close(descriptor)
        descriptor = inner
    os.close(descriptor)
    gc.collect()  # stores of earlier tests still hold connections
    before = len(os.listdir("/proc/self/fd"))
    refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(place(work), store, sandboxed=True),
        "deeper",
    )
    assert len(os.listdir("/proc/self/fd")) == before


def test_a_tree_at_the_limit_is_captured_and_restored(
    store: LocalObjectStore, work: Path, tmp_path: Path
) -> None:
    descriptor = os.open(work / "tree", os.O_RDONLY)
    for _ in range(TREE_MAX_DEPTH - 1):
        os.mkdir("d", dir_fd=descriptor)
        inner = os.open("d", os.O_RDONLY, dir_fd=descriptor)
        os.close(descriptor)
        descriptor = inner
    os.close(descriptor)
    reference = capture_tree(place(work), store, sandboxed=True)
    target = tmp_path / "again"
    target.mkdir()
    restore_tree(
        Place(target, ("tree",)),
        read_hierarchy(store, reference),
        store,
        sandboxed=True,
    )
    assert (target / "tree" / "d" / "d").is_dir()


def test_a_credential_in_a_file_is_refused_even_across_two_reads(
    store: LocalObjectStore, work: Path
) -> None:
    secret = b"sk-the-real-key"
    data = bytes(walking.CHUNK - 4) + secret + bytes(walking.CHUNK)
    (work / "tree" / "config").write_bytes(data)
    message = refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(place(work), store, sandboxed=True, credentials=(secret,)),
        "credential",
    )
    assert secret.decode() not in message
    assert not any(secret in item for item in stored(store))


@pytest.mark.parametrize("where", ["name", "target"])
def test_a_credential_in_a_path_is_refused_and_not_repeated(
    store: LocalObjectStore, work: Path, where: str
) -> None:
    secret = "sk-the-real-key"
    if where == "name":
        (work / "tree" / secret).write_bytes(b"")
    else:
        (work / "tree" / "link").symlink_to(secret)
    message = refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(
            place(work), store, sandboxed=True, credentials=(secret.encode(),)
        ),
        "credential",
    )
    assert secret not in message


def test_an_unreadable_file_or_directory_is_refused_not_torn(
    store: LocalObjectStore, work: Path
) -> None:
    locked = work / "tree" / "locked"
    locked.write_bytes(b"x")
    locked.chmod(0)
    refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(place(work), store, sandboxed=True),
        "cannot be read",
    )
    locked.chmod(0o600)
    locked.unlink()
    closed = work / "tree" / "closed"
    closed.mkdir(mode=0)
    closed.chmod(0)
    refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(place(work), store, sandboxed=True),
        "cannot be read",
    )
    closed.chmod(0o700)


# Detection ---------------------------------------------------------------------------


def writes_during_read(
    monkeypatch: pytest.MonkeyPatch, action: Callable[[], None]
) -> None:
    """Run `action` once, between two reads of a file."""
    read = os.pread
    done = [False]

    def pread(descriptor: int, length: int, offset: int) -> bytes:
        data = read(descriptor, length, offset)
        if not done[0]:
            done[0] = True
            action()
        return data

    monkeypatch.setattr(walking.os, "pread", pread)


@pytest.mark.parametrize(
    "change",
    [
        lambda path: path.write_bytes(b"12345678"),
        lambda path: path.open("ab").write(b"more"),
        lambda path: path.touch(),
        lambda path: path.chmod(0o640),
        lambda path: os.utime(path, ns=(0, 0)),
    ],
    ids=["same-size", "grown", "touched", "chmod", "mtime-back"],
)
def test_a_change_during_the_read_of_a_file_tears_the_capture(
    store: LocalObjectStore,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], object],
) -> None:
    target = work / "tree" / "file"
    target.write_bytes(b"87654321")
    # The clock of a file system can stand still for a change this quick.
    time.sleep(0.02)
    writes_during_read(monkeypatch, lambda: (change(target), None)[1])
    refused(CAPTURE_TORN, lambda: capture_tree(place(work), store, sandboxed=True))


def test_a_file_cut_short_during_the_read_tears_the_capture(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = work / "tree" / "file"
    target.write_bytes(bytes(5 * walking.CHUNK))
    writes_during_read(monkeypatch, lambda: os.truncate(target, 10))
    refused(CAPTURE_TORN, lambda: capture_tree(place(work), store, sandboxed=True))


def test_a_file_replaced_by_rename_during_its_read_tears_the_capture(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = work / "tree" / "file"
    target.write_bytes(b"old")
    (work / "new").write_bytes(b"new")
    writes_during_read(monkeypatch, lambda: os.replace(work / "new", target))
    refused(CAPTURE_TORN, lambda: capture_tree(place(work), store, sandboxed=True))


@pytest.mark.parametrize(
    "change",
    [
        lambda tree: (tree / "added").write_bytes(b""),
        lambda tree: (tree / "z").unlink(),
        lambda tree: (tree / "z").rename(tree / "y"),
    ],
    ids=["added", "removed", "renamed"],
)
def test_a_change_of_a_directory_during_the_walk_tears_the_capture(
    store: LocalObjectStore,
    work: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: Callable[[Path], object],
) -> None:
    tree = work / "tree"
    (tree / "a").write_bytes(b"x")
    (tree / "z").write_bytes(b"y")
    writes_during_read(monkeypatch, lambda: (change(tree), None)[1])
    refused(CAPTURE_TORN, lambda: capture_tree(place(work), store, sandboxed=True))


def test_a_file_changed_after_its_read_and_during_the_walk_tears_the_capture(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tree = work / "tree"
    (tree / "a").write_bytes(b"x")
    (tree / "z").write_bytes(b"y")
    read = os.pread
    seen = [0]

    def pread(descriptor: int, length: int, offset: int) -> bytes:
        seen[0] += 1
        if seen[0] == 2:
            (tree / "a").write_bytes(b"later")
        return read(descriptor, length, offset)

    monkeypatch.setattr(walking.os, "pread", pread)
    refused(CAPTURE_TORN, lambda: capture_tree(place(work), store, sandboxed=True))


def test_a_lease_cannot_hold_the_capturer(store: LocalObjectStore, work: Path) -> None:
    """A write lease makes an open wait for its holder, 45 seconds by default;
    `O_NONBLOCK` answers at once."""
    target = work / "tree" / "file"
    target.write_bytes(b"content")
    holder = subprocess.Popen(
        [
            sys.executable,
            "-c",
            "import fcntl, os, sys, time\n"
            "descriptor = os.open(sys.argv[1], os.O_WRONLY)\n"
            "fcntl.fcntl(descriptor, fcntl.F_SETLEASE, fcntl.F_WRLCK)\n"
            "print('held', flush=True)\n"
            "time.sleep(30)\n",
            str(target),
        ],
        stdout=subprocess.PIPE,
        text=True,
    )
    assert fcntl.F_SETLEASE and holder.stdout is not None
    try:
        assert holder.stdout.readline().strip() == "held"
        started = time.monotonic()
        refused(
            CAPTURE_TORN,
            lambda: within(
                10, lambda: capture_tree(place(work), store, sandboxed=True)
            ),
        )
        assert time.monotonic() - started < 5
    finally:
        holder.kill()
        holder.wait()


def test_a_store_that_fails_is_not_the_tree_s_fault(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (work / "tree" / "file").write_bytes(b"x")

    def full(*_: object, **__: object) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(store, "put", full)
    with pytest.raises(OSError, match="No space"):
        capture_tree(place(work), store, sandboxed=True)


# Hostile documents -------------------------------------------------------------------


def stored_tree(
    store: LocalObjectStore, entries: list[dict[str, Any]], mode: int | None = 0o755
) -> Any:
    document: dict[str, Any] = {
        "format": "awere.directory-tree",
        "version": 1,
        "nodes": entries,
    }
    if mode is not None:
        document["mode"] = mode
    return store.put(canonical_bytes(document), media_type=TREE_MEDIA_TYPE)


def subtree(store: LocalObjectStore, name: str, inner: Any) -> dict[str, Any]:
    return {
        "name": name,
        "kind": "directory",
        "tree": {
            "digest": inner.digest,
            "size": inner.size,
            "media_type": inner.media_type,
        },
    }


FIFO: dict[str, Any] = {"kind": "fifo", "mode": 0o600}


def file_of(store: LocalObjectStore, name: str, data: bytes = b"x") -> dict[str, Any]:
    reference = store.put(data, media_type="application/octet-stream")
    return {
        "kind": "file",
        "mode": 0o644,
        "name": name,
        "object": {
            "digest": reference.digest,
            "size": len(data),
            "media_type": "application/octet-stream",
        },
    }


def fifo(name: str, **more: Any) -> dict[str, Any]:
    return {**FIFO, "name": name, **more}


@pytest.mark.parametrize(
    "hostile",
    [
        [fifo("../out")],
        [fifo("a/b")],
        [fifo("")],
        [fifo(".")],
        [fifo("..")],
        [fifo("a\u0000b")],
        [fifo("a\u0000")],
        [fifo("\u0000e9")],
        [fifo("\u0000C3\u0000A9")],
        [fifo("\u0000" + "00")],
        [fifo("x" * 256)],
        [fifo("b"), fifo("a")],
        [fifo("a"), fifo("a")],
        [fifo("a", mode=0o4755)],
        [{"name": "a", "kind": "link", "target": "b\u0000c"}],
        [{"name": "a", "kind": "socket", "mode": 0o600}],
        [{"name": "a", "kind": "device", "major": 1, "minor": 3}],
    ],
    ids=lambda value: json.dumps(value[-1])[:40],
)
def test_a_hostile_tree_is_refused_when_read(
    store: LocalObjectStore, hostile: list[dict[str, Any]]
) -> None:
    reference = stored_tree(store, hostile)
    refused(RESTORE_REFUSED, lambda: read_tree(store, reference))


def test_a_directory_with_a_mode_beyond_the_permissions_is_refused(
    store: LocalObjectStore,
) -> None:
    refused(
        RESTORE_REFUSED,
        lambda: read_tree(store, stored_tree(store, [], mode=0o2755)),
    )


def test_a_directory_that_did_not_exist_has_no_entries_and_is_only_a_root(
    store: LocalObjectStore,
) -> None:
    refused(
        RESTORE_REFUSED,
        lambda: read_tree(store, stored_tree(store, [fifo("a")], mode=None)),
    )
    missing = stored_tree(store, [], mode=None)
    refused(
        RESTORE_REFUSED,
        lambda: read_tree(store, stored_tree(store, [subtree(store, "a", missing)])),
        "did not exist",
    )


def test_a_subtree_must_be_a_directory_tree(store: LocalObjectStore) -> None:
    other = store.put(b"{}", media_type="application/octet-stream")
    refused(
        RESTORE_REFUSED,
        lambda: read_tree(store, stored_tree(store, [subtree(store, "a", other)])),
        "not a directory tree",
    )


def test_a_subtree_that_is_missing_or_not_a_tree_fails_the_read(
    store: LocalObjectStore,
) -> None:
    fake = CitedObjectReference(
        "awere-object",
        "sha256:" + "ab" * 32,
        digest="sha256:" + "ab" * 32,
        media_type=TREE_MEDIA_TYPE,
        size=10,
    )
    with pytest.raises(ObjectNotFoundError):
        read_tree(store, stored_tree(store, [subtree(store, "a", fake)]))
    garbage = store.put(b"[]", media_type=TREE_MEDIA_TYPE)
    refused(
        RESTORE_REFUSED,
        lambda: read_tree(store, stored_tree(store, [subtree(store, "a", garbage)])),
    )


def nested(store: LocalObjectStore, depth: int) -> Any:
    reference = stored_tree(store, [])
    for _ in range(depth - 1):
        reference = stored_tree(store, [subtree(store, "d", reference)])
    return reference


def test_trees_nested_past_the_limit_are_refused_and_at_it_are_read(
    store: LocalObjectStore,
) -> None:
    assert len(read_tree(store, nested(store, TREE_MAX_DEPTH))) == TREE_MAX_DEPTH
    refused(
        RESTORE_REFUSED,
        lambda: read_tree(store, nested(store, TREE_MAX_DEPTH + 1)),
        "deeper",
    )


def test_a_subtree_named_many_times_cannot_blow_up_a_read(
    store: LocalObjectStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(trees, "TREE_MAX_ENTRIES", 1000)
    reference = stored_tree(store, [])
    for _ in range(60):
        reference = stored_tree(
            store,
            [subtree(store, "a", reference), subtree(store, "b", reference)],
        )
    refused(RESTORE_REFUSED, lambda: read_tree(store, reference), "more than 1000")


def test_a_role_reader_refuses_a_hostile_tree_too() -> None:
    from awere.storage.record_roles import DIRECTORY_TREE_DOCUMENT, validate_document

    document = {
        "format": "awere.directory-tree",
        "version": 1,
        "mode": 0o755,
        "nodes": [fifo("../out")],
    }
    with pytest.raises(ValueError, match="name of UTF-8 text"):
        validate_document(DIRECTORY_TREE_DOCUMENT, document)


# Write-back --------------------------------------------------------------------------


def snapshot_of(path: Path) -> dict[str, object]:
    found: dict[str, object] = {}
    for directory, inner, names in os.walk(path):
        for name in [*inner, *names]:
            child = Path(directory) / name
            info = child.lstat()
            mode = stat.S_IMODE(info.st_mode)
            if stat.S_ISLNK(info.st_mode):
                found[str(child.relative_to(path))] = ("link", os.readlink(child))
            elif stat.S_ISREG(info.st_mode):
                found[str(child.relative_to(path))] = (mode, child.read_bytes())
            else:
                found[str(child.relative_to(path))] = (
                    stat.S_IFMT(info.st_mode),
                    mode,
                )
    return found


def test_what_a_capture_keeps_a_restore_gives_back(
    store: LocalObjectStore, work: Path, tmp_path: Path
) -> None:
    tree = work / "tree"
    (tree / "sub").mkdir()
    (tree / "sub" / "deep").mkdir()
    (tree / "sub" / "deep" / "file").write_bytes(b"content")
    (tree / "sub" / "deep" / "file").chmod(0o644)
    (tree / "big").write_bytes(os.urandom(3 * 1024 * 1024))
    (tree / "big").chmod(0o644)
    (tree / "run").write_bytes(b"#!/bin/sh\n")
    (tree / "run").chmod(0o755)
    (tree / "key").write_bytes(b"private")
    (tree / "key").chmod(0o600)
    (tree / "shared").write_bytes(b"group")
    (tree / "shared").chmod(0o664)
    (tree / "link").symlink_to("/etc/passwd")
    (tree / "dangling").symlink_to("sub/none")
    os.mkfifo(tree / "pipe")
    (tree / "pipe").chmod(0o604)
    (tree / "sub" / "deep").chmod(0o555)
    (tree / "sub").chmod(0o711)
    reference = capture_tree(place(work), store, sandboxed=True)
    target = tmp_path / "fresh"
    target.mkdir()
    umask = os.umask(0o077)
    try:
        restore_tree(
            Place(target, ("tree",)),
            read_hierarchy(store, reference),
            store,
            sandboxed=True,
        )
    finally:
        os.umask(umask)
    assert snapshot_of(target / "tree") == snapshot_of(tree)
    # A file keeps all of its permission bits, so that a program that refuses a key or a
    # configuration with a wider mode still runs after a restore.
    assert stat.S_IMODE((target / "tree" / "key").stat().st_mode) == 0o600
    assert stat.S_IMODE((target / "tree" / "shared").stat().st_mode) == 0o664
    (target / "tree" / "sub" / "deep").chmod(0o755)
    (tree / "sub" / "deep").chmod(0o755)


def test_a_capture_past_its_byte_limit_is_refused_before_a_file_is_read(
    store: LocalObjectStore, work: Path
) -> None:
    # The file is sparse: it reads as 17 GiB and holds no block. A walk that read it
    # would take minutes and store it, so the refusal must come from its size.
    sparse = work / "tree" / "sparse"
    with open(sparse, "wb") as stream:
        stream.truncate(17 << 30)
    started = time.monotonic()
    message = refused(
        "directory_capture_refused",
        lambda: capture_tree(place(work), store, sandboxed=True),
        "past 17179869184 bytes",
    )
    assert time.monotonic() - started < 5
    assert "snapshot_directory_bytes" in message
    assert stored(store) == set()


def test_the_byte_limit_is_shared_by_the_directories_of_an_instance(
    store: LocalObjectStore, work: Path
) -> None:
    (work / "tree" / "a").write_bytes(b"x" * 600)
    (work / "other").mkdir()
    (work / "other" / "b").write_bytes(b"y" * 600)
    budget = Budget(1000)
    capture_tree(place(work), store, sandboxed=True, budget=budget)
    refused(
        "directory_capture_refused",
        lambda: capture_tree(
            Place(work, ("other",)), store, sandboxed=True, budget=budget
        ),
        "past 1000 bytes",
    )
    # A tree of exactly the limit passes.
    fresh = Budget(600)
    capture_tree(place(work), store, sandboxed=True, budget=fresh)
    assert fresh.spent == 600


def test_a_restore_makes_the_directory_equal_to_the_tree(
    store: LocalObjectStore, tmp_path: Path
) -> None:
    """The fresh data of the package goes: what the agent deleted stays deleted."""
    target = tmp_path / "target"
    (target / "tree" / "seed").mkdir(parents=True)
    (target / "tree" / "seed" / "stale").write_bytes(b"from the package")
    (target / "tree" / "keep").write_bytes(b"from the package")
    restore_tree(
        Place(target, ("tree",)),
        read_hierarchy(store, stored_tree(store, [file_of(store, "keep", b"new")])),
        store,
        sandboxed=True,
    )
    assert snapshot_of(target / "tree") == {"keep": (0o644, b"new")}


def test_read_only_directories_are_restored_over_again(
    store: LocalObjectStore, work: Path, tmp_path: Path
) -> None:
    """A tree whose directories have no write permission is restored
    over the directory its first restore left, and over stale read-only directories."""
    tree = work / "tree"
    (tree / "sub").mkdir()
    (tree / "sub" / "file").write_bytes(b"v1")
    (tree / "sub").chmod(0o555)
    tree.chmod(0o555)
    try:
        reference = capture_tree(place(work), store, sandboxed=True)
        expected = snapshot_of(tree)
    finally:
        tree.chmod(0o755)
        (tree / "sub").chmod(0o755)
    target = tmp_path / "target"
    stale = target / "tree" / "stale" / "inner"
    stale.mkdir(parents=True)
    (stale / "old").write_bytes(b"old")
    (stale / "old").chmod(0o444)
    stale.chmod(0o555)
    stale.parent.chmod(0)
    try:
        for _ in range(2):
            restore_tree(
                Place(target, ("tree",)),
                read_hierarchy(store, reference),
                store,
                sandboxed=True,
            )
            assert stat.S_IMODE((target / "tree").stat().st_mode) == 0o555
            assert snapshot_of(target / "tree") == expected
    finally:
        for directory, inner, _ in os.walk(target):
            for name in inner:
                os.chmod(Path(directory) / name, 0o755)


def test_an_empty_tree_leaves_a_read_only_mount_its_mode(
    store: LocalObjectStore, tmp_path: Path
) -> None:
    target = tmp_path / "mount"
    (target / "seed").mkdir(parents=True)
    (target / "seed").chmod(0o555)
    target.chmod(0o555)
    try:
        restore_tree(Place(target, ()), Directory(None, (), {}), store, sandboxed=True)
        assert not list(target.iterdir())
        assert stat.S_IMODE(target.stat().st_mode) == 0o555
    finally:
        target.chmod(0o755)


def test_a_directory_that_was_absent_stays_absent(
    store: LocalObjectStore, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    (target / "tree" / "seed").mkdir(parents=True)
    restore_tree(
        Place(target, ("tree",)), Directory(None, (), {}), store, sandboxed=True
    )
    assert not (target / "tree").exists()
    restore_tree(
        Place(target, ("no", "such")), Directory(None, (), {}), store, sandboxed=True
    )
    assert not (target / "no").exists()


def test_a_mount_keeps_its_directory_when_the_tree_is_empty(
    store: LocalObjectStore, tmp_path: Path
) -> None:
    target = tmp_path / "mount"
    target.mkdir()
    (target / "seed").write_bytes(b"x")
    restore_tree(Place(target, ()), Directory(None, (), {}), store, sandboxed=True)
    assert target.is_dir() and not list(target.iterdir())


def test_a_planted_link_is_not_written_through(
    store: LocalObjectStore, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep").write_bytes(b"outside")
    target.mkdir()
    (target / "parent").symlink_to(outside)
    nodes_ = read_hierarchy(store, stored_tree(store, [file_of(store, "keep", b"o")]))
    refused(
        RESTORE_REFUSED,
        lambda: restore_tree(
            Place(target, ("parent", "tree")), nodes_, store, sandboxed=True
        ),
        "cannot be entered",
    )
    # At the directory itself, or inside it, a link is removed and never followed.
    (target / "tree").symlink_to(outside)
    restore_tree(Place(target, ("tree",)), nodes_, store, sandboxed=True)
    assert not (target / "tree").is_symlink()
    assert (outside / "keep").read_bytes() == b"outside"
    (target / "tree" / "inner").symlink_to(outside)
    restore_tree(Place(target, ("tree",)), nodes_, store, sandboxed=True)
    assert sorted(os.listdir(outside)) == ["keep"]


@pytest.mark.parametrize("sandboxed", [False, True])
def test_an_imported_outward_link_follows_the_level(
    store: LocalObjectStore, tmp_path: Path, sandboxed: bool
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    hostile = stored_tree(
        store, [{"name": "a", "kind": "link", "target": "/etc/passwd"}]
    )

    def action() -> None:
        restore_tree(
            Place(target, ("tree",)),
            read_hierarchy(store, hostile),
            store,
            sandboxed=sandboxed,
        )

    if sandboxed:
        action()
        assert os.readlink(target / "tree" / "a") == "/etc/passwd"
    else:
        refused(RESTORE_REFUSED, action, "leaves the directory")
        assert not (target / "tree").exists()


def test_a_tampered_or_missing_object_fails_the_write_back(
    store: LocalObjectStore, tmp_path: Path
) -> None:
    target = tmp_path / "target"
    target.mkdir()
    node = file_of(store, "a", b"right")
    nodes_ = read_hierarchy(store, stored_tree(store, [node]))
    digest = cast(str, node["object"]["digest"])
    replace_row(tmp_path / "store", digest, b"wrong")
    with pytest.raises(ObjectIntegrityError):
        restore_tree(Place(target, ("tree",)), nodes_, store, sandboxed=True)
    delete_row(tmp_path / "store", digest)
    with pytest.raises(ObjectNotFoundError):
        restore_tree(Place(target, ("tree",)), nodes_, store, sandboxed=True)


def test_a_place_follows_the_mounts() -> None:
    work, attempt = Path("/w"), Path("/a")
    mounts = {"/data/x": "data-x"}
    assert place_of("a/b", work, attempt, mounts) == Place(work, ("a", "b"))
    assert place_of("/data/x", work, attempt, mounts) == Place(attempt / "data-x", ())
    assert place_of("/data/x/s/t", work, attempt, mounts) == Place(
        attempt / "data-x", ("s", "t")
    )
    refused(CAPTURE_REFUSED, lambda: place_of("/data/xy", work, attempt, mounts))


# Declarations -------------------------------------------------------------------------


def manifest(directories: list[str], data: dict[str, Any] | None = None) -> Manifest:
    document = {**MANIFEST, "snapshot_directories": directories}
    if data is not None:
        document["data"] = data
    return Manifest.from_document(document)


@pytest.mark.parametrize(
    ("directories", "data", "text"),
    [
        (["a", "a/b"], None, "inside"),
        (["/data/x"], None, "absolute"),
        (["/data/x"], {"d": {"mount": "/data/x", "mode": "ro"}}, "read-only"),
        (["/data/y"], {"d": {"mount": "/data/x"}}, "absolute"),
        (["a/b"], {"d": {"mount": "a", "mode": "ro"}}, "read-only"),
        (["a"], {"d": {"mount": "a/b", "mode": "ro"}}, "read-only"),
        (["../a"], None, "segment"),
        (["."], None, "segment"),
    ],
)
def test_a_directory_is_declared_where_it_can_be_kept(
    directories: list[str], data: dict[str, Any] | None, text: str
) -> None:
    with pytest.raises(DeclarationError, match=text):
        manifest(directories, data)


def test_a_directory_at_or_below_an_absolute_rw_mount_is_declared() -> None:
    data = {"d": {"mount": "/data/x"}, "r": {"mount": "seed"}}
    read = manifest(["/data/x/s", "seed", "other"], data)
    assert read.snapshot_directories == ("/data/x/s", "seed", "other")


@pytest.fixture(autouse=True)
def writable_afterwards(work: Path) -> Iterator[None]:
    """pytest removes its directories; a test may leave one locked."""
    yield
    for directory, inner, _ in os.walk(work):
        for name in inner:
            os.chmod(os.path.join(directory, name), 0o700)


def test_bubblewrap_s_information_is_read_to_its_end() -> None:
    """Bubblewrap writes its JSON in pieces and dies of `SIGPIPE` if the reader leaves at
    the piece with the pid, which only a loaded machine shows."""
    from awere.sandbox.backend import first_process as _first_process

    reader, writer = os.pipe()
    pieces = (b'{\n    "child-pid": 42', b',\n    "net-namespace": 1', b"\n}\n")

    def write() -> None:
        for piece in pieces:
            os.write(writer, piece)
            time.sleep(0.02)

    thread = threading.Thread(target=write)
    thread.start()
    try:
        assert _first_process(reader) == 42
        thread.join()
        os.set_blocking(reader, False)
        with pytest.raises(BlockingIOError):
            os.read(reader, 1)
    finally:
        os.close(reader)
        os.close(writer)


def outputs(
    output: list[str],
    snapshot: list[str] | None = None,
    data: dict[str, Any] | None = None,
    **more: Any,
) -> Manifest:
    document = {**MANIFEST, "output_directories": output, **more}
    if snapshot is not None:
        document["snapshot_directories"] = snapshot
    if data is not None:
        document["data"] = data
    return Manifest.from_document(document)


def test_output_directories_are_declared_by_the_rules_of_snapshot_directories() -> None:
    data = {"d": {"mount": "/data/x"}}
    found = outputs(["results", "/data/x/out"], ["workspace"], data)
    assert found.output_directories == ("results", "/data/x/out")
    assert found.to_document()["output_directories"] == ["results", "/data/x/out"]
    assert "output_directories" not in Manifest.from_document(MANIFEST).to_document()
    assert Manifest.from_document(found.to_document()) == found


@pytest.mark.parametrize(
    ("output", "snapshot", "data", "text"),
    [
        (["a", "a"], None, None, "repeat"),
        (["a", "a/b"], None, None, "inside"),
        (["a"], ["a"], None, "both a snapshot directory and an output directory"),
        (["a/b"], ["a"], None, "contains a/b"),
        (["a"], ["a/b"], None, "lies inside a"),
        (["/data/x"], None, None, "absolute"),
        (["/data/x"], None, {"d": {"mount": "/data/x", "mode": "ro"}}, "read-only"),
        (["../a"], None, None, "segment"),
        (["."], None, None, "segment"),
    ],
)
def test_output_directories_are_refused_where_nothing_can_be_read(
    output: list[str],
    snapshot: list[str] | None,
    data: dict[str, Any] | None,
    text: str,
) -> None:
    with pytest.raises(DeclarationError, match=text):
        outputs(output, snapshot, data)


def test_output_directories_need_no_snapshot() -> None:
    without = {**MANIFEST, "output_directories": ["results"], "snapshot": False}
    assert Manifest.from_document(without).output_directories == ("results",)
    with pytest.raises(DeclarationError):
        Manifest.from_document({**without, "version": 0})


# Export ------------------------------------------------------------------------------


def exported(store: LocalObjectStore, reference: CitedObjectReference) -> bytes:
    import io

    from awere.directories.tree_tar import write_tree_tar

    stream = io.BytesIO()
    write_tree_tar(stream, read_hierarchy(store, reference), store)
    return stream.getvalue()


def test_the_tar_of_a_tree_is_the_same_bytes_twice_and_holds_raw_names(
    store: LocalObjectStore, work: Path
) -> None:
    import io
    import tarfile

    base = os.fsencode(work / "tree")
    os.mkdir(base + b"/d\xe9")
    for raw in (b"d\xe9/in\xff", b"plain", b"%41", "\u00e9".encode()):
        with open(base + b"/" + raw, "wb") as handle:
            handle.write(raw)
    os.symlink("plain", base + b"/link")
    os.mkfifo(base + b"/pipe")
    reference = capture_tree(place(work), store, sandboxed=True)
    first = exported(store, reference)
    assert exported(store, capture_tree(place(work), store, sandboxed=True)) == first
    with tarfile.open(fileobj=io.BytesIO(first), errors="surrogateescape") as archive:
        names = [os.fsencode(member.name) for member in archive.getmembers()]
    assert names == [
        b"%41",
        b"d\xe9",
        b"d\xe9/in\xff",
        b"plain",
        "\u00e9".encode(),
    ]


def test_holds_asks_for_the_files_and_has_for_every_byte(
    store: LocalObjectStore, tmp_path: Path
) -> None:
    reference = store.put(b"x" * 100, media_type="application/octet-stream")
    missing = CitedObjectReference(
        "awere-object",
        "sha256:" + "cd" * 32,
        digest="sha256:" + "cd" * 32,
        media_type="application/octet-stream",
        size=100,
    )
    assert store.holds(reference) and not store.holds(missing)
    replace_row(tmp_path / "store", cast(str, reference.digest), b"y" * 100)
    assert store.holds(reference)
    assert not store.has(reference)


@pytest.mark.parametrize("extra", [0, 1])
def test_capture_and_read_count_descendants_excluding_the_root(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch, extra: int
) -> None:
    # Scale the cap for the real disk walk; the same comparison guards the full cap.
    monkeypatch.setattr(walking, "TREE_MAX_ENTRIES", 4)
    monkeypatch.setattr(trees, "TREE_MAX_ENTRIES", 4)
    (work / "tree" / "d").mkdir()
    for index in range(3 + extra):
        (work / "tree" / "d" / str(index)).touch()
    entries = [file_of(store, str(index), b"") for index in range(3 + extra)]
    reference = stored_tree(store, [subtree(store, "d", stored_tree(store, entries))])
    if extra:
        refused(
            CAPTURE_REFUSED,
            lambda: capture_tree(place(work), store, sandboxed=True),
            "4 entries",
        )
        refused(RESTORE_REFUSED, lambda: read_tree(store, reference), "4 entries")
    else:
        captured = capture_tree(place(work), store, sandboxed=True)
        assert len(read_tree(store, captured)) == 5
        assert len(read_tree(store, reference)) == 5


@pytest.mark.parametrize("extra", [0, 1])
def test_the_actual_entry_cap_counts_each_shared_subtree_occurrence(
    store: LocalObjectStore, extra: int
) -> None:
    from awere.schemas.documents import TREE_MAX_ENTRIES

    def shared(count: int) -> CitedObjectReference:
        if count < 2:
            return stored_tree(store, [fifo("a")] if count else [])
        size, odd = divmod(count - 2, 2)
        child = shared(size)
        entries = [subtree(store, "a", child), subtree(store, "b", child)]
        if odd:
            entries.append(fifo("c"))
        return stored_tree(store, entries)

    reference = shared(TREE_MAX_ENTRIES + extra)
    if extra:
        refused(
            RESTORE_REFUSED, lambda: read_hierarchy(store, reference), "1000000 entries"
        )
    else:
        assert read_hierarchy(store, reference).mode == 0o755


@pytest.mark.parametrize("extra", [0, 1])
def test_path_byte_limit_is_identical_at_capture_and_read(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch, extra: int
) -> None:
    # UTF-8 bytes, escaped bytes, separators, a directory and a link all count.
    raw = b"\xe9" * 10
    directory = name_text(raw)
    base = os.fsencode(work / "tree")
    os.mkdir(base + b"/" + raw)
    (work / "tree" / "\u00e9").touch()
    os.symlink(b"../\xe9", base + b"/" + raw + b"/l")
    reference = capture_tree(place(work), store, sandboxed=True)
    flat = read_tree(store, reference)
    limit = sum(len(cast(str, node["path"]).encode("utf-8")) for node in flat[1:])
    assert limit == len(directory.encode()) * 2 + 4
    monkeypatch.setattr(trees, "TREE_MAX_PATH_BYTES", limit - extra)
    if extra:
        refused(
            CAPTURE_REFUSED,
            lambda: capture_tree(place(work), store, sandboxed=True),
            "path text",
        )
        refused(RESTORE_REFUSED, lambda: read_tree(store, reference), "path text")
    else:
        assert capture_tree(place(work), store, sandboxed=True) == reference
        assert read_tree(store, reference) == flat


class _Discard:
    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        pass


def _peak(action: Callable[[], object]) -> int:
    gc.collect()
    tracemalloc.start()
    try:
        action()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def hostile_paths(
    store: LocalObjectStore, leaves: int, directory_name: bytes = b"\xe9" * 255
) -> CitedObjectReference:
    # At depth 196 a flat path is about 150 KB. Every name uses all 255 raw bytes.
    reference = stored_tree(
        store,
        [
            file_of(store, name_text(f"{index:04x}".encode() + b"\xff" * 251), b"")
            for index in range(leaves)
        ],
    )
    for _ in range(195):
        reference = stored_tree(
            store, [subtree(store, name_text(directory_name), reference)]
        )
    return reference


def test_a_hostile_tree_is_refused_before_flat_paths_exhaust_memory(
    store: LocalObjectStore,
) -> None:
    reference = hostile_paths(store, 3662)
    peak = _peak(
        lambda: refused(
            RESTORE_REFUSED,
            lambda: read_tree(store, reference),
            str(TREE_MAX_PATH_BYTES),
        )
    )
    # Reject the tree without materializing the flat path list.
    assert peak < 64 * 1024 * 1024


def test_restore_and_tar_keep_memory_bounded_near_the_path_limit(
    store: LocalObjectStore,
    tmp_path: Path,
    record_property: Callable[[str, object], None],
) -> None:
    from awere.directories.tree_tar import write_tree_tar

    reference = hostile_paths(store, 1500)
    # Overlayfs refuses ancestors past ~8 KB even with openat. Exercise real restore
    # at the same depth with 32-byte directory names and enough leaves to exceed
    # 100 MiB of flat path text; the tar uses the full 255-byte hostile names.
    restorable = hostile_paths(store, 6000, b"\xe9" * 32)
    target = tmp_path / "back"
    target.mkdir()

    def restore() -> None:
        restore_tree(
            Place(target, ("tree",)),
            read_hierarchy(store, restorable),
            store,
            sandboxed=False,
        )

    def export() -> None:
        report = write_tree_tar(
            cast(BinaryIO, _Discard()), read_hierarchy(store, reference), store
        )
        assert report.files == 1500 and report.directories == 195

    for name, action in [("restore", restore), ("tar", export)]:
        peak = _peak(action)
        record_property(f"{name}_peak_bytes", peak)
        assert peak < 64 * 1024 * 1024


@pytest.mark.parametrize("size", [4095, 4096])
def test_link_text_limit_counts_raw_bytes_not_the_escape(
    store: LocalObjectStore, size: int
) -> None:
    target = name_text(b"\xff" * size)
    reference = stored_tree(store, [{"name": "a", "kind": "link", "target": target}])
    if size == 4095:
        assert read_tree(store, reference)[1]["target"] == target
    else:
        refused(RESTORE_REFUSED, lambda: read_tree(store, reference), "no link text")


def test_a_raw_credential_in_non_utf8_link_text_is_never_persisted(
    store: LocalObjectStore, work: Path
) -> None:
    secret = b"\xffsecret\x80"
    os.symlink(secret, os.fsencode(work / "tree" / "link"))
    refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(place(work), store, sandboxed=True, credentials=[secret]),
        "credential",
    )
    assert not stored(store)


@pytest.mark.parametrize("target", [".", "../..", "bad\0FF/path", "a"])
def test_hierarchical_link_validation_keeps_the_capture_rules(
    store: LocalObjectStore, tmp_path: Path, target: str
) -> None:
    reference = stored_tree(
        store,
        [
            {"name": "a", "kind": "link", "target": target},
            {"name": "bad\0FF", "kind": "link", "target": "."},
        ],
    )
    root = tmp_path / "back"
    root.mkdir()
    if target in ("../..", "a"):
        refused(
            RESTORE_REFUSED,
            lambda: restore_tree(
                Place(root, ("tree",)),
                read_hierarchy(store, reference),
                store,
                sandboxed=False,
            ),
            "leaves the directory",
        )
        assert not (root / "tree").exists()
    else:
        restore_tree(
            Place(root, ("tree",)),
            read_hierarchy(store, reference),
            store,
            sandboxed=False,
        )
        assert (root / "tree" / "a").is_symlink()


@pytest.mark.parametrize("limit", ["entries", "paths"])
def test_capture_bounds_directory_enumeration_before_opening_children(
    store: LocalObjectStore, work: Path, monkeypatch: pytest.MonkeyPatch, limit: str
) -> None:
    base = os.fsencode(work / "tree")
    for index in range(3):
        with open(base + b"/" + str(index).encode() + b"\xff" * 254, "wb"):
            pass
    if limit == "entries":
        monkeypatch.setattr(walking, "TREE_MAX_ENTRIES", 2)
    else:
        monkeypatch.setattr(trees, "TREE_MAX_PATH_BYTES", 1000)

    def no_open(*_: object) -> int:
        raise AssertionError("all names must fit before opening any child")

    monkeypatch.setattr(walking, "_hold", no_open)
    refused(
        CAPTURE_REFUSED,
        lambda: capture_tree(Place(work / "tree", ()), store, sandboxed=True),
    )


def test_snapshot_directory_reference_matches_byte_and_socket_rules() -> None:
    guide = (
        Path(__file__).resolve().parents[2] / "docs/reference/sdk-state.md"
    ).read_text()
    assert (
        "| Socket | Recorded as a node without content and omitted on restore, with a notice |"
        in guide
    )
    assert (
        "| Name or link text that is not UTF-8 | Preserved byte for byte using the directory tree's byte escape |"
        in guide
    )


def test_cached_subtree_size_checked_on_every_reference(
    store: LocalObjectStore,
) -> None:
    child = stored_tree(store, [])
    entries = [subtree(store, name, child) for name in ("a", "b")]
    entries[1]["tree"]["size"] += 1
    with pytest.raises(DirectoryRefused, match="size"):
        read_tree(store, stored_tree(store, entries))
