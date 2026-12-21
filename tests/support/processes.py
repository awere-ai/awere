"""Linux process probes scoped to this test work area and its descendants."""

from __future__ import annotations

import os
import signal
import subprocess
from collections.abc import Mapping, Sequence
from contextlib import suppress
from pathlib import Path

import awere
from awere.sandbox.backend import descendants


def captured_command(
    command: Sequence[str],
    *,
    cwd: Path,
    timeout: int,
    environment: Mapping[str, str] | None = None,
    combine_output: bool = False,
) -> subprocess.CompletedProcess[str]:
    """Bound a CLI call and kill its hosts as well as its group on interruption."""
    with subprocess.Popen(
        command,
        cwd=cwd,
        env=environment,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT if combine_output else subprocess.PIPE,
        encoding="utf-8",
        start_new_session=True,
    ) as process:
        try:
            stdout, stderr = process.communicate(timeout=timeout)
        except BaseException:
            for pid in reversed(descendants(process.pid)):
                with suppress(ProcessLookupError):
                    os.kill(pid, signal.SIGKILL)
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.communicate()
            raise
        return subprocess.CompletedProcess(command, process.returncode, stdout, stderr)


def awere_host_process_ids() -> tuple[int, ...]:
    """Return owned hosts, including orphan hosts from this source checkout.

    Other worktrees/installations may run concurrently under the same Unix user.
    Descendants cover installed/clean-copy fixtures; exact bootstrap provenance
    also catches hosts orphaned by a dead intermediate launcher in this checkout.
    A checkout must still have only one active test invocation.
    """
    assert awere.__file__ is not None
    bootstrap = Path(awere.__file__).parent / "runtime/hosting/_host_bootstrap.py"
    return _owned_hosts(Path("/proc"), os.getpid(), os.getuid(), bootstrap.resolve())


def _owned_hosts(
    proc: Path, owner_pid: int, uid: int, bootstrap: Path
) -> tuple[int, ...]:
    records: dict[int, tuple[int, bytes]] = {}
    for entry in proc.iterdir():
        if not entry.name.isdecimal():
            continue
        try:
            status = (entry / "status").read_text(encoding="utf-8")
            command = (entry / "cmdline").read_bytes()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        fields = dict(line.split(":", 1) for line in status.splitlines() if ":" in line)
        if fields.get("Uid", "").split()[:1] != [str(uid)]:
            continue
        records[int(entry.name)] = (int(fields.get("PPid", "0")), command)

    def descendant(pid: int) -> bool:
        seen: set[int] = set()
        while pid in records and pid not in seen:
            if pid == owner_pid:
                return True
            seen.add(pid)
            pid = records[pid][0]
        return pid == owner_pid

    expected = os.fsencode(bootstrap)
    return tuple(
        sorted(
            pid
            for pid, (_, command) in records.items()
            if any(arg.endswith(b"/_host_bootstrap.py") for arg in command.split(b"\0"))
            and (expected in command.split(b"\0") or descendant(pid))
        )
    )
