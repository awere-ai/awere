"""The bytes of a snapshot, pinned: a restructuring of the capture must not change them.

Each scenario captures a component whose state reaches every path of the capture and
compares its entries with the pinned values below. The test compares group entries
after decompression to make the pin independent of the zlib build.
"""

from __future__ import annotations

import gzip
import hashlib
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from engine_support import (
    AnyValue,
    Base,
    Blob,
    Config,
    Holds,
    call,
    item,
    make,
    new_engine,
    restore,
)

import awere_sdk as sdk
from awere_sdk._blobs import GROUP_MEDIA_TYPE
from awere_sdk._engine import Engine
from awere_sdk._protocol.objects import MemoryObjectBackend
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import canonical_bytes

_PATTERN = bytes(range(256))


def _held(entries: dict[str, wire.SnapshotEntry], objects: Any) -> dict[str, str]:
    """For each entry, its kind, the size and the digest of what it holds."""
    found: dict[str, str] = {}
    for key, entry in sorted(entries.items()):
        if isinstance(entry, wire.SnapshotEntryJson):
            kind, data = "json", canonical_bytes(entry.value)
        else:
            assert isinstance(entry, wire.SnapshotEntryBinary)
            reference = entry.object
            reader = objects.open(reference)
            assert reader is not None
            data = reader.read(0, reference.size)
            reader.close()
            kind = reference.media_type
            if kind == GROUP_MEDIA_TYPE:
                data = gzip.decompress(data)
        digest = hashlib.sha256(data).hexdigest()[:32]
        found[key] = f"{kind} {len(data)} {digest}"
    return found


@dataclass
class Inner:
    number: int = 7


@dataclass
class Everything:
    """One field for each way a capture treats a value."""

    count: int
    text: str
    pair: tuple[int, str]
    tags: set[str]
    raw: bytes
    mutable: bytearray
    image: sdk.Object
    settings: Config
    inner: Inner
    standalone: bytes
    report: str
    sorted_map: dict[str, int]
    unsorted_map: dict[str, int]
    inline_map: dict[str, int]
    file: sdk.FileState
    folder: sdk.DirectoryState


def _everything(scratch: Path) -> Everything:
    (scratch / "kept.txt").write_bytes(b"a file of the state\n")
    os.chmod(scratch / "kept.txt", 0o644)
    tree = scratch / "tree"
    (tree / "below").mkdir(parents=True)
    (tree / "below" / "tool.sh").write_bytes(b"#!/bin/sh\n")
    os.chmod(tree / "below" / "tool.sh", 0o755)
    (tree / "plain.txt").write_bytes(b"plain\n")
    os.chmod(tree / "plain.txt", 0o644)
    (tree / "link").symlink_to("plain.txt")
    return Everything(
        count=1,
        text="a short text",
        pair=(1, "one"),
        tags={"b", "a", "c"},
        raw=b"\x00\xffraw",
        mutable=bytearray(b"mutable"),
        image=sdk.Object(_PATTERN, "image/png"),
        settings=Config(name="kept"),
        inner=Inner(),
        standalone=_PATTERN * 5000,
        report="report line\n" * 10_000,
        sorted_map={f"key-{n:05d}": n for n in range(2500)},
        unsorted_map={f"key-{n:05d}": n for n in reversed(range(3000))},
        inline_map={f"k{n}": 0 for n in range(2048)},
        file=sdk.FileState(scratch / "kept.txt"),
        folder=sdk.DirectoryState(tree),
    )


class Keeper(Base):
    """Keeps an `Everything` and leaves a delayed step, a timer and a request open."""

    blob = sdk.Out(Blob)
    ask = sdk.Request(AnyValue, AnyValue)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> Any:
        return _everything(ctx.scratch)

    def on_in(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
        ctx.emit(self.out, {"delayed": input.value}, after=3)
        ctx.emit(self.blob, sdk.Object(b"delayed bytes", "image/png"), after=3)
        ctx.set_timer(self.tick, after=9)
        ctx.request(self.ask, {"question": 1}, tag="asked")

    @tick.handler
    def on_tick(self, ctx: sdk.Context, timer: sdk.TimerEvent) -> None:
        pass

    @ask.handler
    def on_reply(self, ctx: sdk.Context, reply: sdk.Reply[Any]) -> None:
        pass


PINNED_EVERYTHING: dict[str, str] = {
    "author": "json 1434 3f0d2e3da60f2847acda15238433976e",
    "author/3d37f820dcaa0623/0": "application/json 20718 411aa425e5617fbfab875b5d15317abf",
    "author/3d37f820dcaa0623/1": "application/json 20720 b02960e2f2dad89a516a3a29fc20928f",
    "author/845e91831319e89c": "application/json 130025 7f70bd78f7967fb620164e9239ecd1c2",
    "author/9015a29087738f7f/0": "application/json 24968 a27d3d48125ed05eaaf362d580b9d538",
    "author/9015a29087738f7f/1": "application/json 24970 5957a6313ca5560dd770c73d1115a565",
    "author/e659786424c9639d/0": "json 9694 1f249d57ed79233e617e0bc9365789e0",
    "author/e659786424c9639d/1": "json 9724 643fab4d691a32d7fa5aa6b699cdb842",
    "blob/7513e28ff8aa17aed0736d3c": "application/octet-stream 1280000 7d471e4af16db5a30ce10aebbc29f517",
    "blobs/000": "application/gzip 10240 61c640af9ea51431e8f0b19431223e7d",
    "sdk": "json 24233 aa88e9893b639d24eac490dd9984800b",
}
PINNED_NEXT: dict[str, str] = {
    "author": "json 1434 2d8baa296dc333857d80233708faf84d",
    "author/3d37f820dcaa0623/0": "application/json 20719 c1d3656be5be5c030ea9ed08195af45b",
    "author/3d37f820dcaa0623/1": "application/json 20720 b02960e2f2dad89a516a3a29fc20928f",
    "author/845e91831319e89c": "application/json 130025 7f70bd78f7967fb620164e9239ecd1c2",
    "author/9015a29087738f7f/0": "application/json 24968 a27d3d48125ed05eaaf362d580b9d538",
    "author/9015a29087738f7f/1": "application/json 24970 5957a6313ca5560dd770c73d1115a565",
    "author/e659786424c9639d/0": "json 9694 1f249d57ed79233e617e0bc9365789e0",
    "author/e659786424c9639d/1": "json 9724 643fab4d691a32d7fa5aa6b699cdb842",
    "blob/7513e28ff8aa17aed0736d3c": "application/octet-stream 1280000 7d471e4af16db5a30ce10aebbc29f517",
    "blobs/000": "application/gzip 10240 46bc3f041b13d9da63c94db689a2a3ee",
    "sdk": "json 24233 aa88e9893b639d24eac490dd9984800b",
}
PINNED_PLAIN: dict[str, str] = {
    "author": "json 397 a1025b790fe3a813d06514f63905e026",
    "blobs/000": "application/gzip 10240 857dbaa8c5cf9e91713800f8b0bcb6be",
    "sdk": "json 254 a55f2ae655f6d9a046fcb17e76711dec",
}
PINNED_NO_OBJECTS: dict[str, str] = {
    "author": "json 35 f4f494d3d092640256e4db2adfd0a66a",
    "sdk": "json 302 4f36ec2ae06a91b9abf7b8732d5ce9f2",
}
PINNED_LARGE: dict[str, str] = {
    "author": "application/json 2097187 27bb6a97a006583d6c1210934edd0da9",
    "sdk": "json 254 a55f2ae655f6d9a046fcb17e76711dec",
}
PINNED_TASKS: dict[str, str] = {
    "author": "json 35 828db2bfc6b3f042e78188d5d087b1f8",
    "sdk": "json 1416 af66145b2da4842eb2dc176949d40328",
}


def _kept(engine: Engine) -> Everything:
    return cast(Everything, cast(Any, engine.component).state)


def test_a_state_with_everything_captures_to_the_pinned_bytes(tmp_path: Path) -> None:
    objects = MemoryObjectBackend()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    engine = make(Keeper(), objects=objects, scratch=scratch)
    call(engine, t=1, inputs=(item(value=5, at=1),))
    first = engine.capture()
    assert _held(first, objects) == PINNED_EVERYTHING
    assert engine.capture() == first  # nothing changed: the second capture repeats it

    state = _kept(engine)
    state.count += 1
    state.raw = b"changed"
    state.sorted_map["key-00000"] = -1
    assert _held(engine.capture(), objects) == PINNED_NEXT

    value = engine.snapshot_value()
    assert isinstance(value, Everything)
    assert value.count == 2 and value.raw == b"changed"


def test_a_restored_state_captures_to_the_same_bytes(tmp_path: Path) -> None:
    objects = MemoryObjectBackend()
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    engine = make(Keeper(), objects=objects, scratch=scratch)
    call(engine, t=1, inputs=(item(value=5, at=1),))
    entries = engine.capture()
    moved = tmp_path / "moved"
    moved.mkdir()
    second = new_engine(Keeper(), objects=objects)
    assert restore(second, entries, scratch=moved, t=1) is None
    assert _held(second.capture(), objects) == PINNED_EVERYTHING


def test_a_state_that_is_no_dataclass_captures_to_the_pinned_bytes() -> None:
    objects = MemoryObjectBackend()
    state = {"z": (1, b"\x01"), "a": {"nested": {2, 1}}, "o": sdk.Object(b"o", "a/b")}
    engine = make(Holds(state), objects=objects)
    assert _held(engine.capture(), objects) == PINNED_PLAIN


def test_a_host_without_objects_keeps_everything_inline() -> None:
    state = Inner(number=1)
    engine = make(Holds(state))
    assert _held(engine.capture(), None) == PINNED_NO_OBJECTS


def test_large_entries_go_through_the_object_exchange() -> None:
    objects = MemoryObjectBackend()
    state = {"large": "x" * (2 << 20)}
    engine = make(Holds(state), objects=objects)
    assert _held(engine.capture(), objects) == PINNED_LARGE


class Asking(sdk.Component[Config, Inner]):
    """An open task (waiting for a reply) and a queued trigger."""

    deterministic = True
    inp = sdk.In(AnyValue, name="in")
    out = sdk.Out(AnyValue)
    ask = sdk.Request(AnyValue, AnyValue)

    def initialize(self, ctx: sdk.Context, config: Config) -> Inner:
        return Inner()

    @inp.handler
    async def on_in(self, ctx: sdk.TaskContext, input: sdk.Input[Any]) -> None:
        ctx.emit(self.out, {"started": input.value})
        answer = await ctx.call(self.ask, {"payload": input.value})
        ctx.emit(self.out, answer)


def test_open_tasks_capture_to_the_pinned_bytes() -> None:
    objects = MemoryObjectBackend()
    engine = make(Asking(), objects=objects)
    call(engine, t=1, inputs=(item(id="first", value="a", at=1),))
    call(engine, t=2, inputs=(item(id="second", value="b", at=2),))
    assert _held(engine.capture(), objects) == PINNED_TASKS
