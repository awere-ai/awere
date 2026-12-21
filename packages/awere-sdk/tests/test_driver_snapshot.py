"""`Driver.snapshot()`: what a capture keeps, as `restore()`
receives it, without touching the component or the capture baseline."""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest
from engine_support import Base
from engine_support import Config as EngineConfig

import awere_sdk as sdk
from awere_sdk.testing import Driver


@sdk.schema(id="s.config", version="1.0")
class Config(sdk.Struct):
    pass


@sdk.schema(id="s.number", version="1.0")
class Number(sdk.Struct):
    n: int


@dataclass
class Total:
    total: int = 0
    seen: list[int] = field(default_factory=list)
    blob: bytes = b""


class Summing(sdk.Component[Config, Total]):
    numbers = sdk.In(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> Total:
        return Total()

    @numbers.handler
    def on_number(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.state.total += input.value.n
        self.state.seen.append(input.value.n)
        self.state.blob = bytes(range(input.value.n % 200))


class Derived(sdk.Component[Config, dict[str, int]]):
    """Keeps more than a capture does: `snapshot()` computes what is kept."""

    numbers = sdk.In(Number)
    cache: list[int]

    def initialize(self, ctx: sdk.Context, config: Config) -> dict[str, int]:
        self.cache = []
        return {"count": 0}

    def restore(
        self,
        ctx: sdk.Context,
        config: Config,
        state: dict[str, int],
        *,
        previous: Config,
    ) -> dict[str, int]:
        self.cache = [0] * state["count"]
        return state

    def snapshot(self) -> dict[str, int]:
        return {"count": len(self.cache)}

    @numbers.handler
    def on_number(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        self.cache.append(input.value.n)
        self.state = {"stale": 1}  # what a capture does not keep


def test_snapshot_is_the_state_by_default_and_a_round_trip_keeps_it() -> None:
    with Driver(Summing, config=Config()) as d:
        d.inject(Summing.numbers, Number(n=5), at=0)
        d.inject(Summing.numbers, Number(n=7), at=1)
        d.run_until(2)
        assert d.snapshot() == d.state == Total(12, [5, 7], bytes(range(7)))
        with d.restored(d.capture()) as restored:
            assert restored.snapshot() == d.snapshot()
        assert (
            d.snapshot() is not d.state
        )  # decoded again: the author's own objects are safe
        d.snapshot().seen.append(99)
        assert d.state.seen == [5, 7]


def test_snapshot_is_what_the_component_keeps_not_self_state() -> None:
    with Driver(Derived, config=Config()) as d:
        d.inject(Derived.numbers, Number(n=1), at=0)
        d.inject(Derived.numbers, Number(n=2), at=1)
        d.run_until(2)
        assert d.state == {"stale": 1}
        assert d.snapshot() == {"count": 2}
        with d.restored(d.capture()) as restored:
            assert restored.state == {"count": 2}  # what restore() received
            assert restored.snapshot() == d.snapshot()


def test_snapshot_leaves_the_capture_baseline_and_the_backend_alone() -> None:
    with Driver(Summing, config=Config()) as d:
        d.inject(Summing.numbers, Number(n=150), at=0)
        d.run_until(1)
        first = d.capture()
        engine = d._engine
        held = set(d._objects.objects)
        memo = dict(engine.capture_memory.parts)
        group_memo = engine.capture_memory.groups
        remembered = engine.capture_memory.snapshot_objects
        d.snapshot()
        d.snapshot()
        assert set(d._objects.objects) == held
        assert engine.capture_memory.parts == memo
        assert engine.capture_memory.groups is group_memo
        assert engine.capture_memory.snapshot_objects is remembered
        assert engine.objects is d._objects
        second = d.capture()
        assert second.entries == first.entries
        # and capture still works afterwards, with a changed state
        d.inject(Summing.numbers, Number(n=3), at=2)
        d.run_until(3)
        assert d.restored(d.capture()).snapshot() == d.snapshot()


def test_snapshot_fails_as_a_capture_does() -> None:
    class Wrong(sdk.Component[Config, Total]):
        def initialize(self, ctx: sdk.Context, config: Config) -> Total:
            return Total()

        def snapshot(self) -> Total:
            return "not the state"  # type: ignore[return-value]

    class Opaque(sdk.Component[Config, dict[str, object]]):
        def initialize(self, ctx: sdk.Context, config: Config) -> dict[str, object]:
            return {"handle": object()}

    class Leaky(sdk.Component[Config, dict[str, str]]):
        key = sdk.Credential(use="insecure_plaintext", scope="api.example.org")

        def initialize(self, ctx: sdk.Context, config: Config) -> dict[str, str]:
            return {"key": ctx.insecure_credential(self.key)}

    for component in (Wrong, Opaque, Leaky):
        with Driver(component, config=Config()) as d:
            with pytest.raises(sdk.AuthorError) as from_capture:
                d.capture()
            with pytest.raises(sdk.AuthorError) as from_snapshot:
                d.snapshot()
            assert str(from_snapshot.value) == str(from_capture.value)
            assert type(from_snapshot.value) is type(from_capture.value)


class Filed(sdk.Component[Config, sdk.FileState]):
    numbers = sdk.In(Number)

    def initialize(self, ctx: sdk.Context, config: Config) -> sdk.FileState:
        path = ctx.scratch / "state.txt"
        path.write_text("zero")
        return sdk.FileState(path)

    @numbers.handler
    def on_number(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
        Path(self.state.path).write_text(f"n={input.value.n}")


def test_snapshot_writes_no_file_back() -> None:
    with Driver(Filed, config=Config()) as d:
        d.inject(Filed.numbers, Number(n=1), at=0)
        d.run_until(1)
        path = Path(d.state.path)
        assert path.read_text() == "n=1"
        assert d.snapshot() == d.state  # the same file, not another
        path.write_text("changed after")
        d.snapshot()
        assert path.read_text() == "changed after"  # nothing was written back
        assert d.snapshot() == sdk.FileState(path)


def test_directory_cut_overlays_fresh_data_before_restore(tmp_path: Path) -> None:
    class Files(sdk.Component[Config, int]):
        snapshot_directories = ("workspace", "data/saved", "data/gone")
        output_directories = ("results",)
        source = sdk.Data(mount="data")
        numbers = sdk.In(Number)

        def initialize(self, ctx: sdk.Context, config: Config) -> int:
            self.work = ctx.scratch / "workspace"
            self.work.mkdir(mode=0o700)
            (self.work / "link").symlink_to("test")
            os.mkfifo(self.work / "fifo")
            (ctx.scratch / "results").mkdir()
            (ctx.scratch / "results/out").write_bytes(b"out")
            (self.source.path / "saved/original").unlink()
            (self.source.path / "gone").rmdir()
            return 0

        @numbers.handler
        def step(self, ctx: sdk.Context, input: sdk.Input[Number]) -> None:
            self.state += input.value.n

        def snapshot(self) -> int:
            (self.work / "test").write_text(str(self.state))
            (self.work / "test").chmod(0o600)
            return self.state

        def restore(
            self, ctx: sdk.Context, config: Config, state: int, *, previous: Config
        ) -> int:
            self.work = ctx.scratch / "workspace"
            assert (self.work / "link").is_symlink()
            assert (self.work / "link").read_text() == str(state)
            assert stat.S_IMODE((self.work / "test").stat().st_mode) == 0o600
            assert stat.S_IMODE(self.work.stat().st_mode) == 0o700
            assert (self.work / "fifo").is_fifo()
            assert (ctx.scratch / "results/out").read_bytes() == b"out"
            assert list((self.source.path / "saved").iterdir()) == []
            assert not (self.source.path / "gone").exists()
            return state

    (tmp_path / "saved").mkdir()
    (tmp_path / "saved/original").touch()
    (tmp_path / "gone").mkdir()
    with Driver(
        Files, config=Config(), data={"source": tmp_path}, check_restore=True
    ) as d:
        snapshot = d.capture()
        (d.workdir / "workspace/test").write_text("later")
        with d.restored(snapshot) as restored:
            restored.inject(Files.numbers, Number(n=1), at=0)
            restored.step()
            assert (restored.workdir / "workspace/test").read_text() == "1"
        assert (d.workdir / "workspace/test").read_text() == "later"


def test_driver_isolates_absolute_snapshot_mount(tmp_path: Path) -> None:
    class Mounted(sdk.Component[Config, str]):
        source = sdk.Data(mount="/example")
        snapshot_directories = ("/example",)

        def initialize(self, ctx: sdk.Context, config: Config) -> str:
            folder = self.source.path
            assert folder != Path("/example")
            (folder / "test").write_text("new")
            return str(folder)

        def restore(
            self, ctx: sdk.Context, config: Config, state: str, *, previous: Config
        ) -> str:
            path = self.source.path
            assert (path / "test").read_text() == "new"
            return str(path)

    (tmp_path / "test").write_text("original")
    with Driver(Mounted, config=Config(), data={"source": tmp_path}) as d:
        assert d.restored(d.capture()).state != d.state
    assert (tmp_path / "test").read_text() == "original"


@pytest.mark.parametrize("parent", [False, True])
def test_driver_refuses_outward_directory_links(parent: bool) -> None:
    class Linked(sdk.Component[Config, int]):
        snapshot_directories = ("a/work",)

        def initialize(self, ctx: sdk.Context, config: Config) -> int:
            if parent:
                (ctx.scratch / "a").symlink_to("..")
            else:
                (ctx.scratch / "a/work").mkdir(parents=True)
                (ctx.scratch / "a/work/link").symlink_to("..")
            return 0

    with (
        Driver(Linked, config=Config()) as d,
        pytest.raises(sdk.AuthorError, match="link"),
    ):
        d.capture()


def test_driver_rejects_a_directory_changed_during_capture(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class Files(sdk.Component[Config, int]):
        snapshot_directories = ("work",)

        def initialize(self, ctx: sdk.Context, config: Config) -> int:
            (ctx.scratch / "work").mkdir()
            return 0

    with Driver(Files, config=Config()) as d:
        folder = d.workdir / "work"
        original = os.listdir

        def racing(path):
            result = original(path)
            if path == folder:
                (folder / "later").touch()
            return result

        with monkeypatch.context() as patch:
            patch.setattr(os, "listdir", racing)
            with pytest.raises(sdk.AuthorError, match="changed"):
                d.capture()


def test_driver_preserves_raw_names_and_bounds_sparse_files() -> None:
    class Files(sdk.Component[Config, int]):
        snapshot_directories = ("work",)

        def initialize(self, ctx: sdk.Context, config: Config) -> int:
            folder = ctx.scratch / "work"
            folder.mkdir()
            (folder / os.fsdecode(b"a\xff")).write_bytes(b"content")
            return 0

    with Driver(Files, config=Config()) as d:
        with d.restored(d.capture()) as restored:
            assert (
                restored.workdir / "work" / os.fsdecode(b"a\xff")
            ).read_bytes() == b"content"
        with (d.workdir / "work/large").open("wb") as stream:
            stream.truncate(16 << 30)
        with pytest.raises(sdk.AuthorError, match="16 GiB"):
            d.capture()


class Outputs(Base):
    output_directories = ("results",)

    def initialize(self, ctx: sdk.Context, config: Any) -> Any:
        (ctx.scratch / "results").mkdir()
        path = ctx.scratch / "results/value"
        path.write_text("output")
        return sdk.FileState(path)


def test_file_state_cannot_overlap_checkpointed_output() -> None:
    with (
        Driver(Outputs, config=EngineConfig()) as driver,
        pytest.raises(sdk.AuthorError, match="overlaps the snapshot directory"),
    ):
        driver.capture()
