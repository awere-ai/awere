"""`awere read ... --follow`: the same documents as the finished read, delivered as
they commit, ending with the `ended` line of the attempt (spec S8 8.1).

A follower is a separate process. It opens the working store read-only, wakes on WAL
changes with inotify on Linux (250 ms polling as a fallback), and prints what is new.
The framework does not know that it exists: there is no subscription and no back-channel.
It reads a run directory only, and ends with the attempt it follows; a run whose process died without
an end is followed until the reader is interrupted.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Iterable, Iterator
from typing import Any

import awere.runs as runs
from awere.base.experiment_layout import STORE_MARKER
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.cli.output import Output
from awere.cli.wakeup import WalChanges
from awere.runs.observe import Progress, ViewFollower, ended_body, view_body
from awere.runs.support import store_directory

POLL_SECONDS = 0.25
"""Between two reads of the journal."""
PROGRESS_SECONDS = 1.0
"""Between two progress documents of a followed run."""

type Poll = Callable[[], Iterable[dict[str, Any]]]


def require_run_directory(history: runs.RunHistory) -> None:
    """A run can be followed in its run directory, and nowhere else."""
    if history.kind != "run_directory":
        refuse(
            "follow_unavailable",
            f"following {history.path}",
            "only a run directory can be followed: an export or a checkpoint file is"
            " finished, and a run on another machine is not reached across NFS",
            "read it without --follow",
            RefusalClass.VALIDITY,
        )


def follow(
    history: runs.RunHistory,
    out: Output,
    poll: Poll,
    name: str,
    text: Callable[[dict[str, Any]], str],
    *,
    final_only: bool = False,
) -> int:
    """Print what `poll` returns until the latest attempt has ended, then its end.

    The end is read before the last poll, so that everything the attempt wrote before
    it ended is printed first."""
    require_run_directory(history)
    progress = Progress()
    store = store_directory(history.path)
    wal = None if store is None else store / f"{STORE_MARKER}-wal"
    # Install the watch before reading, so a commit during the read is not missed.
    with WalChanges(wal) as changes:
        while True:
            progress.advance(history)
            ended = progress.ended is not None
            started = time.monotonic()
            if ended or not final_only:
                for body in poll():
                    out.document(name, body, text(body))
            if ended:
                end = ended_body(history, progress)
                assert end is not None
                out.document(
                    "ended", end, f"ended: {out.stdout.status(str(end['state']))}"
                )
                return 0
            # A read that took long gets a longer timeout too.
            changes.wait(max(POLL_SECONDS, 2 * (time.monotonic() - started)))


def views_poll(
    history: runs.RunHistory, *, instance: str | None, format: str | None
) -> Poll:
    follower = ViewFollower(history, instance=instance, format=format)

    def poll() -> list[dict[str, Any]]:
        return [view_body(item) for item in follower.poll()]

    return poll


def counted_poll(lines: Callable[[], Iterator[dict[str, Any]]]) -> Poll:
    """A poll for a read whose lines only grow: the lines already printed are skipped."""
    printed = 0

    def poll() -> list[dict[str, Any]]:
        nonlocal printed
        found: list[dict[str, Any]] = []
        for number, line in enumerate(lines()):
            if number >= printed:
                found.append(line)
        printed += len(found)
        return found

    return poll
