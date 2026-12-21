"""Reading never writes into a working store (S7 7.4.1), with real processes.

A writer process commits continuously into a store while other processes run every
read interface against it. In a window where the writer is paused (its connection
stays open, so the store is live) the store directory must be byte-identical after
the reads, except for the wal-index (`-shm`) that SQLite's read marks live in. A
stopped store must be identical in full and gain no `-wal` or `-shm`. A store a crash
left with a log that holds commits and no wal-index is refused by every read
interface, and left unchanged.
"""

from __future__ import annotations

import hashlib
import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path

import pytest

from awere import runs as runs
from awere.base.experiment_layout import DATABASE_FILENAME
from awere.base.refusal import Refused
from awere.storage import LocalStorage
from awere.storage.inspection import inspect_storage
from awere.values.errors import StorageRecoveryRequiredError
from tests.support.run_fixture import paged_run

pytestmark = pytest.mark.integration

PROJECT_ROOT = Path(__file__).parents[2]
WRITER = """
import asyncio, sys, time
from pathlib import Path
from tests.support.run_fixture import restore_paged

async def main(store_directory, control):
    controller = await restore_paged(store_directory)
    written = 0
    while not (control / "stop").exists():
        if (control / "pause").exists():
            (control / "paused").write_text(str(written))
            while (control / "pause").exists() and not (control / "stop").exists():
                time.sleep(0.005)
            (control / "paused").unlink(missing_ok=True)
            continue
        controller.pause()
        await controller.resume()
        written += 2
        if written == 2:
            (control / "ready").write_text("ready")
        time.sleep(0.005)
    controller.stop()
    assert await controller.run() == "stopped"
    controller.store.close()

asyncio.run(main(Path(sys.argv[1]), Path(sys.argv[2])))
"""
"""A process that appends journal records to a store as fast as it can, until told to stop."""
WALLCLOCK = 120


def _until(path: Path, present: bool = True) -> None:
    deadline = time.monotonic() + WALLCLOCK
    while path.exists() != present:
        assert time.monotonic() < deadline, f"timed out waiting for {path}"
        time.sleep(0.005)


def _state(store: Path) -> dict[str, tuple[int, int, str]]:
    """Every file below `store`: size, modification time and content digest."""
    found: dict[str, tuple[int, int, str]] = {}
    for directory, names, files in os.walk(store):
        for name in names:
            found[os.path.relpath(Path(directory, name), store) + "/"] = (0, 0, "")
        for name in files:
            path = Path(directory, name)
            state = path.stat()
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            found[os.path.relpath(path, store)] = (
                state.st_size,
                state.st_mtime_ns,
                digest,
            )
    return found


def _without_index(state: dict[str, tuple[int, int, str]]) -> dict[str, object]:
    """The state with the wal-index reduced to its existence: read marks live there."""
    return {
        name: (value if not name.endswith("-shm") else "wal-index")
        for name, value in state.items()
    }


def _reader(
    store: Path, scratch: Path, *flags: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            sys.executable,
            "-m",
            "tests.support.store_reading",
            str(store),
            str(scratch),
            *flags,
        ],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=WALLCLOCK,
        check=False,
    )


def _cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "awere", *arguments],
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        timeout=WALLCLOCK,
        check=False,
    )


class Writer:
    """A process that commits to `store` until stopped; `pause` keeps its connection open."""

    def __init__(self, store: Path, control: Path) -> None:
        control.mkdir()
        self.control = control
        self.process = subprocess.Popen(
            [sys.executable, "-c", WRITER, str(store), str(control)],
            cwd=PROJECT_ROOT,
        )
        _until(control / "ready")

    def pause(self) -> int:
        (self.control / "pause").write_text("")
        _until(self.control / "paused")
        # The writer may have created the file but not yet written the number.
        deadline = time.monotonic() + WALLCLOCK
        while not (text := (self.control / "paused").read_text()).strip():
            assert time.monotonic() < deadline, "the writer did not report its pause"
            time.sleep(0.01)
        return int(text)

    def resume(self) -> None:
        (self.control / "pause").unlink()
        _until(self.control / "paused", present=False)

    def stop(self) -> None:
        (self.control / "stop").write_text("")
        assert self.process.wait(WALLCLOCK) == 0

    def kill(self) -> None:
        self.process.send_signal(signal.SIGKILL)
        self.process.wait(WALLCLOCK)


@pytest.fixture
def store(tmp_path: Path) -> Path:
    return paged_run(tmp_path / "run", "r", evidence=1).store


def _names(store: Path) -> set[str]:
    return {entry.name for entry in store.iterdir()}


EXPECTED = {
    DATABASE_FILENAME,
    DATABASE_FILENAME + "-wal",
    DATABASE_FILENAME + "-shm",
    "objects",
    "temporary",
    "attempt.claim",
}


def test_every_read_interface_leaves_a_live_store_unchanged(
    tmp_path: Path, store: Path
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    writer = Writer(store, tmp_path / "control")
    try:
        seen: list[int] = []
        for round_ in range(3):
            # Readers while the writer commits: gap-free committed prefixes that grow.
            live = _reader(store, scratch, "--rounds", "2")
            assert live.returncode == 0, live.stderr
            counts = [json.loads(line) for line in live.stdout.splitlines()]
            assert all(count["audited"] > 0 for count in counts)
            seen.append(max(sum(count["records"].values()) for count in counts))
            assert _names(store) <= EXPECTED
            # The writer paused with its connection open: the store is live, and the
            # reads must not change a byte of it (the wal-index only by read marks).
            committed = writer.pause()
            assert committed > 0
            before = _state(store)
            assert DATABASE_FILENAME + "-wal" in before
            paused = _reader(store, scratch, "--rounds", "1")
            assert paused.returncode == 0, paused.stderr
            cli = _cli("read", "summary", "--path", str(store))
            assert cli.returncode == 0, cli.stderr
            after = _state(store)
            assert _without_index(after) == _without_index(before)
            assert set(after) == set(before)
            writer.resume()
        assert seen == sorted(seen) and seen[0] < seen[-1]
    finally:
        writer.stop()


def test_a_stopped_store_is_read_with_no_effect_at_all(
    tmp_path: Path, store: Path
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    # A finished run, folded and verified completely, then the same store after a
    # writer process grew it and closed it: no sidecar in either state.
    for grow in (False, True):
        if grow:
            writer = Writer(store, tmp_path / "control")
            time.sleep(0.5)
            writer.stop()
        assert _names(store) <= EXPECTED - {
            DATABASE_FILENAME + "-wal",
            DATABASE_FILENAME + "-shm",
        }
        before = _state(store)
        for _ in range(2):
            read = _reader(store, scratch, "--fold")
            assert read.returncode == 0, read.stderr
            cli = _cli("read", "summary", "--path", str(store))
            assert cli.returncode == 0, cli.stderr
            assert _state(store) == before
        # In process too, with the objects verified.
        assert inspect_storage(store).journals
        runs.inspect(store)
        assert _state(store) == before
        assert not (store / (DATABASE_FILENAME + "-wal")).exists()
        assert not (store / (DATABASE_FILENAME + "-shm")).exists()


def test_a_store_a_crash_left_with_a_log_and_no_index_is_refused_and_unchanged(
    tmp_path: Path, store: Path
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    writer = Writer(store, tmp_path / "control")
    time.sleep(0.5)
    writer.kill()
    (store / (DATABASE_FILENAME + "-shm")).unlink()
    wal = store / (DATABASE_FILENAME + "-wal")
    assert wal.stat().st_size > 0
    before = _state(store)

    read = _reader(store, scratch)
    assert read.returncode != 0
    assert "store_needs_recovery" in read.stderr
    for text in ("stopped", "why", "fix"):
        assert text in read.stderr
    assert "open it once with a writing command" in read.stderr
    for arguments in (
        ("read", "summary", "--path", str(store)),
        ("read", "checkpoints", "--path", str(store), "--json"),
    ):
        refused = _cli(*arguments)
        assert refused.returncode != 0
        assert "store_needs_recovery" in refused.stdout + refused.stderr
    with pytest.raises(Refused) as caught:
        runs.open_run(store)
    assert caught.value.refusals[0].code == "store_needs_recovery"
    with pytest.raises(Refused) as caught:
        runs.export(store, scratch / "refused.awere-run")
    assert caught.value.refusals[0].code == "store_needs_recovery"
    with pytest.raises(StorageRecoveryRequiredError):
        LocalStorage(store, read_only=True)
    with pytest.raises(Refused) as caught:
        runs.gc(store)
    assert caught.value.refusal.code == "store_needs_recovery"
    assert not (scratch / "refused.awere-run").exists()
    assert _state(store) == before

    # A writing command recovers it, and it reads again.
    runs.gc(store, confirm=True)
    assert runs.inspect(store).run_id == "r"


def test_a_store_left_by_a_killed_writer_with_its_index_is_read_as_a_prefix(
    tmp_path: Path, store: Path
) -> None:
    writer = Writer(store, tmp_path / "control")
    time.sleep(0.5)
    writer.kill()
    names = _names(store)
    assert DATABASE_FILENAME + "-wal" in names and DATABASE_FILENAME + "-shm" in names
    before = _state(store)
    read = _reader(store, tmp_path)
    assert read.returncode == 0, read.stderr
    after = _state(store)
    assert _without_index(after) == _without_index(before)
