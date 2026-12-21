"""A live attempt: `run`, `rerun`, `restore` and `derive` with `--jsonl` and a console
(S11 11.3.1)."""

from __future__ import annotations

from collections.abc import Iterator, Mapping, Sequence
from contextlib import ExitStack
from types import TracebackType
from typing import Self

from awere_sdk._authoring.framework import Awere
from awere_sdk._runs import cli_1
from awere_sdk._runs._errors import STDERR_TAIL, AwereError, Refused
from awere_sdk._runs._process import (
    INTERNAL,
    INTERRUPTED,
    USAGE,
    Child,
    decode,
)

RUN_FORMAT = "awere.cli.run"
RUN_VERSION = 1


class LiveAttempt:
    """A run, rerun, restore or derive in progress, with its console.

    A context manager: leaving it while the attempt is still running (an exception,
    or an early `break`) sends `stop --now` and waits for the end.

        with exp.start_run(spec) as attempt:
            for event in attempt.events():
                if isinstance(event, runs.EventStarted):
                    attempt.checkpoint()
            result = attempt.wait()

    A refusal of the command is raised by the first read of `events()` (or `wait()`).
    """

    def __init__(
        self,
        awere: Awere,
        words: Sequence[str],
        env: Mapping[str, str] | None = None,
        *,
        cleanup: ExitStack | None = None,
    ) -> None:
        self._cleanup = cleanup if cleanup is not None else ExitStack()
        self._argv = [*awere.command, *words, "--jsonl"]
        try:
            self._child = Child(self._argv, env, stdin=True, launch=True)
        except BaseException:
            self._cleanup.close()
            raise
        self._ended: cli_1.EventEnded | None = None
        self._console_open = True
        self._exhausted = False
        self._status: int | None = None
        self._stderr = ""

    def __enter__(self) -> Self:
        return self

    def __exit__(
        self,
        kind: type[BaseException] | None,
        error: BaseException | None,
        trace: TracebackType | None,
    ) -> None:
        try:
            if self._ended is None and not self._exhausted and self._console_open:
                self.stop(now=True)
            self._close_stdin()
            if not self._exhausted:
                try:
                    self._drain()
                except AwereError:
                    if kind is None:
                        raise
        finally:
            try:
                if self._child.process.poll() is None or not self._exhausted:
                    self._child.stop()
            finally:
                self._cleanup.close()

    def _close_stdin(self) -> None:
        if self._console_open:
            self._console_open = False
            try:
                self._child.stdin.close()
            except OSError:
                pass

    def _command(self, line: str) -> None:
        if not self._console_open:
            raise ValueError("the console is closed")
        try:
            self._child.stdin.write(line + "\n")
            self._child.stdin.flush()
        except (BrokenPipeError, ValueError):
            # The attempt ended; its `ended` event says how.
            self._console_open = False

    def pause(self) -> None:
        """Ask the console to pause the attempt.

        Raises:
            ValueError: If the console is closed.
        """
        self._command("pause")

    def resume(self) -> None:
        """Ask the console to resume a paused attempt.

        Raises:
            ValueError: If the console is closed.
        """
        self._command("resume")

    def checkpoint(self) -> None:
        """Ask the console to take an on-demand checkpoint.

        Raises:
            ValueError: If the console is closed.
        """
        self._command("checkpoint")

    def stop(self, *, now: bool = False) -> None:
        """Ask the console to stop the attempt.

        Args:
            now: Stop immediately with `stop --now`. The default sends `stop`.

        Raises:
            ValueError: If the console is closed.
        """
        self._command("stop --now" if now else "stop")

    def close_console(self) -> None:
        """Close the console input.

        A paused attempt stops when its console closes.
        """
        self._close_stdin()

    def _finish(self) -> None:
        try:
            if self._status is None:
                self._status, self._stderr = self._child.finish()
        finally:
            # A warning turned into an exception can escape after the pipes
            # close. Do not drain them again when leaving the context.
            self._exhausted = True
            self._cleanup.close()

    def _drain(self) -> None:
        for _ in self.events():
            pass

    def events(self) -> Iterator[cli_1.Event]:
        """Read events from the attempt in order.

        Yields:
            Decoded events through the terminal `ended` event.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        if self._ended is not None or self._exhausted:
            return
        for line in self._child.stdout:
            if not line.strip():
                continue
            try:
                event = decode(line, "awere.cli.event", self._argv, None)
            except Refused as refused:
                self._finish()
                refused.exit_status, refused.stderr = self._status, self._stderr
                raise
            if isinstance(event, cli_1.EventEnded):
                self._ended = event
                yield event
                break
            yield event
        self._finish()
        if self._ended is None:
            status = self._status
            if status == 0:
                message = "awere ended the stream without an `ended` event"
            else:
                message = (
                    f"`awere` exited {status} without an `ended` event:"
                    f" {self._stderr.strip()[-300:]}"
                )
            raise AwereError(
                message,
                command=self._argv,
                exit_status=status,
                stderr=self._stderr[-STDERR_TAIL:],
                code="awere_stream_incomplete"
                if status not in (USAGE, INTERNAL, INTERRUPTED)
                else None,
            )

    def wait(self) -> cli_1.RunResult:
        """Drain the remaining events and wait for the attempt to end.

        Returns:
            The run result with state `succeeded`, `failed` or `stopped`.

        Raises:
            Refused: If the command is unavailable, incompatible or refuses the operation.
            AwereError: If the command fails to produce a usable result.
        """
        if self._ended is None:
            self._drain()
        ended = self._ended
        assert ended is not None
        self._close_stdin()
        self._finish()
        return cli_1.RunResult(
            format=RUN_FORMAT,
            version=RUN_VERSION,
            run_id=ended.run_id,
            state=ended.state,
            path=ended.path,
            lock_digest=ended.lock_digest,
            end=ended.end,
            hold=ended.hold,
            failures=ended.failures,
            logs=ended.logs,
            counts=ended.counts,
            notices=ended.notices,
        )


__all__ = ["LiveAttempt"]
