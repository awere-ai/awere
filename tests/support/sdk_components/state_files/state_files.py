"""Holds `sdk.Object`s in its state: a map of files, a nested list and a late arrival.

`config.count` and `config.size` give the files it starts with. On every tick (1 s) it
adds one small file, checks what it holds, and reports the number of files and the sum
of their first bytes, so that a run restored or derived from a checkpoint continues
exactly like the uninterrupted one only if every object came back. With `config.hook`
a restore keeps only `n`, the files and the gallery (what the author-written snapshot
of the earlier SDK kept), and reads the configuration it is given.
`config.big` keeps a sparse file of that many bytes as an `sdk.FileState`, and
`config.table` a map of that many keys that never changes, in reverse key order; the
tick asserts that both came back exactly (the map in its order).
"""

from dataclasses import dataclass
from typing import Any

import awere_sdk as sdk
from fixture_schemas import FilesConfigRoot as Config
from fixture_schemas import TurnObsRoot as Obs


@dataclass
class FilesState:
    n: int
    files: dict[str, sdk.Object]
    gallery: list[Any]
    hook: bool
    tree: bool
    big_size: int
    table: dict[str, int]
    work: sdk.DirectoryState | None = None
    model: sdk.FileState | None = None
    shape: tuple[Any, ...] | None = None
    tags: set[str] | None = None
    raw: bytearray | None = None
    big: sdk.FileState | None = None


class Files(sdk.Component[Config, FilesState]):
    deterministic = True

    report = sdk.Out(Obs)
    tick = sdk.Timer()

    def initialize(self, ctx: sdk.Context, config: Config) -> FilesState:
        size = config.size
        state = FilesState(
            n=0,
            files={
                f"f{i:04d}.bin": sdk.Object((f"{i}:".encode() * size)[:size])
                for i in range(config.count)
            },
            gallery=[
                sdk.Object(b"png", "image/png"),
                [sdk.Object(b"deep", "text/x-deep")],
            ],
            hook=config.hook,
            tree=config.tree,
            big_size=config.big,
            table={f"k{i:05d}": i for i in reversed(range(config.table))},
        )
        if state.tree:
            # Files and folders of the component are state by reference, and the
            # exact types survive: the tick asserts them after every restore.
            work = ctx.scratch / "work"
            (work / "sub").mkdir(parents=True)
            (work / "a.txt").write_bytes(b"a" * 10)
            (work / "sub" / "b.txt").write_bytes(b"b" * 20)
            model_size = config.model_size
            (ctx.scratch / "model.bin").write_bytes(
                bytes(i % 251 for i in range(model_size))
            )
            state.work = sdk.DirectoryState(work)
            state.model = sdk.FileState(ctx.scratch / "model.bin")
            state.shape = (1, (2, 3))
            state.tags = {"x", "y"}
            state.raw = bytearray(b"raw")
        if state.big_size:
            with open(ctx.scratch / "big.bin", "wb") as big:
                big.truncate(state.big_size)  # sparse: no disk, all zeros
            state.big = sdk.FileState(ctx.scratch / "big.bin")
        ctx.set_timer(self.tick, after=1)
        return state

    def restore(
        self, ctx: sdk.Context, config: Config, state: FilesState, *, previous: Config
    ) -> FilesState:
        state.hook = config.hook
        if config.hook:
            # What the author-written snapshot kept: n, the files and the gallery.
            state.tree = False
            state.big_size = 0
            state.big = None
            state.table = {}
            state.work = state.model = None
            state.shape = state.tags = state.raw = None
        return state

    @tick.handler
    def on_tick(self, ctx: sdk.Context, event: sdk.TimerEvent) -> None:
        state = self.state
        state.n += 1
        state.files[f"t{state.n:04d}.bin"] = sdk.Object(bytes([state.n]) * 100)
        assert state.gallery[0] == sdk.Object(b"png", "image/png")
        assert state.gallery[1][0] == sdk.Object(b"deep", "text/x-deep")
        total = sum(item.data[0] for item in state.files.values())
        if state.big_size:
            assert state.big is not None
            assert state.big.path.stat().st_size == state.big_size
        table = state.table
        assert list(table) == sorted(table, reverse=True), "the key order changed"
        if state.tree:
            assert state.work is not None and state.model is not None
            assert state.shape == (1, (2, 3)) and type(state.shape[1]) is tuple
            assert state.tags == {"x", "y"} and state.raw == bytearray(b"raw")
            with open(state.model.path, "ab") as model:
                model.write(bytes([state.n]))
            content = state.model.path.read_bytes()
            total += content[1000 % len(content)] + content[-1]
            (state.work.path / f"t{state.n}.txt").write_bytes(b"t" * state.n)
            total += (
                state.model.path.stat().st_size
                + sum(
                    p.stat().st_size for p in state.work.path.rglob("*") if p.is_file()
                )
                + len(list(state.work.path.rglob("*")))
            )
        ctx.emit(self.report, Obs(turn=len(state.files), action=total))
        ctx.set_timer(self.tick, after=1)
