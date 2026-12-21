"""Running the `awere` command and reading its documents (`awere_sdk.runs`).

Each call builds one argument vector, runs the command as a child process with `--json`
(or `--jsonl`) and decodes the document through the class generated from the CLI
schema. The layer adds no semantics: selection, validation and refusals are the
command's. What it does itself is the mapping of exit status to a result or an exception,
the reading of notices, and the passing of credentials and keys through the child's
environment.
"""

from __future__ import annotations

import os
import subprocess
import threading
from collections.abc import Callable, Iterator, Mapping, Sequence
from typing import IO, Any

from awere_sdk._authoring.framework import Awere, find_awere
from awere_sdk._refusal import Refusal, RefusalClass
from awere_sdk._refusal import Refused as _Refused
from awere_sdk._runs import cli_1
from awere_sdk._runs._errors import STDERR_TAIL, AwereError, Refused, warn
from awere_sdk._versions import REQUIRED_AWERE_FIX, version_message
from awere_sdk.canonical import parse_json_bytes

_DOCUMENTS: dict[str, tuple[int, Callable[[bytes], Any]]] = {
    "awere.cli.init": (1, cli_1.decode_initialized),
    "awere.cli.list": (1, cli_1.Listing.decode),
    "awere.cli.schemas": (1, cli_1.Schemas.decode),
    "awere.cli.schema-document": (1, cli_1.SchemaDocument.decode),
    "awere.cli.specs": (1, cli_1.Specs.decode),
    "awere.cli.remove": (1, cli_1.Removed.decode),
    "awere.cli.input": (1, cli_1.Input.decode),
    "awere.cli.plan": (1, cli_1.Plan.decode),
    "awere.cli.install": (1, cli_1.decode_installed),
    "awere.cli.export": (1, cli_1.decode_exported),
    "awere.cli.gc": (1, cli_1.Garbage.decode),
    "awere.cli.checkpoints": (1, cli_1.Checkpoints.decode),
    "awere.cli.checkpoint": (1, cli_1.CheckpointView.decode),
    "awere.cli.trajectory": (1, cli_1.TrajectoryLine.decode),
    "awere.cli.trajectory-digest": (1, cli_1.TrajectoryDigest.decode),
    "awere.cli.record": (1, cli_1.RecordLine.decode),
    "awere.cli.evidence": (1, cli_1.EvidenceLine.decode),
    "awere.cli.views": (1, cli_1.ViewLine.decode),
    "awere.cli.progress": (1, cli_1.ProgressLine.decode),
    "awere.cli.ended": (1, cli_1.EndedLine.decode),
    "awere.cli.object": (1, cli_1.ObjectWritten.decode),
    "awere.cli.lineage": (1, cli_1.Lineage.decode),
    "awere.cli.refusal": (1, cli_1.Refusal.decode),
    "awere.cli.notice": (1, cli_1.Notices.decode),
    "awere.cli.import": (1, cli_1.decode_imported),
    "awere.cli.summary": (1, cli_1.Summary.decode),
    "awere.cli.run": (1, cli_1.RunResult.decode),
    "awere.cli.event": (1, cli_1.decode_event),
}
"""Every document that the layer reads, at exactly one version, and its decoder. Any
unsupported version of a known format is `version_unsupported`."""
DOCUMENTS: dict[str, int] = {name: version for name, (version, _) in _DOCUMENTS.items()}
"""The supported version for each command response format."""
REFUSAL = "awere.cli.refusal"
NOTICE = "awere.cli.notice"
USAGE, INTERNAL, INTERRUPTED = 64, 70, 130
_MISSING_VERSION = object()


def command_of(awere: str | Sequence[str] | None) -> Awere:
    """The `awere` command by the one rule (see `find_awere`); a refusal of the rule is
    a `Refused` of the run layer."""
    try:
        return find_awere(awere, "running an awere command from Python")
    except _Refused as error:
        raise Refused(*error.refusals) from None


def environment(extra: Mapping[str, str] | None) -> dict[str, str]:
    """The child's environment: this process's, and `extra`."""
    return {**os.environ, **(extra or {})}


def _unsupported(
    format_id: object, version: object, argv: Sequence[str], status: int | None
) -> AwereError:
    reads = ", ".join(f"{k} {v}" for k, v in sorted(DOCUMENTS.items()))
    return AwereError(
        f"awere wrote the document {format_id!r} version {version!r}; this awere-sdk"
        f" reads {reads}. {REQUIRED_AWERE_FIX}",
        command=argv,
        exit_status=status,
        code="awere_document_unsupported",
    )


def peek(line: str) -> tuple[object, object] | None:
    """The `format` and `version` of a line that holds a JSON object, else `None`."""
    try:
        document = parse_json_bytes(line.encode("utf-8"))
    except (ValueError, TypeError):
        return None
    if not isinstance(document, dict):
        return None
    return document.get("format"), document.get("version", _MISSING_VERSION)


def decode(
    line: str, expected: str | None, argv: Sequence[str], status: int | None
) -> Any:
    """The document in `line`: a refusal is raised as `Refused`; any other document must
    be `expected`, of the version the layer reads."""
    found = peek(line)
    if found is None:
        raise AwereError(
            f"awere wrote no JSON document: {line[:200]!r}",
            command=argv,
            exit_status=status,
            code="awere_document_missing",
        )
    format_id, version = found
    known = _DOCUMENTS.get(str(format_id))
    if known is None:
        raise _unsupported(format_id, version, argv, status)
    if version is _MISSING_VERSION:
        raise AwereError(
            f"{format_id}: missing required member /version. {REQUIRED_AWERE_FIX}",
            command=argv,
            exit_status=status,
            code="awere_document_unsupported",
        )
    if type(version) is not int or version != known[0]:
        raise AwereError(
            f"{version_message(str(format_id), version)} {REQUIRED_AWERE_FIX}",
            command=argv,
            exit_status=status,
            code="version_unsupported",
        )
    if format_id != REFUSAL and expected is not None and format_id != expected:
        raise AwereError(
            f"awere wrote {format_id}, not the {expected} that was asked for",
            command=argv,
            exit_status=status,
            code="awere_document_unexpected",
        )
    try:
        document = known[1](line.encode("utf-8"))
    except Exception as error:  # noqa: BLE001 - a document that does not fit its class
        raise AwereError(
            f"the document {format_id} version {version} does not match this"
            f" awere-sdk's class for it: {error}. {REQUIRED_AWERE_FIX}",
            command=argv,
            exit_status=status,
            code="awere_document_unsupported",
        ) from None
    if format_id == REFUSAL:
        raise refusal_of(document, argv, status)
    return document


def refusal_of(
    document: cli_1.Refusal, argv: Sequence[str], status: int | None, stderr: str = ""
) -> Refused:
    refusals = [
        Refusal(
            item.code,
            item.stopped,
            item.why,
            item.fix,
            RefusalClass(item.class_),
            item.pointer,
        )
        for item in document.refusals
    ] or [
        Refusal(
            "awere_refusal_empty",
            "an awere command",
            "awere refused without saying why",
            "run the awere command by hand to see its message",
            RefusalClass.ENGINEERING,
        )
    ]
    return Refused(*refusals, command=argv, exit_status=status, stderr=stderr)


def _notices_on_line(line: str) -> tuple[cli_1.Notice, ...] | None:
    """Keep stderr verbatim unless it is a supported notice document."""
    if line.startswith("{") and peek(line) == (NOTICE, 1):
        try:
            return cli_1.Notices.decode(line.encode("utf-8")).notices
        except Exception:  # noqa: BLE001 - malformed documents remain diagnostics
            return None
    return None


class Child:
    """A running `awere` command: its standard error is drained by a thread, so that
    neither pipe blocks."""

    def __init__(
        self,
        argv: Sequence[str],
        env: Mapping[str, str] | None,
        *,
        stdin: bool = False,
        launch: bool = False,
        descriptors: tuple[int, ...] = (),
    ) -> None:
        self.argv = tuple(argv)
        child_env = environment(env)
        reader, writer = os.pipe() if launch else (None, None)
        if reader is not None:
            child_env["_AWERE_LAUNCH_NOTICE_FD"] = str(reader)
        try:
            self.process = subprocess.Popen(
                list(argv),
                stdin=subprocess.PIPE if stdin else subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=child_env,
                pass_fds=descriptors if reader is None else (*descriptors, reader),
                text=True,
                encoding="utf-8",
                errors="replace",
            )
        except BaseException as error:
            if writer is not None:
                os.close(writer)
            if not isinstance(error, OSError):
                raise
            raise Refused(
                Refusal(
                    "awere_not_found",
                    "running an awere command from Python",
                    f"{argv[0]} cannot be run: {error}",
                    "install awere or activate its environment, or name it with awere=",
                    RefusalClass.ENGINEERING,
                ),
                command=argv,
            ) from None
        finally:
            if reader is not None:
                os.close(reader)
        self._ack = writer
        self._warning_error: BaseException | None = None
        self._chunks: list[str] = []
        self._notices: list[cli_1.Notice] = []
        self._drain = threading.Thread(
            target=self._read_stderr, args=(self.process.stderr,), daemon=True
        )
        self._drain.start()
        self._warned = False

    def _read_stderr(self, stream: IO[str] | None) -> None:
        assert stream is not None
        try:
            for line in stream:
                notices = _notices_on_line(line)
                if notices is None:
                    self._chunks.append(line)
                    continue
                for notice in notices:
                    if notice.code != "credential_destination":
                        self._notices.append(notice)
                        continue
                    try:
                        warn([notice])
                    except BaseException as error:
                        # Keep draining if a warning filter turns this into an error.
                        self._warning_error = error
                    if self._ack is not None:
                        try:
                            os.write(
                                self._ack, b"+" if self._warning_error is None else b"-"
                            )
                        except BrokenPipeError:
                            pass  # The command already exited.
        finally:
            if self._ack is not None:
                os.close(self._ack)

    @property
    def stdout(self) -> IO[str]:
        assert self.process.stdout is not None
        return self.process.stdout

    @property
    def stdin(self) -> IO[str]:
        assert self.process.stdin is not None
        return self.process.stdin

    def stderr(self) -> str:
        self._drain.join()
        return "".join(self._chunks)

    def finish(self) -> tuple[int, str]:
        """Wait for the end; return the exit status and the standard error without the
        notices (which are issued as warnings, once)."""
        status = self.process.wait()
        text = self.stderr()
        self._close()
        if not self._warned:
            self._warned = True
            if self._warning_error is not None:
                raise self._warning_error
            warn(self._notices)
        return status, text.removesuffix("\n")

    def _close(self) -> None:
        for stream in (self.process.stdin, self.process.stdout, self.process.stderr):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass

    def stop(self) -> None:
        """End a command that is still running, and reap it."""
        process = self.process
        for stream in (process.stdin, process.stdout):
            if stream is not None:
                try:
                    stream.close()
                except OSError:
                    pass
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(5)
            except subprocess.TimeoutExpired:
                process.kill()
        process.wait()
        self._drain.join()
        self._close()


def call(
    awere: Awere,
    words: Sequence[str],
    *,
    expected: str,
    env: Mapping[str, str] | None = None,
    stream: bool = False,
    descriptors: tuple[int, ...] = (),
) -> Any:
    """Run `awere WORDS --json` and return the decoded document."""
    argv = [*awere.command, *words, "--jsonl" if stream else "--json"]
    child = Child(
        argv, env, launch=expected == "awere.cli.run", descriptors=descriptors
    )
    try:
        output = child.stdout.read()
    finally:
        status, stderr = child.finish()
    line = next((x for x in reversed(output.splitlines()) if x.strip()), "")
    if status in (USAGE, INTERNAL, INTERRUPTED) and peek(line) is None:
        raise AwereError(
            f"`awere {' '.join(words[:2])}` exited {status}: {stderr.strip()[-300:]}",
            command=argv,
            exit_status=status,
            stderr=stderr,
        )
    try:
        document = decode(line, expected, argv, status)
    except Refused as refused:
        refused.stderr = stderr[-STDERR_TAIL:]
        raise
    except AwereError as error:
        error.stderr = stderr[-STDERR_TAIL:]
        if not line:
            error.args = (
                f"`awere {' '.join(words[:2])}` exited {status} without a document:"
                f" {stderr.strip()[-300:]}",
            )
        raise
    if status not in (0, 1):
        raise AwereError(
            f"`awere {' '.join(words[:2])}` exited {status} with a document that is"
            " not a refusal",
            command=argv,
            exit_status=status,
            stderr=stderr,
        )
    return document


def lines(
    awere: Awere,
    words: Sequence[str],
    *,
    expected: str,
    env: Mapping[str, str] | None = None,
) -> Iterator[Any]:
    """Run `awere WORDS --jsonl` and yield its documents as they arrive. Closing the
    iterator ends the child; a refusal is raised when it is read."""
    argv = [*awere.command, *words, "--jsonl"]
    child = Child(argv, env)
    finished = False
    try:
        for line in child.stdout:
            if not line.strip():
                continue
            try:
                yield decode(line, expected, argv, None)
            except Refused as refused:
                status, stderr = child.finish()
                finished = True
                refused.exit_status, refused.stderr = status, stderr[-STDERR_TAIL:]
                raise
        status, stderr = child.finish()
        finished = True
        if status != 0:
            raise AwereError(
                f"`awere {' '.join(words[:2])}` exited {status}: {stderr.strip()[-300:]}",
                command=argv,
                exit_status=status,
                stderr=stderr,
            )
    finally:
        if not finished:
            child.stop()
