"""Sandbox process handling shared by the two launch paths (S9 9.6.9): the
hosts of the local-process launcher (`launch.local`) and the network packages
(`launch.netpackage`).

`start_sandboxed` starts a backend's command with its filter on a memory file and the
sandbox's first process held until its limits are set; `signal_group` signals a process
group that may be gone already; `discard` removes an attempt directory and never raises.
What is particular to a host (its bootstrap, data and snapshot directories) stays in
`launch.local`, and what is particular to a package (its handover and kept trees) in
`launch.netpackage`.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
from pathlib import Path

from awere.base.filesystem import remove_tree
from awere.base.refusal import Refusal, RefusalClass
from awere.launch.interface import LaunchFailure
from awere.sandbox.backend import HeldStart, SandboxCommand

SANDBOX_START_SECONDS = 30.0
"""How long a backend may take to create a sandbox's first process."""


LOG_TAIL_BYTES = 64 * 1024
"""How much of each log `collect` keeps (the tail)."""


def log_tail(path: Path) -> str:
    """Read the bounded end of a private process log before cleanup."""
    try:
        with path.open("rb") as stream:
            size = stream.seek(0, os.SEEK_END)
            stream.seek(max(0, size - LOG_TAIL_BYTES))
            return stream.read().decode("utf-8", "replace")
    except OSError:
        return ""


async def start_sandboxed(
    command: SandboxCommand, attempt: Path, out: int, err: int
) -> tuple[asyncio.subprocess.Process, int | None]:
    """Start the backend's command: its filter on a memory file, and its first process
    held until its limits are set. Only `command.descriptors` reach the host: the
    backend closes the three of its own before it runs it, and `close_fds` the rest.
    Returns the backend's process and the sandbox's first process, as this process sees
    it (None when the backend reported none, or is not held)."""
    with HeldStart(command) as start:
        process = await asyncio.create_subprocess_exec(
            *start.argv,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=out,
            stderr=err,
            cwd=attempt,
            env=dict(command.environment),
            pass_fds=start.pass_fds,
            start_new_session=True,
        )
        start.spawned()
        if not command.held:
            return process, None
        try:
            pid = await asyncio.wait_for(
                asyncio.to_thread(start.first), SANDBOX_START_SECONDS
            )
            try:
                start.limit(pid)
            except ProcessLookupError:
                # The backend can report a child and lose it before prlimit.
                # Keep the failed process available so callers can collect its log.
                status = await asyncio.wait_for(process.wait(), SANDBOX_START_SECONDS)
                if status != 0:
                    return process, None
                raise
        except (OSError, TimeoutError) as error:
            signal_group(process.pid, signal.SIGKILL)
            await process.wait()
            raise LaunchFailure(
                Refusal(
                    "sandbox_not_started",
                    "the sandbox of a host",
                    f"its limits could not be set: {error!r}",
                    "check the stage's standard error in the failure record, and whether"
                    " the backend works here: `bwrap --version`",
                    RefusalClass.ENGINEERING,
                ),
                stderr=log_tail(attempt / "stderr.log"),
            ) from None
        start.release()
        return process, pid


def discard(attempt: Path) -> None:
    """Remove an attempt directory, also one that its host made unreadable in part;
    what cannot be removed even then stays (cleanup never raises)."""
    with contextlib.suppress(OSError):
        remove_tree(attempt)


def signal_group(group: int, number: int) -> None:
    """Send signal `number` to the process group `group`; a group that is gone, or no
    longer ours, is no error."""
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.killpg(group, number)


__all__ = [
    "SANDBOX_START_SECONDS",
    "discard",
    "log_tail",
    "signal_group",
    "start_sandboxed",
]
