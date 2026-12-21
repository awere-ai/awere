"""Run, restore and derive in the foreground, with live control from a console.

A live attempt is controlled only from here: the lines
`pause`, `resume`, `checkpoint`, `stop` and `stop --now` come from the `--commands`
file, or from standard input. The console stays attached to the process that owns
the attempt (S11 11.3.1). A console
that has ended (end of the file, end of input, or no input at all) leaves a hold
without anyone to resume it: the attempt ends as failed (end outcome
`hold_abandoned`, after a failure-boundary checkpoint) and the hold's fix is reported.
A console that ends while the attempt is paused stops it, as `stop` would.
Under `unattended` the hold runs its timeout first, console or not.

With `--jsonl` every event is a JSON line (`awere.cli.event`, S11): `started`,
`command_applied` (a console command was applied or refused), `checkpoint_published` (one was taken
on demand), `resumed`, `held`, `console_closed` and, last, `ended` with the run's
result. With `--json` only the result is written, as `awere.cli.run`.
"""

from __future__ import annotations

import asyncio
import shlex
import sys
import threading
from collections.abc import Awaitable, Callable
from contextlib import suppress
from pathlib import Path
from typing import TextIO

import awere.runs as runs
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.base.terminal import visible_controls
from awere.cli.output import (
    Output,
    checkpoint_doc,
    hold_doc,
    hold_text,
    refusal_text,
    result_doc,
    result_text,
    run_label,
    short_run,
)

COMMANDS = "pause, resume, checkpoint, stop or stop --now"
EVENT = "event"
"""The document of each line of the event stream: `awere.cli.event`."""
_RUN_HINT_SECONDS = 5.0
_PROMPT_CHECK_SECONDS = 0.25
_PROMPT = "awere> "


def read_commands(path: Path) -> list[str]:
    """The lines of a `--commands` file.

    Raises:
        Refused: the file cannot be read.
    """
    try:
        return path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError) as error:
        raise Refused(
            Refusal(
                "commands_unreadable",
                f"reading the commands file {path}",
                str(error),
                "give a UTF-8 text file with one console command per line",
                RefusalClass.ENGINEERING,
            )
        ) from None


class Console:
    """The commands of a live attempt, applied in order as they are read."""

    def __init__(
        self, lines: list[str] | None, out: Output, terminal: TextIO | None
    ) -> None:
        self._lines = lines
        self._out = out
        self._terminal = terminal
        self._queue: asyncio.Queue[str | None] = asyncio.Queue()
        self._changed = asyncio.Event()
        self._task: asyncio.Task[None] | None = None
        self.closed = False
        """No more commands will come."""
        self.stop_requested = False
        self._announced_hold = False
        self._answering = False
        self._prompt_check: asyncio.TimerHandle | None = None

    def _write(self, text: str) -> None:
        if self._terminal is not None:
            with suppress(OSError, ValueError):
                self._terminal.write(text)
                self._terminal.flush()

    def running_hint(self, live: runs.Run, experiment: Path | None) -> None:
        if (
            self.closed
            or self.stop_requested
            or live.end_state is not None
            or live.hold is not None
            or live.status().state != "running"
        ):
            return
        name = short_run(live.run_id)
        follow = ["awere", "read", "progress", name, "--follow"]
        if experiment is not None:
            follow.extend(("-e", str(experiment.absolute())))
        self._write(
            f"{visible_controls(name)} is running. Type pause, checkpoint or stop here,\n"
            f"or follow it from another terminal: {visible_controls(shlex.join(follow))}\n"
        )

    def show_hold(self, live: runs.Run) -> None:
        self._announced_hold = True
        self._show_prompt(live)

    def _show_prompt(self, live: runs.Run) -> None:
        if (
            self._terminal is not None
            and self._announced_hold
            and not self._answering
            and not self.closed
            and not self.stop_requested
            and live.hold is not None
            and live.end_state is None
        ):
            self._write(_PROMPT)
            self._watch_prompt(live)

    def _watch_prompt(self, live: runs.Run) -> None:
        self._prompt_check = asyncio.get_running_loop().call_later(
            _PROMPT_CHECK_SECONDS, self._check_prompt, live
        )

    def _check_prompt(self, live: runs.Run) -> None:
        if live.hold is None or live.end_state is not None:
            self._announced_hold = False
            self.clear_prompt()
            self._changed.set()
        else:
            self._watch_prompt(live)

    def clear_prompt(self) -> None:
        if self._prompt_check is not None:
            self._prompt_check.cancel()
            self._prompt_check = None
            self._write("\r" + " " * len(_PROMPT) + "\r")

    def begin(self, live: runs.Run) -> None:
        stdin = sys.stdin
        if self._lines is None and stdin is not None:
            # A daemon thread: a terminal that never answers must not keep the process.
            threading.Thread(
                target=self._read,
                args=(stdin, asyncio.get_running_loop()),
                daemon=True,
            ).start()
        else:
            for line in self._lines or ():
                self._queue.put_nowait(line)
            self._queue.put_nowait(None)
        self._task = asyncio.create_task(self._serve(live))

    def _read(self, stream: TextIO, loop: asyncio.AbstractEventLoop) -> None:
        try:
            for line in stream:
                loop.call_soon_threadsafe(self._queue.put_nowait, line)
        except (OSError, ValueError, RuntimeError):
            pass  # no usable input: the console is closed
        try:
            loop.call_soon_threadsafe(self._queue.put_nowait, None)
        except RuntimeError:
            pass  # the loop is gone: the run is over

    async def end(self) -> None:
        self.clear_prompt()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    async def _serve(self, live: runs.Run) -> None:
        while True:
            line = await self._queue.get()
            self.clear_prompt()
            if line is None:
                break
            self._answering = True
            try:
                await self._apply(live, line.strip())
            except Refused as refused:
                for refusal in refused.refusals:
                    self._out.line(
                        EVENT,
                        {
                            "kind": "command_applied",
                            "command": line.strip(),
                            "ok": False,
                            "refusal": refusal.to_document(),
                        },
                        f"{line.strip()}: {self._out.stdout.status('refused')}: {refusal_text(refusal)}",
                    )
            finally:
                self._answering = False
            if self._terminal is not None:
                if live.hold is None:
                    self._announced_hold = False
                self._show_prompt(live)
            self._changed.set()
        self.closed = True
        if live.status().state == "paused":
            # Nobody is left to resume a paused attempt: it stops (a user stop, as
            # `stop` on the console would have ended it) instead of waiting for ever.
            live.stop()
            self.stop_requested = True
            self._out.line(
                EVENT,
                {
                    "kind": "console_closed",
                    "state": "paused",
                    "action": "stop",
                },
                "the console ended while the attempt was paused; no one can resume "
                "it, so the attempt stops",
            )
        self._changed.set()

    async def _apply(self, live: runs.Run, line: str) -> None:
        if not line or line.startswith("#"):
            return
        match line.split():
            case ["pause"]:
                live.pause()
                self._done(line)
            case ["resume"]:
                await live.resume()
                self._out.line(
                    EVENT,
                    {"kind": "resumed", "command": line},
                    f"{line}: {self._out.stdout.status('ok')}",
                )
            case ["checkpoint"]:
                info = await live.checkpoint()
                self._out.line(
                    EVENT,
                    {
                        "kind": "checkpoint_published",
                        "command": line,
                        "checkpoint": checkpoint_doc(info),
                    },
                    f"checkpoint: {info.name} {self._out.stdout.dim(info.content_digest)}",
                )
            case ["stop"]:
                live.stop()
                self.stop_requested = True
                self._done(line)
            case ["stop", "--now"]:
                live.stop(now=True)
                self.stop_requested = True
                self._done(line)
            case _:
                self._out.line(
                    EVENT,
                    {
                        "kind": "command_applied",
                        "command": line,
                        "ok": False,
                        "error": f"unknown command; use {COMMANDS}",
                    },
                    f"{line}: unknown command; use {COMMANDS}",
                )

    def _done(self, line: str) -> None:
        self._out.line(
            EVENT,
            {"kind": "command_applied", "command": line, "ok": True},
            f"{line}: {self._out.stdout.status('ok')}",
        )

    async def decision(self, live: runs.Run) -> bool:
        """Wait while the attempt holds: whether to drive on (it was resumed) or
        to end it (stopped, or nobody is left to resume it)."""
        while True:
            if self.stop_requested or live.end_state is not None:
                return False
            if live.hold is None:
                return True
            if self.closed:
                return False
            await self._changed.wait()
            self._changed.clear()


async def foreground(
    starter: Callable[[], Awaitable[runs.Run]],
    commands: list[str] | None,
    out: Output,
    *,
    operation: str,
    experiment: Path | None = None,
) -> runs.RunResult:
    """Start an attempt with `starter`, drive it under the console, and report."""
    live = await starter()
    if not out.json:
        levels = {
            member.isolation
            for member in (*live.lock.instances.values(), *live.lock.dynamic_instances)
        }
        out.text(
            "isolation: "
            + ", ".join(
                "debug (no sandbox)" if level == "debug" else level
                for level in sorted(levels)
            )
            if levels
            else "isolation: no components to sandbox"
        )
    out.line(
        EVENT,
        {
            "kind": "started",
            "run_id": live.run_id,
            "path": str(live.root),
            "lock_digest": live.lock.digest,
            "notices": [n.to_document() for n in live.notices],
        },
        "\n".join(
            [f"started run {run_label(live.run_id, out.stdout)}"]
            + [
                f"{out.stdout.status('note:')} {visible_controls(n.message)}"
                for n in live.notices
            ]
        ),
    )
    interactive = False
    if commands is None and not out.json and sys.stdin is not None:
        with suppress(OSError, ValueError):
            interactive = sys.stdin.isatty()
    terminal = None
    stderr = sys.stderr
    if interactive and stderr is not None:
        with suppress(OSError, ValueError):
            if stderr.isatty():
                terminal = stderr
    console = Console(commands, out, terminal)
    announced_hold = None
    async with live:
        console.begin(live)
        hint = None
        if terminal is not None:
            hint = asyncio.get_running_loop().call_later(
                _RUN_HINT_SECONDS, console.running_hint, live, experiment
            )

        def announce(hold: runs.Hold) -> None:
            nonlocal announced_hold
            announced_hold = hold
            waiting = not console.closed
            console.clear_prompt()
            out.line(
                EVENT,
                {"kind": "held", "hold": hold_doc(hold), "console": waiting},
                hold_text(hold) + _next_step(hold, waiting, interactive=interactive),
            )
            console.show_hold(live)

        try:
            while True:
                hold = await live.drive(announce)
                if hold is None:
                    break
                if not await console.decision(live):
                    break
        finally:
            if hint is not None:
                hint.cancel()
            await console.end()
        result = await live.finish(abandon=True)
    for notice in result.code_changed:
        out.notice(notice)
    body = result_doc(live.run_id, result)
    if out.mode == "jsonl":
        out.line(EVENT, {"kind": "ended", **body}, None)
    else:
        out.document(
            "run",
            body,
            result_text(
                live.run_id,
                result,
                multiple_attempts=operation == "restore",
                show_hold=(
                    announced_hold is None
                    or announced_hold.resumable
                    or result.hold != announced_hold
                ),
                timebase=live.lock.timebase,
                colour=out.stdout,
            ),
        )
    return result


def _next_step(hold: runs.Hold, waiting: bool, *, interactive: bool) -> str:
    if not hold.resumable:
        if waiting and interactive:
            return "; enter stop to end the attempt"
        if hold.timeout is not None:
            return "; the attempt ends as failed when the hold times out"
        if waiting:
            return "; the attempt ends as failed when input closes"
        return "; the attempt ends as failed"
    if not waiting:
        return "; no console is left to resume it, so the attempt ends as failed"
    return "; resume or stop on the console"
