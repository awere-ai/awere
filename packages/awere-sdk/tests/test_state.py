"""The exact state of the Python SDK (docs/reference/sdk-state.md, Records): tuples, sets, bytes, dataclasses and the
shared-reference refusal, `sdk.FileState` and `sdk.DirectoryState`, the layout of entries
and the file-backed object store."""

from __future__ import annotations

import asyncio
import dataclasses
import os
import stat
from collections import OrderedDict, namedtuple
from collections.abc import Callable
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import AsyncMock, Mock

import pytest
from engine_support import (
    Base,
    Config,
    Gallery,
    Holds,
    Part,
    call,
    copy_objects,
    environment,
    fields,
    item,
    make,
    new_engine,
    part,
    restore,
)

import awere_sdk as sdk
from awere_sdk._blobs import STANDALONE_BYTES, split_path
from awere_sdk._engine import Engine
from awere_sdk._handler import SdkHandler
from awere_sdk._manifest import declarations
from awere_sdk._protocol.filestore import FileChanged, FileObjectBackend
from awere_sdk._protocol.handshake import HostProfile
from awere_sdk._protocol.host import CallContext, HostConnection
from awere_sdk._protocol.objects import MemoryObjectBackend
from awere_sdk._protocol.snapshot import Entries, entry_id
from awere_sdk._state import decode
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import canonical_bytes

# Helpers -------------------------------------------------------------------------------


def start(
    component: sdk.Component[Any, Any],
    objects: Any = None,
    *,
    scratch: Path | None = None,
    workspace: dict[str, str] | None = None,
    absolute_paths: bool = False,
) -> Engine:
    return make(
        component,
        objects=objects,
        scratch=scratch,
        workspace=workspace,
        absolute_paths=absolute_paths,
    )


def state_of(engine: Engine) -> Any:
    return cast(Any, engine.component).state


def round_trip(state: object) -> tuple[Any, dict[str, wire.SnapshotEntry]]:
    objects = MemoryObjectBackend()
    first = start(Holds(state), objects)
    entries = first.capture()
    second = start(Holds(), objects)
    assert restore(second, entries) is None
    return state_of(second), entries


# Exact types ---------------------------------------------------------------------------


def test_tuples_sets_frozensets_and_bytes_come_back_exactly() -> None:
    value = {
        "t": (1, "a", (2, 3), [4, (5,)]),
        "s": {3, 1, 2},
        "f": frozenset({"x", "y"}),
        "b": b"\x00\xffbytes",
        "ba": bytearray(b"mutable"),
        "nested": {
            "set_of_tuples": {(1, 2), (0, 5)},
            "tuple_of_sets": ({1}, frozenset()),
        },
        "empty": ((), set(), frozenset(), b"", bytearray()),
    }
    restored, _ = round_trip(fields(**value))
    for name, expected in value.items():
        got = getattr(restored, name)
        assert got == expected, name
        assert type(got) is type(expected), name
    assert type(restored.t[3]) is list and type(restored.t[3][1]) is tuple
    assert type(restored.nested["set_of_tuples"]) is set
    assert all(type(m) is tuple for m in restored.nested["set_of_tuples"])
    assert type(restored.nested["tuple_of_sets"][0]) is set
    assert type(restored.nested["tuple_of_sets"][1]) is frozenset
    assert type(restored.ba) is bytearray and type(restored.b) is bytes


def test_a_state_that_is_a_tuple_or_a_set_restores_exactly() -> None:
    restored, entries = round_trip(({1, 2}, (3, b"x")))
    assert restored == ({1, 2}, (3, b"x"))
    assert type(restored) is tuple and type(restored[0]) is set
    assert part(entries, "sdk")["author"] == {"layout": "value"}


def test_fractions_come_back_exactly_also_in_sets_and_as_dictionary_values() -> None:
    """Times are `Fraction`s, so a `Requested` can stay in the state."""
    huge = Fraction(10**40 + 1, 3 * 10**30)
    value = {
        "one": Fraction(1, 3),
        "negative": Fraction(-7, 2),
        "whole": Fraction(5),
        "zero": Fraction(0),
        "huge": huge,
        "in_set": {Fraction(1, 3), Fraction(1, 2), Fraction(2)},
        "in_frozenset": frozenset({Fraction(3, 4)}),
        "as_values": {"b": Fraction(1, 7), "a": [Fraction(2, 7), (Fraction(3, 7),)]},
        "text": "1/3",
    }
    restored, entries = round_trip(fields(**value))
    for name, expected in value.items():
        got = getattr(restored, name)
        assert got == expected, name
        assert type(got) is type(expected), name
    assert all(type(m) is Fraction for m in restored.in_set)
    assert type(restored.as_values["b"]) is Fraction
    assert type(restored.as_values["a"][0]) is Fraction
    assert type(restored.as_values["a"][1][0]) is Fraction
    assert part(entries)["value"]["one"] == "1/3"
    assert part(entries)["value"]["whole"] == "5/1"
    restored, _ = round_trip(Fraction(9, 4))
    assert restored == Fraction(9, 4) and type(restored) is Fraction


def test_equal_sets_of_fractions_are_saved_in_one_fixed_order() -> None:
    members = [Fraction(n, 7) for n in range(1, 8)]
    one = start(Holds(fields(s=set(members)))).capture()
    other = start(Holds(fields(s=set(reversed(members))))).capture()
    assert {k: entry_id(e) for k, e in one.items()} == {
        k: entry_id(e) for k, e in other.items()
    }


def test_a_fraction_subclass_is_refused_and_a_forged_fraction_record_too() -> None:
    class Exact(Fraction):
        pass

    with pytest.raises(sdk.AuthorError, match="Exact.*cannot keep exactly"):
        start(Holds(fields(f=Exact(1, 2)))).capture()
    record = {"pointer": "", "kind": "fraction"}
    assert decode("-6/5", [record], cast(Any, None)) == Fraction(-6, 5)
    for forged in ("2/4", "1/0", "x/2", "1.5/2", "01/2", "1/-2", "1", " 1/2", 3, None):
        with pytest.raises(ValueError, match="fraction"):
            decode(forged, [record], cast(Any, None))


def test_equal_sets_are_saved_in_one_fixed_order() -> None:
    forward = {f"k{i}" for i in range(50)}
    backward: set[str] = set()
    for i in reversed(range(50)):
        backward.add(f"k{i}")
    one = start(
        Holds(fields(s=forward, t={(2, 1), (1, 2)}, f=frozenset(forward)))
    ).capture()
    other = start(
        Holds(fields(s=backward, t={(1, 2), (2, 1)}, f=frozenset(backward)))
    ).capture()
    assert {k: entry_id(e) for k, e in one.items()} == {
        k: entry_id(e) for k, e in other.items()
    }
    members = part(one)["value"]["s"]
    assert members == sorted(members)  # text members, by their encoded form


def test_records_name_the_types_by_json_pointer() -> None:
    entries = start(Holds(fields(a={"x/y": (1, {2})}))).capture()
    records = {(r["pointer"], r["kind"]) for r in part(entries)["records"]}
    assert records == {("/a/x~1y", "tuple"), ("/a/x~1y/1", "set")}
    assert part(entries)["value"] == {"a": {"x/y": [1, [2]]}}


def test_subclasses_are_refused_because_they_would_come_back_as_their_base() -> None:
    Point = namedtuple("Point", "x y")
    with pytest.raises(sdk.AuthorError, match="Point.*cannot keep exactly"):
        start(Holds(fields(p=Point(1, 2)))).capture()
    with pytest.raises(sdk.AuthorError, match="OrderedDict"):
        start(Holds(fields(d=OrderedDict(a=1)))).capture()
    with pytest.raises(sdk.AuthorError, match="state field 'd' has the key 1"):
        start(Holds(fields(d={1: "a"}))).capture()
    with pytest.raises(sdk.AuthorError, match="member of a set"):
        start(Holds(fields(s={sdk.Object(b"x")})), MemoryObjectBackend()).capture()


# Shared references -------------------------------------------------------------------


def test_a_list_reached_twice_is_refused_naming_both_places() -> None:
    shared = [1, 2]
    with pytest.raises(
        sdk.AuthorError,
        match=r"one list from two places: state field 'a' at /x and state field 'b' at /0",
    ):
        start(Holds(fields(a={"x": shared}, b=[shared]))).capture()
    inner: dict[str, object] = {}
    with pytest.raises(
        sdk.AuthorError,
        match=r"one dict from two places: state field 'm' at /p and state field 'm' at /q",
    ):
        start(Holds(fields(m={"p": inner, "q": inner}))).capture()
    with pytest.raises(
        sdk.AuthorError, match=r"one list from two places: the state at /a and"
    ):
        start(Holds({"a": shared, "b": shared})).capture()


def test_a_state_that_holds_itself_is_refused() -> None:
    loop: list[object] = []
    loop.append(loop)
    with pytest.raises(sdk.AuthorError, match="refers back to itself"):
        start(Holds(fields(a=loop))).capture()


def test_the_same_immutable_value_may_appear_twice() -> None:
    twin = (1, 2)
    text = "same"
    restored, _ = round_trip(fields(a=[twin, twin], b=[text, text]))
    assert restored.a == [(1, 2), (1, 2)]


# Dataclasses in the state ------------------------------------------------------------


@dataclass(frozen=True)
class Point:
    x: int
    y: int


@dataclass
class Inner:
    points: list[Point]
    tags: set[str]
    raw: bytes


@dataclass
class Outer:
    inner: Inner
    label: str
    pair: tuple[Point, Point]
    waiting: sdk.Pending[Any] | None = None


def outer() -> Outer:
    return Outer(
        inner=Inner(points=[Point(1, 2)], tags={"b", "a"}, raw=b"\x00raw"),
        label="x",
        pair=(Point(0, 0), Point(1, 1)),
        waiting=sdk.Pending("inst-rq1", "ask", {"turn": 3}),
    )


def test_nested_dataclasses_restore_exactly_by_their_class() -> None:
    restored, entries = round_trip(outer())
    assert restored == outer()
    assert type(restored) is Outer and type(restored.inner) is Inner
    assert type(restored.inner.points[0]) is Point and type(restored.pair) is tuple
    assert type(restored.inner.tags) is set and type(restored.waiting) is sdk.Pending
    assert part(entries, "sdk")["author"]["class"] == "test_state:Outer"
    classes = {
        r["pointer"]: r["class"]
        for r in part(entries)["records"]
        if r["kind"] == "dataclass"
    }
    assert classes == {
        "/inner": "test_state:Inner",
        "/inner/points/0": "test_state:Point",
        "/pair/0": "test_state:Point",
        "/pair/1": "test_state:Point",
        "/waiting": "awere_sdk._component:Pending",
    }
    assert part(entries)["value"]["inner"]["points"] == [{"x": 1, "y": 2}]


def test_a_dataclass_inside_another_state_value_round_trips() -> None:
    restored, _ = round_trip(fields(things={"o": outer()}, schema=Config(name="z")))
    assert restored.things == {"o": outer()}
    assert restored.schema == Config(name="z") and type(restored.schema) is Config


def test_a_frozen_dataclass_may_be_shared_and_a_mutable_one_may_not() -> None:
    point = Point(1, 2)
    restored, _ = round_trip(fields(a=[point, point], b=point))
    assert restored.a == [Point(1, 2), Point(1, 2)] and restored.b == Point(1, 2)
    inner = Inner(points=[], tags=set(), raw=b"")
    with pytest.raises(
        sdk.AuthorError,
        match=r"one Inner from two places: state field 'a' and state field 'b' at /0",
    ):
        start(Holds(fields(a=inner, b=[inner])), MemoryObjectBackend()).capture()


def test_a_dataclass_defined_in_a_function_is_refused() -> None:
    @dataclass
    class Local:
        n: int

    with pytest.raises(sdk.AuthorError, match="Local.*inside a function"):
        start(Holds(fields(a=[Local(1)]))).capture()
    with pytest.raises(sdk.AuthorError, match="Local.*inside a function"):
        start(Holds(Local(1))).capture()


CREATED: list[int] = []


@dataclass
class Counted:
    n: int

    def __post_init__(self) -> None:
        CREATED.append(self.n)


def test_a_restore_makes_dataclasses_without_calling_init() -> None:
    CREATED.clear()
    state = Counted(5)
    nested = fields(c=Counted(6), cs=[Counted(7)])
    assert CREATED == [5, 6, 7]
    restored, _ = round_trip(state)
    again, _ = round_trip(nested)
    assert CREATED == [5, 6, 7]  # before the comparisons below make more
    assert restored == Counted(5) and type(restored) is Counted
    assert again.c == Counted(6) and again.cs == [Counted(7)]


# Delayed outputs carry no base64 -----------------------------------------------------


def test_a_delayed_output_keeps_its_objects_as_records_not_as_base64() -> None:
    png = sdk.Object(b"delayed-image", "image/png")

    class C(Base):
        gallery = sdk.Out(Gallery)

        def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            ctx.emit(self.gallery, Gallery(parts=[Part(image=png, text="1")]), after=1)

    engine = start(C(), MemoryObjectBackend())
    call(engine, inputs=(item(),), bound=0)
    entries = engine.capture()
    document = part(entries, "sdk")
    text = canonical_bytes(document).decode()
    assert "data" not in document["steps"] and "base64" not in text
    (step,) = document["steps"].values()
    (output,) = step["outputs"]
    (located,) = output["objects"]
    assert located["kind"] == "object" and located["media_type"] == "image/png"
    assert located["pointer"] == "/parts/0/image"
    held = entries[located["entry"]]
    assert isinstance(held, wire.SnapshotEntryBinary) and held.object.size > 0


# The layout of entries ---------------------------------------------------------------


def test_many_small_objects_are_a_bounded_number_of_entries() -> None:
    objects = MemoryObjectBackend()
    blobs = {f"k{i}": sdk.Object(b"%d" % i + b"x" * 200) for i in range(5000)}
    engine = start(Holds(fields(blobs=blobs)), objects)
    entries = engine.capture()
    groups = [k for k in entries if k.startswith("blobs/")]
    assert 1 <= len(groups) <= 256 and len(entries) < 300
    fresh = start(Holds(), objects)
    assert restore(fresh, entries) is None
    assert state_of(fresh).blobs == blobs
    # A second capture of the unchanged state is the same entries (no group rebuilt).
    again = engine.capture()
    assert {k: entry_id(e) for k, e in again.items()} == {
        k: entry_id(e) for k, e in entries.items()
    }


def test_a_large_object_is_an_entry_of_its_own_and_a_change_touches_one_entry() -> None:
    objects = MemoryObjectBackend()
    big = sdk.Object(b"B" * (STANDALONE_BYTES + 10))
    engine = start(Holds(fields(big=big, small=sdk.Object(b"s"))), objects)
    first = engine.capture()
    alone = [k for k in first if k.startswith("blob/")]
    assert len(alone) == 1
    assert cast(wire.SnapshotEntryBinary, first[alone[0]]).object.size == len(big.data)
    state_of(engine).small = sdk.Object(b"t")
    second = engine.capture()
    changed = {k for k in second if entry_id(second[k]) != entry_id(first[k])}
    assert alone[0] not in changed and changed <= {"author", "blobs/000"}


def test_a_state_of_bytes_needs_a_host_that_serves_objects() -> None:
    with pytest.raises(sdk.AuthorError, match="serves no objects"):
        start(Holds(fields(b=b"x"))).capture()


# FileState and DirectoryState ---------------------------------------------------------


def make_tree(root: Path) -> None:
    (root / "empty").mkdir()
    (root / "sub" / "deep").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"alpha")
    (root / "sub" / "run.sh").write_bytes(b"#!/bin/sh\necho hi\n")
    os.chmod(root / "sub" / "run.sh", 0o755)
    (root / "sub" / "deep" / "big.bin").write_bytes(os.urandom(100) * 20_000)
    (root / "sub" / "deep" / "zero").write_bytes(b"")


def tree(root: Path) -> dict[str, tuple[str, bytes | None, bool]]:
    result: dict[str, tuple[str, bytes | None, bool]] = {}
    for path in sorted(root.rglob("*")):
        below = path.relative_to(root).as_posix()
        if path.is_dir():
            result[below] = ("dir", None, False)
        else:
            result[below] = (
                "file",
                path.read_bytes(),
                bool(path.stat().st_mode & stat.S_IXUSR),
            )
    return result


def test_a_file_object_is_read_at_capture_and_written_back_before_restore(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "first"
    scratch.mkdir()
    (scratch / "dir").mkdir()
    target = scratch / "dir" / "model.bin"
    target.write_bytes(b"weights" * 300_000)  # 2 MiB: an entry of its own
    os.chmod(target, 0o755)
    small = scratch / "note.txt"
    small.write_text("note")
    backend = FileObjectBackend(tmp_path / "objects")
    engine = start(
        Holds(
            fields(model=sdk.FileState(target), note=sdk.FileState(small), keep=(1,))
        ),
        backend,
        scratch=scratch,
    )
    entries = engine.capture()
    records = {r["pointer"]: r for r in part(entries)["records"]}
    assert (
        records["/model"]["root"] == "scratch"
        and records["/model"]["path"] == "dir/model.bin"
    )
    assert records["/model"]["exec"] is True and records["/note"]["exec"] is False
    assert records["/model"]["member"] is None  # an entry of its own, served in place
    model = cast(wire.SnapshotEntryBinary, entries[records["/model"]["entry"]]).object
    assert model.size == 2_100_000 and backend.holds(model.digest)
    assert model.digest in backend._external  # no copy was made
    # A new attempt: another scratch directory, empty. The files are back before restore.
    second_scratch = tmp_path / "second"
    second_scratch.mkdir()

    class Probe(Holds):
        def restore(
            self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
        ) -> Any:
            self.seen = {
                item.name: (value.path.read_bytes()[:7], value.path)
                for item in dataclasses.fields(state)
                if isinstance(value := getattr(state, item.name), sdk.FileState)
            }
            return super().restore(ctx, config, state, previous=previous)

    fresh = start(
        Probe(), FileObjectBackend(tmp_path / "objects2"), scratch=second_scratch
    )
    copy_objects(backend, fresh.objects, entries)  # the framework fetches them first
    assert restore(fresh, entries, scratch=second_scratch) is None
    restored: Any = state_of(fresh)
    assert restored.model == sdk.FileState(second_scratch / "dir" / "model.bin")
    assert restored.keep == (1,)
    assert (second_scratch / "dir" / "model.bin").read_bytes() == target.read_bytes()
    assert os.access(second_scratch / "dir" / "model.bin", os.X_OK)
    assert not os.access(second_scratch / "note.txt", os.X_OK)
    assert cast(Any, fresh.component).seen["model"][0] == b"weights"


def test_a_directory_object_keeps_content_modes_and_empty_directories(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "one"
    scratch.mkdir()
    directory = scratch / "work"
    directory.mkdir()
    make_tree(directory)
    objects = FileObjectBackend(tmp_path / "o1")
    engine = start(
        Holds(fields(work=sdk.DirectoryState(directory))), objects, scratch=scratch
    )
    entries = engine.capture()
    (record,) = part(entries)["records"]
    assert record["kind"] == "directory" and record["path"] == "work"
    kinds = {item["path"]: item["kind"] for item in record["tree"]}
    assert kinds["empty"] == "directory" and kinds["sub/deep/big.bin"] == "file"
    # Small files are packed together; the 2 MB file is an entry of its own.
    members = {
        item["path"]: item["member"]
        for item in record["tree"]
        if item["kind"] == "file"
    }
    assert members["sub/deep/big.bin"] is None and members["a.txt"] is not None
    other = tmp_path / "two"
    other.mkdir()
    fresh = start(Holds(), FileObjectBackend(tmp_path / "o2"), scratch=other)
    copy_objects(objects, fresh.objects, entries)
    assert restore(fresh, entries, scratch=other) is None
    assert tree(other / "work") == tree(directory)
    assert state_of(fresh).work == sdk.DirectoryState(other / "work")


class Mounted(Holds):
    """Two data mounts; its restore sees what is in them."""

    files = sdk.Data(mount="data/files")
    single = sdk.Data(mount="data/single")

    def restore(
        self, ctx: sdk.Context, config: Config, state: Any, *, previous: Config
    ) -> Any:
        self.seen = (
            tree(self.files.path),
            (self.single.path / "x.txt").read_text(),
        )
        return super().restore(ctx, config, state, previous=previous)


def test_files_at_a_data_mount_are_restored_over_its_fresh_content(
    tmp_path: Path,
) -> None:
    """The framework unpacks the data mounts before the restore call: a DirectoryState
    at a mount empties it first, a FileState there overwrites the file, and the rest of
    the mount stays."""
    first = tmp_path / "first"
    make_tree_at = first / "data" / "files"
    make_tree_at.mkdir(parents=True)
    make_tree(make_tree_at)
    (first / "data" / "single").mkdir()
    (first / "data" / "single" / "x.txt").write_text("saved")
    objects = FileObjectBackend(tmp_path / "o1")
    state = fields(
        tree=sdk.DirectoryState(make_tree_at),
        one=sdk.FileState(first / "data" / "single" / "x.txt"),
    )
    entries = start(Mounted(state), objects, scratch=first).capture()

    def fresh_mounts(scratch: Path) -> None:
        (scratch / "data" / "files" / "old").mkdir(parents=True)
        (scratch / "data" / "files" / "fresh.txt").write_text("initial")
        (scratch / "data" / "files" / "old" / "deep.txt").write_text("initial")
        (scratch / "data" / "single").mkdir()
        (scratch / "data" / "single" / "x.txt").write_text("initial")
        (scratch / "data" / "single" / "other.txt").write_text("kept")

    second = tmp_path / "second"
    fresh_mounts(second)
    fresh = start(Mounted(), FileObjectBackend(tmp_path / "o2"), scratch=second)
    copy_objects(objects, fresh.objects, entries)
    assert restore(fresh, entries, scratch=second) is None
    assert tree(second / "data" / "files") == tree(make_tree_at)
    assert (second / "data" / "single" / "x.txt").read_text() == "saved"
    assert (second / "data" / "single" / "other.txt").read_text() == "kept"
    assert cast(Mounted, fresh.component).seen == (tree(make_tree_at), "saved")
    assert state_of(fresh).tree == sdk.DirectoryState(second / "data" / "files")
    # The same places that are not data mounts are not overwritten.
    third = tmp_path / "third"
    fresh_mounts(third)
    plain = start(Holds(), FileObjectBackend(tmp_path / "o3"), scratch=third)
    copy_objects(objects, plain.objects, entries)
    assert "cannot be written back" in str(restore(plain, entries, scratch=third))
    assert (third / "data" / "single" / "x.txt").read_text() == "initial"


def test_an_unchanged_directory_is_the_same_entries_and_one_changed_file_alone_differs(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "work"
    directory.mkdir()
    make_tree(directory)
    engine = start(
        Holds(fields(work=sdk.DirectoryState(directory))),
        FileObjectBackend(tmp_path / "o"),
        scratch=tmp_path,
    )
    first = engine.capture()
    same = engine.capture()
    assert {k: entry_id(e) for k, e in same.items()} == {
        k: entry_id(e) for k, e in first.items()
    }
    (directory / "sub" / "deep" / "big.bin").write_bytes(b"new" * 1_000_000)
    second = engine.capture()
    changed = {
        k
        for k in second
        if entry_id(second[k]) != entry_id(first.get(k, second[k])) or k not in first
    }
    assert any(k.startswith("blob/") for k in changed)
    assert "blobs/000" not in changed or len(changed) <= 3


def test_absolute_data_mount_needs_a_snapshot_directory(tmp_path: Path) -> None:
    class Inbox(Holds):
        inbox = sdk.Data(mount="/app/inbox")

    mount = tmp_path / "app" / "inbox"
    mount.mkdir(parents=True)
    engine = new_engine(
        Inbox(fields(work=sdk.DirectoryState(mount))),
        objects=FileObjectBackend(tmp_path / "objects"),
    )
    engine.absolute_root = tmp_path
    engine.initialize(
        wire.InitializeBody(
            config={}, environment=environment(tmp_path / "scratch"), t0=0, timebase=1
        )
    )
    with pytest.raises(
        sdk.AuthorError, match="absolute data mount.*snapshot directory"
    ):
        engine.capture()


def test_paths_outside_the_framework_roots_are_refused_at_capture(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    outside = tmp_path / "elsewhere.txt"
    outside.write_text("x")
    engine = start(
        Holds(fields(f=sdk.FileState(outside))),
        FileObjectBackend(tmp_path / "o"),
        scratch=scratch,
    )
    with pytest.raises(
        sdk.AuthorError, match="not inside a directory that the framework gave"
    ):
        engine.capture()
    with pytest.raises(sdk.AuthorError, match="absolute path"):
        sdk.FileState("relative/name")


def test_a_host_that_may_record_absolute_paths_restores_them(tmp_path: Path) -> None:
    outside = tmp_path / "stable" / "x.txt"
    outside.parent.mkdir()
    outside.write_text("content")
    objects = FileObjectBackend(tmp_path / "o")
    engine = start(
        Holds(fields(f=sdk.FileState(outside))), objects, absolute_paths=True
    )
    entries = engine.capture()
    (record,) = part(entries)["records"]
    assert record["root"] == "" and record["path"] == str(outside)
    outside.unlink()
    fresh = start(Holds(), objects, absolute_paths=True)
    assert restore(fresh, entries) is None
    assert outside.read_text() == "content"
    other = start(Holds(), objects)
    assert "absolute path" in str(restore(other, entries))


def test_a_directory_root_or_a_file_reached_through_a_link_is_refused(
    tmp_path: Path,
) -> None:
    """A DirectoryState or FileState names a real path: the SDK does not follow a link
    to find it. (Links inside a DirectoryState are kept, below.)"""
    directory = tmp_path / "work"
    directory.mkdir()
    link = tmp_path / "linked"
    link.symlink_to(directory)
    engine = start(
        Holds(fields(w=sdk.DirectoryState(link))),
        FileObjectBackend(tmp_path / "o2"),
        scratch=tmp_path,
    )
    with pytest.raises(sdk.AuthorError, match="symbolic link"):
        engine.capture()
    target = tmp_path / "t.txt"
    target.write_text("x")
    alias = tmp_path / "alias.txt"
    alias.symlink_to(target)
    engine = start(
        Holds(fields(f=sdk.FileState(alias))),
        FileObjectBackend(tmp_path / "o3"),
        scratch=tmp_path,
    )
    with pytest.raises(sdk.AuthorError, match="symbolic link"):
        engine.capture()


def _capture_directory(
    tmp_path: Path, directory: Path
) -> tuple[dict[str, wire.SnapshotEntry], FileObjectBackend, dict[str, Any]]:
    objects = FileObjectBackend(tmp_path / "objects")
    entries = start(
        Holds(fields(w=sdk.DirectoryState(directory))),
        objects,
        scratch=directory.parent,
    ).capture()
    (record,) = part(entries)["records"]
    return entries, objects, {item["path"]: item for item in record["tree"]}


def test_links_inside_a_directory_are_kept_as_their_text_and_never_followed(
    tmp_path: Path,
) -> None:
    """A symbolic link is kept as link text and never
    followed; a link that stays inside the directory, through other links too, is
    restored as the same link."""
    scratch = tmp_path / "one"
    directory = scratch / "work"
    (directory / "sub").mkdir(parents=True)
    (directory / "real").write_text("x")
    (directory / "same").symlink_to("real")
    (directory / "sub" / "up").symlink_to("../real")
    (directory / "folder").symlink_to("sub", target_is_directory=True)
    (directory / "through").symlink_to("folder/up")  # a chain that stays inside
    (directory / "dangling").symlink_to("sub/not-yet")
    (directory / "root").symlink_to(".")
    entries, objects, tree = _capture_directory(scratch, directory)
    assert tree["same"] == {"path": "same", "kind": "link", "target": "real"}
    assert tree["through"]["target"] == "folder/up"
    assert "sub/up" in tree and "folder/up" not in tree  # never followed
    other = tmp_path / "two"
    other.mkdir()
    fresh = start(Holds(), FileObjectBackend(tmp_path / "o2"), scratch=other)
    copy_objects(objects, fresh.objects, entries)
    assert restore(fresh, entries, scratch=other) is None
    work = other / "work"
    for name, text in (
        ("same", "real"),
        ("sub/up", "../real"),
        ("folder", "sub"),
        ("through", "folder/up"),
        ("dangling", "sub/not-yet"),
        ("root", "."),
    ):
        assert (work / name).is_symlink() and os.readlink(work / name) == text
    assert (work / "through").read_text() == "x"


@pytest.mark.parametrize(
    ("name", "text", "why"),
    [
        ("absolute", "/etc/passwd", "absolute path"),
        ("parent", "../outside", "climbs above the directory"),
        ("deep", "sub/../../outside", "climbs above the directory"),
        # Each link alone stays inside; the chain escapes: `sub/up` is the directory
        # itself, and `..` from there leaves it.
        ("chain", "sub/up/..", "climbs above the directory"),
        ("loop", "loop", "more than 40 links"),
    ],
)
def test_a_link_that_resolves_outside_the_directory_is_refused_at_capture(
    tmp_path: Path, name: str, text: str, why: str
) -> None:
    """The no-sandbox rule: resolved step by step through chains."""
    directory = tmp_path / "work"
    (directory / "sub").mkdir(parents=True)
    (directory / "sub" / "up").symlink_to("..")
    (directory / name).symlink_to(text)
    with pytest.raises(sdk.AuthorError, match="resolves outside") as refused:
        _capture_directory(tmp_path, directory)
    assert why in str(refused.value) and "no-sandbox rule" in str(refused.value)
    assert str(directory / name) in str(refused.value)


def test_a_fifo_in_a_directory_round_trips_with_its_mode(tmp_path: Path) -> None:
    scratch = tmp_path / "one"
    directory = scratch / "work"
    directory.mkdir(parents=True)
    os.mkfifo(directory / "pipe")
    os.chmod(directory / "pipe", 0o640)
    entries, objects, tree = _capture_directory(scratch, directory)
    assert tree["pipe"] == {"path": "pipe", "kind": "fifo", "mode": 0o640}
    other = tmp_path / "two"
    other.mkdir()
    fresh = start(Holds(), FileObjectBackend(tmp_path / "o2"), scratch=other)
    copy_objects(objects, fresh.objects, entries)
    assert restore(fresh, entries, scratch=other) is None
    status = os.lstat(other / "work" / "pipe")
    assert stat.S_ISFIFO(status.st_mode) and stat.S_IMODE(status.st_mode) == 0o640


def test_a_socket_in_a_directory_is_refused_naming_its_path_and_type(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket

    directory = tmp_path / "work"
    directory.mkdir()
    monkeypatch.chdir(directory)  # a relative name: socket paths are short
    with socket.socket(socket.AF_UNIX) as listening:
        listening.bind("sock")
        with pytest.raises(sdk.AuthorError) as refused:
            _capture_directory(tmp_path, directory)
    message = str(refused.value)
    assert f"{directory / 'sock'} is a socket" in message
    assert "refuses sockets and devices" in message


@pytest.mark.parametrize("text", ["../../escape", "/tmp", "../inner/../.."])
def test_a_checkpoint_that_plants_an_outward_link_is_refused_at_restore(
    tmp_path: Path, text: str
) -> None:
    """A checkpoint imported from elsewhere is data: its state must not plant a link
    that redirects the component's writes."""
    scratch = tmp_path / "one"
    directory = scratch / "work"
    (directory / "inner").mkdir(parents=True)
    (directory / "a.txt").write_text("a")
    (directory / "inner" / "link").symlink_to("../a.txt")
    entries, objects, _ = _capture_directory(scratch, directory)
    forged = dict(entries)
    document = part(entries)
    for entry in document["records"][0]["tree"]:
        if entry["kind"] == "link":
            entry["target"] = text
    forged["author"] = wire.SnapshotEntryJson(value=document)
    other = tmp_path / "two"
    other.mkdir()
    fresh = start(Holds(), FileObjectBackend(tmp_path / "o2"), scratch=other)
    copy_objects(objects, fresh.objects, forged)
    refused = str(restore(fresh, forged, scratch=other))
    assert "resolves outside" in refused and "no-sandbox rule" in refused
    assert not (other / "work").exists()  # refused before anything is written


def test_a_granted_credential_in_a_file_is_refused(tmp_path: Path) -> None:
    (tmp_path / "f.txt").write_text("the token is s3cr3t-value here")
    engine = start(
        Holds(fields(f=sdk.FileState(tmp_path / "f.txt"))),
        FileObjectBackend(tmp_path / "o"),
        scratch=tmp_path,
    )
    engine.credentials = {"token": "s3cr3t-value"}
    with pytest.raises(sdk.AuthorError, match="holds a granted credential"):
        engine.capture()


def test_the_sdk_private_directory_is_left_out_of_a_directory(tmp_path: Path) -> None:
    backend = FileObjectBackend(tmp_path / ".private")
    (tmp_path / "a.txt").write_text("a")
    engine = start(
        Holds(fields(w=sdk.DirectoryState(tmp_path))), backend, scratch=tmp_path
    )
    (record,) = part(engine.capture())["records"]
    assert [i["path"] for i in record["tree"]] == ["a.txt"]


def test_a_restore_into_the_scratch_directory_itself_ignores_the_private_directory(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    (source / "a.txt").write_text("a")
    objects = FileObjectBackend(source / ".private")
    entries = start(
        Holds(fields(w=sdk.DirectoryState(source))), objects, scratch=source
    ).capture()
    target = tmp_path / "target"
    target.mkdir()
    fresh = start(Holds(), FileObjectBackend(target / ".private2"), scratch=target)
    copy_objects(objects, fresh.objects, entries)
    assert restore(fresh, entries, scratch=target) is None
    assert (target / "a.txt").read_text() == "a"


def test_a_restore_refuses_what_it_must_not_write(tmp_path: Path) -> None:
    scratch = tmp_path / "s"
    scratch.mkdir()
    (scratch / "f.txt").write_text("1")
    objects = FileObjectBackend(tmp_path / "o")
    engine = start(
        Holds(fields(f=sdk.FileState(scratch / "f.txt"))), objects, scratch=scratch
    )
    entries = engine.capture()
    # The file exists already: not overwritten.
    fresh = start(Holds(), objects, scratch=scratch)
    assert "cannot be written back" in str(restore(fresh, entries, scratch=scratch))
    # A forged location that would leave the root.
    forged = dict(entries)
    document = part(entries)
    for record in document["records"]:
        record["path"] = "../escape.txt"
    forged["author"] = wire.SnapshotEntryJson(value=document)
    empty = tmp_path / "e"
    empty.mkdir()
    again = start(Holds(), objects, scratch=empty)
    assert "not a safe relative path" in str(restore(again, forged, scratch=empty))
    assert not (tmp_path / "escape.txt").exists()
    # A link planted in the way is not followed.
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    planted = tmp_path / "p"
    planted.mkdir()
    (planted / "dir").symlink_to(elsewhere)
    document = part(entries)
    for record in document["records"]:
        record["path"] = "dir/f.txt"
    forged["author"] = wire.SnapshotEntryJson(value=document)
    third = start(Holds(), objects, scratch=planted)
    assert "cannot be written back" in str(restore(third, forged, scratch=planted))
    assert list(elsewhere.iterdir()) == []


def test_a_directory_is_written_only_into_a_new_or_empty_directory(
    tmp_path: Path,
) -> None:
    directory = tmp_path / "w"
    directory.mkdir()
    (directory / "a").write_text("a")
    objects = FileObjectBackend(tmp_path / "o")
    entries = start(
        Holds(fields(w=sdk.DirectoryState(directory))), objects, scratch=tmp_path
    ).capture()
    taken = tmp_path / "taken"
    (taken / "w").mkdir(parents=True)
    (taken / "w" / "other").write_text("x")
    fresh = start(Holds(), objects, scratch=taken)
    assert "not empty" in str(restore(fresh, entries, scratch=taken))
    free = tmp_path / "free"
    (free / "w").mkdir(parents=True)  # empty is fine
    ok = start(Holds(), objects, scratch=free)
    assert restore(ok, entries, scratch=free) is None
    assert (free / "w" / "a").read_text() == "a"


def test_workspace_directories_are_roots_too(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "x").write_text("x")
    engine = start(
        Holds(fields(f=sdk.FileState(data / "x"))),
        FileObjectBackend(tmp_path / "o"),
        workspace={"data": str(data)},
    )
    (record,) = part(engine.capture())["records"]
    assert record["root"] == "workspace:data" and record["path"] == "x"


def test_split_path_refuses_what_could_leave_the_root() -> None:
    assert split_path("a/b") == ["a", "b"] and split_path("") == []
    for bad in ("../a", "a//b", "a/./b", "/a", "a\\b", "a/\0"):
        with pytest.raises(ValueError):
            split_path(bad)


# The file-backed object store ----------------------------------------------------


def test_the_file_store_holds_objects_as_files_and_serves_ranges(
    tmp_path: Path,
) -> None:
    backend = FileObjectBackend(tmp_path / "objects")
    ref = backend.add(b"0123456789", "text/plain")
    assert backend.holds(ref.digest) and backend.has(ref)
    reader = backend.open(ref)
    assert reader is not None
    assert reader.read(2, 3) == b"234"
    reader.close()
    sink = backend.sink()
    sink.write(b"abc")
    sink.write(b"def")
    made = sink.finish("a/b")
    assert made.size == 6 and backend.holds(made.digest)
    writer = backend.begin(made)
    writer.write(b"abcdef")
    writer.commit()
    backend.drop(ref.digest)
    assert not backend.holds(ref.digest) and backend.digests() == {made.digest}
    assert backend.open(ref) is None


def test_a_file_served_in_place_must_be_the_file_that_was_hashed(
    tmp_path: Path,
) -> None:
    backend = FileObjectBackend(tmp_path / "objects")
    path = tmp_path / "f"
    path.write_bytes(b"content")
    ref = backend.add_path(str(path), "application/octet-stream")
    reader = backend.open(ref)
    assert reader is not None and reader.read(0, 7) == b"content"
    reader.close()
    path.write_bytes(b"CONTENT2")
    assert backend.open(ref) is None  # changed since: unavailable, not served
    os.remove(path)
    assert backend.open(ref) is None


def test_hashing_a_file_that_changes_is_reported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere_sdk._protocol import filestore

    path = tmp_path / "f"
    path.write_bytes(b"x" * (3 << 20))
    real = os.read
    calls = {"n": 0}

    def changing(descriptor: int, size: int) -> bytes:
        calls["n"] += 1
        if calls["n"] == 2:
            with open(path, "ab") as more:
                more.write(b"y")
        return real(descriptor, size)

    monkeypatch.setattr(filestore.os, "read", changing)
    with pytest.raises(FileChanged):
        filestore.hash_file(str(path))


# Snapshot storage regression tests -----------------------------------------------------------------------


def stored(entries: dict[str, wire.SnapshotEntry]) -> dict[str, wire.SnapshotEntry]:
    """The entries as the framework hands them back: JSON values in canonical form
    (keys sorted), as the store keeps them."""
    from awere_sdk.canonical import parse_json_bytes

    return {
        key: wire.SnapshotEntryJson(value=parse_json_bytes(canonical_bytes(e.value)))
        if isinstance(e, wire.SnapshotEntryJson)
        else e
        for key, e in entries.items()
    }


def test_dict_key_order_is_restored_exactly() -> None:
    """Insertion order survives the canonical storage of JSON entries:
    nested maps, maps inside tuples and lists, a split map, and a state that is a
    map."""
    values: dict[str, Any] = {
        "zed": {"b": 1, "a": {"y": 2, "x": 3}, "c": [{"q": 1, "p": 2}]},
        "amy": ({"n": 1, "m": 2},),
        "split": {f"k{i:05d}": i for i in reversed(range(3000))},
        "bob": {"sorted": 1, "too": 2},
    }
    objects = MemoryObjectBackend()
    first = start(Holds(fields(**values)), objects)
    entries = stored(first.capture())
    second = start(Holds(), objects)
    assert restore(second, entries) is None
    restored: Any = state_of(second)
    assert [f.name for f in dataclasses.fields(restored)] == list(values)
    assert list(restored.zed) == ["b", "a", "c"]
    assert list(restored.zed["a"]) == ["y", "x"]
    assert list(restored.zed["c"][0]) == ["q", "p"]
    assert list(restored.amy[0]) == ["n", "m"]
    assert list(restored.split) == list(values["split"])
    assert list(restored.bob) == ["sorted", "too"]
    # Sorted maps need no record; the second capture equals the first.
    again = stored(second.capture())
    assert {k: entry_id(e) for k, e in again.items()} == {
        k: entry_id(e) for k, e in entries.items()
    }
    # A state that is a map keeps its own key order too.
    whole = stored(start(Holds({"zed": 1, "amy": {"b": 2, "a": 3}})).capture())
    third = start(Holds())
    assert restore(third, whole) is None
    assert list(state_of(third)) == ["zed", "amy"]
    assert list(state_of(third)["amy"]) == ["b", "a"]


def test_a_recorded_key_order_that_does_not_fit_is_refused() -> None:
    objects = MemoryObjectBackend()
    entries = stored(start(Holds(fields(m={"b": 1, "a": 2})), objects).capture())
    author = cast(Any, entries["author"]).value
    (record,) = author["records"]
    assert record["kind"] == "order" and record["order"] == [1, 0]
    record["order"] = [0, 0]
    reason = restore(start(Holds(), objects), entries)
    assert reason is not None and "key order" in reason


def test_overlapping_file_references_are_refused_at_capture(tmp_path: Path) -> None:
    """A restore writes each file once and a directory into a new or empty
    directory, so equal or nested references are refused, naming both."""
    work = tmp_path / "work"
    (work / "sub").mkdir(parents=True)
    (work / "a.txt").write_text("a")
    (work / "sub" / "b.txt").write_text("b")
    cases = [
        (
            {
                "one": sdk.FileState(work / "a.txt"),
                "two": sdk.FileState(work / "a.txt"),
            },
            "twice: state field 'one' and state field 'two'",
        ),
        (
            {
                "directory": sdk.DirectoryState(work),
                "file": [sdk.FileState(work / "a.txt")],
            },
            "state field 'file' at /0",
        ),
        (
            {
                "outer": sdk.DirectoryState(work),
                "inner": sdk.DirectoryState(work / "sub"),
            },
            "lies inside the DirectoryState",
        ),
    ]
    for number, (values, expected) in enumerate(cases):
        engine = start(
            Holds(fields(**values)),
            FileObjectBackend(tmp_path / f"o{number}"),
            scratch=tmp_path,
        )
        with pytest.raises(sdk.AuthorError, match=expected) as refused:
            engine.capture()
        assert "state field" in str(refused.value)


def test_a_state_reference_cannot_overlap_a_snapshot_directory(tmp_path: Path) -> None:
    """The framework keeps a declared directory whole, so a restore would
    write such a reference twice."""
    work = tmp_path / "work"
    (work / "kept" / "sub").mkdir(parents=True)
    (work / "kept" / "a.txt").write_text("a")
    (work / "beside").mkdir()

    class Declares(Holds):
        snapshot_directories = ("work/kept",)

    for number, value in enumerate(
        (
            sdk.FileState(work / "kept" / "a.txt"),
            sdk.DirectoryState(work / "kept"),
            sdk.DirectoryState(work / "kept" / "sub"),
            sdk.DirectoryState(work),
        )
    ):
        engine = start(
            Declares(fields(reference=value)),
            FileObjectBackend(tmp_path / f"o{number}"),
            scratch=tmp_path,
        )
        with pytest.raises(sdk.AuthorError, match="overlaps the snapshot directory"):
            engine.capture()
    engine = start(
        Declares(fields(reference=sdk.DirectoryState(work / "beside"))),
        FileObjectBackend(tmp_path / "beside"),
        scratch=tmp_path,
    )
    engine.capture()


def test_a_fifo_is_refused_without_blocking(tmp_path: Path) -> None:
    """The type is checked before the file is opened."""
    import threading

    from awere_sdk._protocol.filestore import open_regular

    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(OSError, match="not a regular file"):
        open_regular(str(tmp_path / "pipe"))
    engine = start(
        Holds(fields(f=sdk.FileState(tmp_path / "pipe"))),
        FileObjectBackend(tmp_path / "o"),
        scratch=tmp_path,
    )
    raised: list[BaseException] = []

    def capture() -> None:
        try:
            engine.capture()
        except BaseException as error:  # noqa: BLE001 - reported below
            raised.append(error)

    worker = threading.Thread(target=capture, daemon=True)
    worker.start()
    worker.join(10)
    assert not worker.is_alive(), "the capture blocked on the FIFO"
    (error,) = raised
    assert isinstance(error, sdk.AuthorError) and "regular file" in str(error)


def test_a_directory_of_many_small_files_restores_with_bounded_memory(
    tmp_path: Path,
) -> None:
    """Each group is decompressed once and its members are written
    straight to their files; the restore never holds the directory's content."""
    import tracemalloc

    first, second = tmp_path / "first", tmp_path / "second"
    work = first / "work"
    work.mkdir(parents=True)
    for number in range(120):
        (work / f"f{number:03d}.bin").write_bytes(os.urandom(200_000))
    backend = FileObjectBackend(tmp_path / "objects")
    engine = start(Holds(fields(work=sdk.DirectoryState(work))), backend, scratch=first)
    entries = engine.capture()
    groups = [key for key in entries if key.startswith("blobs/")]
    assert len(groups) > 8  # 24 MB in many groups
    second.mkdir()
    fresh = start(Holds(), backend, scratch=second)
    tracemalloc.start()
    try:
        assert restore(fresh, entries, scratch=second) is None
        peak = tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()
    assert tree(second / "work") == tree(work)
    assert peak < 6 << 20, peak  # the directory is 24 MB


def test_a_forged_group_member_size_is_refused_before_it_is_read(
    tmp_path: Path,
) -> None:
    (tmp_path / "a.txt").write_bytes(b"a" * 100)
    backend = FileObjectBackend(tmp_path / "objects")
    engine = start(
        Holds(fields(f=sdk.FileState(tmp_path / "a.txt"))), backend, scratch=tmp_path
    )
    entries = engine.capture()
    author = cast(Any, entries["author"]).value
    author["records"][0]["size"] = 10
    target = tmp_path / "second"
    target.mkdir()
    reason = restore(start(Holds(), backend, scratch=target), entries, scratch=target)
    assert reason is not None and "another size than recorded" in reason


def test_a_granted_credential_in_a_recorded_path_is_refused(tmp_path: Path) -> None:
    """Paths and file names are persisted, so they are searched too."""
    credential = "s3cr3t-value"
    (tmp_path / f"key-{credential}.txt").write_text("plain")
    folder = tmp_path / "work"
    folder.mkdir()
    (folder / f"{credential}.log").write_text("plain")
    for number, value in enumerate(
        [sdk.FileState(tmp_path / f"key-{credential}.txt"), sdk.DirectoryState(folder)]
    ):
        engine = start(
            Holds(fields(f=value)),
            FileObjectBackend(tmp_path / f"o{number}"),
            scratch=tmp_path,
        )
        engine.credentials = {"token": credential}
        with pytest.raises(
            sdk.AuthorError, match="holds a granted credential"
        ) as refused:
            engine.capture()
        assert credential not in str(refused.value)


def test_a_bytearray_is_not_kept_by_the_digest_memo() -> None:
    """The memo is keyed by identity, so a copy of a bytearray could
    never be reused; it is not kept between captures."""
    objects = MemoryObjectBackend()
    engine = start(
        Holds(fields(raw=bytearray(b"x" * 100_000), fixed=b"y" * 100_000)), objects
    )
    engine.capture()
    kept = [value for value, _ in engine.capture_memory.digests.values()]
    assert [type(value) for value in kept] == [bytes]


def test_the_group_count_does_not_flip_with_a_total_near_a_boundary() -> None:
    """Hysteresis keeps the groups of the last capture."""
    from awere_sdk._blobs import GROUP_BYTES, group_count

    assert group_count(3 * GROUP_BYTES) == 4
    assert group_count(5 * GROUP_BYTES, 4) == 4  # within 2x: kept
    assert group_count(int(1.5 * GROUP_BYTES), 4) == 4
    assert group_count(9 * GROUP_BYTES, 4) == 16  # moved by more than 2x
    assert group_count(GROUP_BYTES // 2, 4) == 1
    objects = MemoryObjectBackend()
    blobs = {f"b{i}": os.urandom(100_000) for i in range(40)}  # about 4 MiB
    engine = start(Holds(fields(blobs=blobs)), objects)
    names = {key for key in engine.capture() if key.startswith("blobs/")}
    state_of(engine).blobs["extra"] = os.urandom(600_000)  # past 4 MiB
    after = {key for key in engine.capture() if key.startswith("blobs/")}
    assert after == names


def test_new_engine_without_initialize_restores() -> None:
    """A restore needs no initialize first: the host makes one engine per attempt."""
    objects = MemoryObjectBackend()
    entries = start(Holds(fields(n=1, b=b"x")), objects).capture()
    fresh = new_engine(Holds(), objects=objects)
    assert restore(fresh, entries) is None
    assert state_of(fresh).n == 1 and state_of(fresh).b == b"x"


def test_absent_and_null_come_back_apart() -> None:
    """`sdk.ABSENT` is a value of the state of its own: an optional `any` field left
    out, never `null`."""
    note = Gallery(parts=[], note=None)
    value = {
        "absent": sdk.ABSENT,
        "null": None,
        "gallery": Gallery(parts=[]),
        "n": note,
    }
    restored, _ = round_trip(value)
    assert restored == value
    assert restored["absent"] is sdk.ABSENT and restored["null"] is None
    assert restored["gallery"].note is sdk.ABSENT and restored["n"].note is None


@pytest.mark.parametrize("size", [7, STANDALONE_BYTES])
def test_directory_member_and_map_key_are_distinct(tmp_path: Path, size: int) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "x").write_bytes(b"a" * size)
    state = {"foo": sdk.DirectoryState(folder), "foo|x": b"b" * size}
    objects = MemoryObjectBackend()
    entries = start(Holds(state), objects, scratch=tmp_path).capture()
    moved = tmp_path / "restored"
    moved.mkdir()
    other = new_engine(Holds(), objects=objects)
    assert restore(other, entries, scratch=moved) is None
    assert (moved / "folder/x").read_bytes() == b"a" * size
    assert state_of(other)["foo|x"] == b"b" * size


@pytest.mark.parametrize("size", [7, STANDALONE_BYTES])
@pytest.mark.parametrize("collision", ["key", "hash"])
def test_duplicate_payload_names_are_refused_before_placement(
    size: int, collision: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    if collision == "key":
        monkeypatch.setattr("awere_sdk._capture._payload_key", lambda *args: b"same")
    else:
        monkeypatch.setattr("awere_sdk._blobs.member_id", lambda key: "a" * 24)
    objects = MemoryObjectBackend()
    engine = start(Holds([b"a" * size, b"b" * size]), objects)
    with pytest.raises(sdk.AuthorError, match="duplicate payload"):
        engine.capture()
    assert not objects.objects


@pytest.mark.parametrize("kind", ["file", "directory", "child"])
def test_capture_checks_restore_path_grammar(tmp_path: Path, kind: str) -> None:
    path = tmp_path / r"a\b"
    if kind == "directory":
        path.mkdir()
    else:
        path.write_bytes(b"data")
    state = (
        sdk.FileState(path)
        if kind == "file"
        else sdk.DirectoryState(tmp_path if kind == "child" else path)
    )
    with pytest.raises(sdk.AuthorError, match="safe relative path"):
        start(Holds(state), MemoryObjectBackend(), scratch=tmp_path).capture()


def test_payload_position_vectors() -> None:
    import json

    from awere_sdk._blobs import member_id
    from awere_sdk._capture import _payload_key

    path = (
        Path(__file__).resolve().parents[3] / "spec/vectors/sdk-state-1-positions.json"
    )
    for case in json.loads(path.read_bytes())["cases"]:
        key = _payload_key(**case["input"])
        assert key.hex() == case["expected"]["hex"]
        assert member_id(key) == case["expected"]["name"]


@pytest.mark.parametrize("size", [7, STANDALONE_BYTES])
def test_restore_refuses_aliased_payloads_before_writing_files(
    tmp_path: Path, size: int
) -> None:
    folder = tmp_path / "folder"
    folder.mkdir()
    (folder / "x").write_bytes(b"a" * size)
    objects = MemoryObjectBackend()
    state = {"file": sdk.DirectoryState(folder), "data": b"b" * size}
    entries = start(Holds(state), objects, scratch=tmp_path).capture()
    held = {r["pointer"]: r for r in part(entries)["records"]}
    item = held["/file"]["tree"][0]
    for key in ("entry", "member"):
        item[key] = held["/data"][key]
    moved = tmp_path / "restored"
    moved.mkdir()
    reason = restore(new_engine(Holds(), objects=objects), entries, scratch=moved)
    assert reason and "duplicate payload" in reason
    assert not (moved / "folder").exists()


def test_a_class_name_cannot_alias_a_module_separator() -> None:
    ambiguous = dataclasses.make_dataclass("Ambiguous:Class", [])
    with pytest.raises(sdk.AuthorError, match="module separator"):
        start(Holds(ambiguous())).capture()


def test_duplicate_field_hashes_cannot_overwrite_author_parts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from unittest.mock import Mock

    monkeypatch.setattr(
        "awere_sdk._capture.hashlib",
        Mock(sha256=lambda data: Mock(hexdigest=lambda: "a" * 64)),
    )
    with pytest.raises(sdk.AuthorError, match="duplicate author entry"):
        start(
            Holds(fields(first="a" * 70000, second="b" * 70000)), MemoryObjectBackend()
        ).capture()


class Unsnapshottable(Base):
    restorable = False


def test_capture_releases_objects_before_capturing_without_a_profile(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    release = AsyncMock()
    connection = cast(
        HostConnection, SimpleNamespace(exchange=SimpleNamespace(release=release))
    )
    handler = SdkHandler(make(Base()))

    async def inline(function: Callable[[], Entries]) -> Entries:
        release.assert_awaited_once()
        return function()

    monkeypatch.setattr("awere_sdk._handler._in_thread", inline)
    entries = asyncio.run(handler.capture(CallContext(connection, "capture", 1)))
    assert {"author", "sdk"} <= entries.keys()


@pytest.mark.parametrize("kind", ["capture", "restore"])
def test_host_refuses_disabled_snapshots(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def inline(function: Any, *args: Any) -> Any:
        return function(*args)

    monkeypatch.setattr("awere_sdk._handler._in_thread", inline)

    async def run() -> None:
        engine = (
            make(Unsnapshottable())
            if kind == "capture"
            else new_engine(Unsnapshottable())
        )
        profile = HostProfile(
            instance="inst",
            implementation=Mock(),
            declarations=declarations(Unsnapshottable, 10),
        )
        connection = HostConnection(
            asyncio.StreamReader(), Mock(), profile, MemoryObjectBackend()
        )
        connection._handler = SdkHandler(engine)
        connection.exchange = Mock(release=AsyncMock())
        send = AsyncMock(return_value=(2, None))
        connection.send_message = send
        if kind == "capture":
            message = wire.MessageCapture(id=1, instance="inst", body=wire.Empty())
        else:
            body = wire.RestoreBody(
                config={},
                environment=environment(),
                snapshot=wire.Snapshot(entries=make(Base()).capture()),
                t=0,
                timebase=10,
            )
            message = wire.MessageRestore(id=1, instance="inst", body=body)
        await connection._run_call(CallContext(connection, kind, 1), message)
        assert send.await_args is not None
        answer, body = send.await_args.args
        if kind == "capture":
            assert answer == "failure"
            assert body.code == "snapshot_unavailable"
        else:
            assert answer == "refused"
            assert "snapshot" in body.reason

    asyncio.run(run())


@dataclass(frozen=True)
class FirstRecord:
    value: int

    def __hash__(self) -> int:
        return 0


@dataclass(frozen=True)
class SecondRecord:
    value: int

    def __hash__(self) -> int:
        return 0


def test_equal_sets_with_different_record_classes_capture_identically() -> None:
    left, right = FirstRecord(1), SecondRecord(1)
    assert make(Holds({left, right})).capture() == make(Holds({right, left})).capture()


@pytest.mark.parametrize("nested", [False, True])
def test_restore_never_imports_a_recorded_class(tmp_path, monkeypatch, nested):
    marker = tmp_path / "imported"
    module = f"marker_state_{nested}"
    (tmp_path / f"{module}.py").write_text(
        f"from pathlib import Path\nPath({str(marker)!r}).touch()\n"
    )
    monkeypatch.syspath_prepend(tmp_path)
    entries = start(Holds(fields(value=Point(1, 2)))).capture()
    record = part(entries)["records"][0] if nested else part(entries, "sdk")["author"]
    record["class"] = f"{module}:Missing"
    assert restore(new_engine(Holds()), entries)
    assert not marker.exists()


@pytest.mark.parametrize("invalid", ["path", "payload", "link", "overlap"])
def test_restore_checks_all_files_before_clearing_a_mount(tmp_path, invalid):
    work = tmp_path / "data/files"
    work.mkdir(parents=True)
    (work / "saved").write_text("value")
    backend = MemoryObjectBackend()
    entries = start(
        Mounted(fields(work=sdk.DirectoryState(work))), backend, scratch=tmp_path
    ).capture()
    record = part(entries)["records"][0]
    if invalid == "path":
        record["tree"][0]["path"] = "."
    elif invalid == "payload":
        record["tree"][0]["entry"] = "missing"
    elif invalid == "link":
        record["tree"].append({"kind": "link", "path": "alias", "target": ".."})
    else:
        record["tree"].append({"kind": "directory", "path": "saved"})
    sentinel = work / "fresh"
    sentinel.write_text("initial")
    assert restore(new_engine(Mounted(), objects=backend), entries, scratch=tmp_path)
    assert sentinel.read_text() == "initial"


@pytest.mark.parametrize("directory", ["kept", "results"])
def test_restore_respects_empty_framework_directories(tmp_path, directory):
    class Keeps(Holds):
        snapshot_directories = ("kept",)
        output_directories = ("results",)

    kept = tmp_path / directory
    kept.mkdir()
    path = kept / "file"
    path.write_text("data")
    backend = MemoryObjectBackend()
    entries = start(Holds(sdk.FileState(path)), backend, scratch=tmp_path).capture()
    path.unlink()
    assert "snapshot directory" in str(
        restore(new_engine(Keeps(), objects=backend), entries, scratch=tmp_path)
    )
    assert not path.exists()


def test_restore_checks_all_class_names_before_factories(monkeypatch):
    import sys

    calls = []

    @dataclass
    class WithDefault:
        values: list = dataclasses.field(
            default_factory=lambda: calls.append("called") or []
        )

    monkeypatch.setattr(sys.modules[__name__], "Current", WithDefault, raising=False)
    entries = start(Holds([{}, {}])).capture()
    records = part(entries)["records"]
    records.extend(
        [
            {"pointer": "/0", "kind": "dataclass", "class": f"{__name__}:Current"},
            {"pointer": "/1", "kind": "dataclass", "class": "missing:Class"},
        ]
    )
    assert restore(new_engine(Holds()), entries)
    assert not calls
    records.pop()
    assert restore(new_engine(Holds()), entries) is None
    assert calls == ["called"]


def test_restore_rejects_an_already_loaded_external_dataclass(tmp_path, monkeypatch):
    import sys
    import types

    name = "external_state"
    module = types.ModuleType(name)
    module.__file__ = str(tmp_path / "module.py")
    monkeypatch.setitem(sys.modules, name, module)
    vars(module)["Point"] = dataclasses.make_dataclass("Point", ["x", "y"], module=name)
    entries = start(Holds(Point(1, 2))).capture()
    part(entries, "sdk")["author"]["class"] = f"{name}:Point"
    assert restore(new_engine(Holds()), entries)
