"""The errors and notices of the run layer (`awere_sdk.runs`).

A run's outcome is never an exception: `failed` and `stopped` are results. An exception
means that the command did not produce a result: it refused (`Refused`) or it failed as
a program (`AwereError`).
"""

from __future__ import annotations

import os
import warnings
from collections.abc import Sequence

from awere_sdk._refusal import Refusal
from awere_sdk._refusal import Refused as _Refused
from awere_sdk._runs.cli_1 import Notice

_HERE = os.path.dirname(os.path.abspath(__file__)) + os.sep
STDERR_TAIL = 2_000
"""How much of the standard error an error keeps (the end)."""


class AwereError(Exception):
    """An `awere` command did not produce a document that the caller can use.

    Exit status 64 (usage), 70 (internal), 130 (interrupted), a missing document, a
    document of a format or version this SDK does not read, or a command that could
    not be started.

    `command` is the argument vector (credentials and keys travel in the environment,
    never in it), `exit_status` the exit status (`None` when the command did not
    start), `stderr` the last 2,000 characters of its standard error, and `code` the
    stable code of the problem when this SDK found it.
    """

    def __init__(
        self,
        message: str,
        *,
        command: Sequence[str] = (),
        exit_status: int | None = None,
        stderr: str = "",
        code: str | None = None,
    ) -> None:
        Exception.__init__(self, message)
        self.command: tuple[str, ...] = tuple(command)
        self.exit_status = exit_status
        self.stderr = stderr[-STDERR_TAIL:]
        self.code = code


class Refused(AwereError, _Refused):
    """An AWERE command that was refused or could not be located.

    Each member of `refusals` describes what stopped, why and how to fix it.
    This exception also covers discovery of an incompatible AWERE release.
    """

    def __init__(
        self,
        *refusals: Refusal,
        command: Sequence[str] = (),
        exit_status: int | None = None,
        stderr: str = "",
    ) -> None:
        _Refused.__init__(self, *refusals)
        self.command = tuple(command)
        self.exit_status = exit_status
        self.stderr = stderr[-STDERR_TAIL:]
        self.code = refusals[0].code


class AwereNotice(UserWarning):
    """A warning with a notice from an AWERE command.

    To turn notices into errors in tests, use
    `warnings.simplefilter("error", AwereNotice)`.
    """

    def __init__(self, notice: Notice) -> None:
        super().__init__(notice)
        self.notice = notice

    def __str__(self) -> str:
        return f"{self.notice.code}: {self.notice.message}"

    @property
    def code(self) -> str:
        """The stable notice code."""
        return self.notice.code

    @property
    def subjects(self) -> tuple[str, ...]:
        """The names of the instances or ports the notice concerns."""
        return self.notice.subjects


def warn(notices: Sequence[Notice]) -> None:
    """Issue each notice as an `AwereNotice` warning, attributed to the first caller
    outside the run layer."""
    for notice in notices:
        warnings.warn(AwereNotice(notice), skip_file_prefixes=(_HERE,))
