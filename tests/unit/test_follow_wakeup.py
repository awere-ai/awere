"""A reader wakes on WAL writes, and falls back without involving the framework."""

from __future__ import annotations

import os
import sqlite3
import sys
import threading
from importlib import import_module
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.cli import wakeup
from awere.cli._colour import PLAIN
from awere.cli.output import Output
from awere.cli.wakeup import WalChanges


@pytest.mark.skipif(sys.platform != "linux", reason="inotify is Linux-only")
@pytest.mark.parametrize("existing", [False, True])
def test_sqlite_wal_commit_wakes_the_reader(tmp_path: Path, existing: bool) -> None:
    database = tmp_path / "metadata.sqlite"
    connection = sqlite3.connect(database)
    connection.execute("PRAGMA journal_mode=WAL")
    if existing:
        connection.execute("CREATE TABLE before_watch (n INTEGER)")
        connection.commit()
    try:
        with WalChanges(Path(f"{database}-wal")) as changes:
            assert changes._fd is not None
            connection.execute("CREATE TABLE after_watch (n INTEGER)")
            connection.commit()
            assert changes.wait(2)
        assert changes._fd is None
    finally:
        connection.close()


@pytest.mark.skipif(sys.platform != "linux", reason="inotify is Linux-only")
def test_wal_replacement_and_unrelated_files(tmp_path: Path) -> None:
    wal = tmp_path / "metadata.sqlite-wal"
    with WalChanges(wal) as changes:
        (tmp_path / "unrelated").write_bytes(b"x")
        assert not changes.wait(0)
        wal.write_bytes(b"old")
        assert changes.wait(2)
        wal.unlink()
        assert changes.wait(2)
        replacement = tmp_path / "replacement"
        replacement.write_bytes(b"new")
        replacement.replace(wal)
        assert changes.wait(2)


@pytest.mark.skipif(sys.platform != "linux", reason="inotify is Linux-only")
def test_a_blocked_reader_wakes_on_a_later_write(tmp_path: Path) -> None:
    wal = tmp_path / "metadata.sqlite-wal"
    waiting = threading.Event()
    result: list[bool] = []
    with WalChanges(wal) as changes:

        def read() -> None:
            waiting.set()
            result.append(changes.wait(2))

        reader = threading.Thread(target=read)
        reader.start()
        assert waiting.wait(2)
        wal.write_bytes(b"commit")
        reader.join(3)
        assert not reader.is_alive()
        assert result == [True]


@pytest.mark.parametrize("unavailable", ["platform", "libc", "init", "watch"])
def test_inotify_unavailable_uses_polling(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, unavailable: str
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(wakeup.time, "sleep", slept.append)
    monkeypatch.setattr(wakeup.time, "monotonic", lambda: 0.0)
    if unavailable == "platform":
        monkeypatch.setattr(wakeup.sys, "platform", "darwin")
    elif unavailable == "libc":
        monkeypatch.setattr(wakeup.ctypes, "CDLL", lambda *a, **kw: object())
    else:

        class Function:
            def __init__(self, result: int) -> None:
                self.result = result

            def __call__(self, *args: Any) -> int:
                return self.result

        class Libc:
            inotify_init1 = Function(
                -1 if unavailable == "init" else os.open(tmp_path, os.O_RDONLY)
            )
            inotify_add_watch = Function(-1)

        monkeypatch.setattr(wakeup.ctypes, "CDLL", lambda *a, **kw: Libc())
    with WalChanges(tmp_path / "metadata.sqlite-wal") as changes:
        assert changes._fd is None
        assert not changes.wait(0.25)
    assert slept == [0.25]


def test_a_failed_wait_closes_the_descriptor_and_polls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []

    def unavailable(*args: Any) -> Any:
        raise OSError("unavailable")

    with WalChanges(tmp_path / "metadata.sqlite-wal") as changes:
        fd = changes._fd
        monkeypatch.setattr(wakeup.select, "select", unavailable)
        monkeypatch.setattr(wakeup.time, "monotonic", lambda: 0.0)
        monkeypatch.setattr(wakeup.time, "sleep", slept.append)
        assert not changes.wait(0.25)
        assert changes._fd is None
        if fd is not None:
            with pytest.raises(OSError):
                os.fstat(fd)
    assert slept == [0.25]


def test_follow_installs_the_watch_before_reading_and_closes_it_at_the_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    follow = import_module("awere.cli.follow")
    calls: list[Any] = []
    store = tmp_path / "store"
    store.mkdir()
    (store / "metadata.sqlite").touch()
    history: Any = SimpleNamespace(path=tmp_path, kind="run_directory")

    class Progress:
        ended: Any = None

        def advance(self, history: Any) -> None:
            calls.append("read")
            if calls.count("read") == 2:
                self.ended = object()

    class Changes:
        def __init__(self, wal: Path) -> None:
            assert wal == store / "metadata.sqlite-wal"
            calls.append("watch")

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: Any) -> None:
            calls.append("close")

        def wait(self, seconds: float) -> None:
            calls.append(("wait", seconds))

    def poll() -> list[dict[str, Any]]:
        calls.append("poll")
        return [{"state": "running"}]

    def line(name: str, *args: Any) -> None:
        calls.append(name)

    monkeypatch.setattr(follow, "WalChanges", Changes)
    monkeypatch.setattr(follow, "Progress", Progress)
    monkeypatch.setattr(follow, "ended_body", lambda *args: {"state": "succeeded"})
    monkeypatch.setattr(follow.time, "monotonic", lambda: 0.0)
    assert (
        follow.follow(
            history,
            cast(Output, SimpleNamespace(document=line, stdout=PLAIN)),
            poll,
            "record",
            str,
        )
        == 0
    )
    assert calls == [
        "watch",
        "read",
        "poll",
        "record",
        ("wait", 0.25),
        "read",
        "poll",
        "record",
        "ended",
        "close",
    ]


def test_follow_prints_only_final_trajectory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.cli import read

    follow = import_module("awere.cli.follow")

    class Progress:
        ended = None
        count = 0

        def advance(self, history: Any) -> None:
            self.count += 1
            if self.count == 2:
                self.ended = True

    progress = Progress()
    monkeypatch.setattr(follow, "Progress", lambda: progress)
    monkeypatch.setattr(follow, "ended_body", lambda *a: {"state": "succeeded"})
    monkeypatch.setattr(follow.WalChanges, "wait", lambda *a: None)

    class History:
        kind = "run_directory"
        path = tmp_path

        def __enter__(self) -> Any:
            return self

        def __exit__(self, *args: Any) -> None:
            pass

    monkeypatch.setattr(read, "open_target", lambda options: (History(), []))
    final = [
        {"part": "outputs", "record": {"deliveries": ["late"]}},
        {"part": "run_end", "record": {}},
    ]

    def lines(*args: Any) -> Any:
        if not progress.ended:
            yield {"part": "batches", "record": {"t": 5}}
            yield {"part": "outputs", "record": {"deliveries": []}}
        else:
            yield from final

    monkeypatch.setattr(read, "_trajectory_lines", lines)
    printed = []
    out: Any = SimpleNamespace(
        mode="jsonl",
        document=lambda name, body, text: printed.append(body),
        stdout=PLAIN,
    )
    options: Any = SimpleNamespace(
        digest=False, lineage=False, batches=True, follow=True
    )
    assert read._trajectory(options, out) == 0
    assert printed[:-1] == final
