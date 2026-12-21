"""The `awere` command as the authoring tools use it.

The SDK imports nothing from `awere`: it runs the command and reads its versioned
`--json` documents. The command is found by one rule, shared with `awere_sdk.runs`: the
command that the caller names (`--awere CMD`, `awere=`), else the `awere` executable
beside `sys.executable` (the caller's own environment, without `PATH`), else `awere` on
`PATH`. Its version is checked first (lockstep), once per process and command.
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import awere_sdk._runs.cli_1 as cli_1
from awere_sdk._refusal import Refusal, RefusalClass, Refused
from awere_sdk._version import __version__
from awere_sdk._versions import REQUIRED_AWERE_FIX, version_message
from awere_sdk.canonical import parse_json_bytes

REQUIRED = __version__
"""The `awere` release that this SDK requires: the release of its own version
(S11 11.1). Its authoring tools read `awere`'s documents of the
exact versions below, which a later `awere` may change."""
_DECODERS = {
    "awere.cli.init": cli_1.decode_initialized,
    "awere.cli.install": cli_1.decode_installed,
    "awere.cli.specs": cli_1.Specs.decode,
    "awere.cli.schemas": cli_1.Schemas.decode,
    "awere.cli.schema-document": cli_1.SchemaDocument.decode,
    "awere.cli.component-pack": cli_1.ComponentPack.decode,
    "awere.cli.release-pack": cli_1.ReleasePack.decode,
    "awere.cli.release-check": cli_1.ReleaseCheck.decode,
    "awere.cli.conformance": cli_1.decode_conformance,
    "awere.cli.schema-check": cli_1.SchemaCheck.decode,
    "awere.cli.schema-validate": cli_1.SchemaValidate.decode,
    "awere.cli.refusal": cli_1.Refusal.decode,
}
DOCUMENTS = dict.fromkeys(_DECODERS, 1)
_VERSION = re.compile(r"awere (\S+)\s*")


def _environment() -> dict[str, str]:
    """A relative import path would change meaning during experiment discovery."""
    environment = os.environ.copy()
    if "PYTHONPATH" in environment:
        environment["PYTHONPATH"] = os.pathsep.join(
            path
            for path in environment["PYTHONPATH"].split(os.pathsep)
            if os.path.isabs(path)
        )
    return environment


@dataclass(frozen=True)
class Awere:
    """The `awere` command: its argument vector prefix and its version."""

    command: tuple[str, ...]
    version: str

    def run(
        self, *arguments: str | os.PathLike[str], stopped: str, cwd: Path | None = None
    ) -> tuple[int, dict[str, Any]]:
        """Run `awere ARGUMENTS --json`; return the exit status and the document. A
        refusal document is raised as `Refused` with its refusals."""
        command = [*self.command, *map(str, arguments), "--json"]
        if cwd is not None and (executable := shutil.which(command[0])) is not None:
            command[0] = os.path.abspath(executable)
        try:
            completed = subprocess.run(
                command, cwd=cwd, env=_environment(), capture_output=True, text=True
            )
        except OSError as error:
            raise Refused(
                Refusal(
                    "awere_not_found",
                    stopped,
                    f"{shlex.join(command[:1])} cannot be run: {error}",
                    "install awere or activate its environment, or name it with"
                    " --awere CMD",
                    RefusalClass.ENGINEERING,
                )
            ) from None
        text = completed.stdout.strip()
        try:
            document = parse_json_bytes(
                (text.splitlines()[-1] if text else "").encode()
            )
        except (ValueError, IndexError):
            values = set()
            for argument, following in zip(command, command[1:]):
                option, equals, attached = argument.partition("=")
                if option in ("--credential", "--key", "--source-key"):
                    value = attached if equals else following
                    values.add(value)
                    if option == "--credential":
                        values.add(value.partition("=")[2])
            diagnostic = completed.stderr.strip()
            for value in sorted(values - {""}, key=len, reverse=True):
                for spelling in (
                    shlex.quote(value),
                    repr(value)[1:-1],
                    ascii(value)[1:-1],
                    value,
                ):
                    diagnostic = diagnostic.replace(spelling, "<redacted>")
            raise Refused(
                Refusal(
                    "awere_document_unsupported",
                    stopped,
                    f"awere exited {completed.returncode} without a"
                    f" JSON document: {diagnostic[-2000:]}",
                    REQUIRED_AWERE_FIX,
                    RefusalClass.ENGINEERING,
                )
            ) from None
        document = check_document(document, stopped)
        if document.get("format") == "awere.cli.refusal":
            raise Refused(*refusals(document, stopped))
        return completed.returncode, document

    def installed_schemas(
        self, directory: Path, *, explicit: bool = False
    ) -> Path | None:
        """Find an experiment through the CLI’s schema listing."""
        stopped = f"finding the experiment for {directory}"
        try:
            if explicit:
                _, document = self.run(
                    "list", "schemas", "--experiment", directory, stopped=stopped
                )
            else:
                _, document = self.run(
                    "list", "schemas", cwd=directory, stopped=stopped
                )
        except Refused as error:
            if not explicit and all(
                item.code == "experiment_not_found" for item in error.refusals
            ):
                return None
            raise
        experiment = Path(document["experiment"])
        _ = document["schemas"]  # The schema listing must contain its inventory.
        return experiment


def check_document(document: object, stopped: str) -> dict[str, Any]:
    """Require the complete schema for a recognized document and version."""
    if not isinstance(document, dict):
        format_id, version = None, None
    else:
        format_id, version = document.get("format"), document.get("version")
    expected = DOCUMENTS.get(str(format_id))
    if expected is None:
        raise Refused(
            Refusal(
                "awere_document_unsupported",
                stopped,
                f"awere wrote the document {format_id!r} version {version!r}; this"
                " awere-sdk reads "
                + ", ".join(f"{k} {v}" for k, v in sorted(DOCUMENTS.items())),
                REQUIRED_AWERE_FIX,
                RefusalClass.ENGINEERING,
            )
        )

    if isinstance(document, dict) and "version" not in document:
        raise Refused(
            Refusal(
                "awere_document_unsupported",
                stopped,
                f"{format_id}: missing required member /version",
                REQUIRED_AWERE_FIX,
                RefusalClass.ENGINEERING,
            )
        )
    if type(version) is not int or version != expected:
        raise Refused(
            Refusal(
                "version_unsupported",
                stopped,
                version_message(str(format_id), version),
                REQUIRED_AWERE_FIX,
                RefusalClass.ENGINEERING,
            )
        )

    try:
        _DECODERS[str(format_id)](json.dumps(document).encode())
    except (ValueError, TypeError) as error:
        raise Refused(
            Refusal(
                "awere_document_unsupported",
                stopped,
                f"{format_id} version {version}: {error}",
                REQUIRED_AWERE_FIX,
                RefusalClass.ENGINEERING,
            )
        ) from None

    assert isinstance(document, dict)
    return document


def refusals(document: dict[str, Any], stopped: str) -> list[Refusal]:
    found = []
    for item in document.get("refusals", []):
        found.append(
            Refusal(
                str(item.get("code") or "awere_refusal_empty"),
                str(item.get("stopped") or stopped),
                str(item.get("why") or "awere refused it"),
                str(item.get("fix") or "see the reason"),
                RefusalClass.VALIDITY
                if item.get("class") == "validity"
                else RefusalClass.ENGINEERING,
                item.get("pointer"),
            )
        )
    return found or [
        Refusal(
            "awere_refusal_empty",
            stopped,
            "awere refused without saying why",
            "run the awere command by hand to see its message",
            RefusalClass.ENGINEERING,
        )
    ]


_CHECKED: dict[tuple[str, ...], Awere] = {}
"""The commands whose version was checked in this process (lockstep is checked once)."""


def beside_python() -> str | None:
    """The `awere` executable in the directory of `sys.executable`, as the process
    reports it (not resolved through links, so a virtual environment stays selected)."""
    if not sys.executable:
        return None
    candidate = Path(sys.executable).parent / "awere"
    if candidate.is_file() and os.access(candidate, os.X_OK):
        return str(candidate)
    return None


def find_awere(option: str | Sequence[str] | None, stopped: str) -> Awere:
    """The `awere` command, with its version checked.

    One rule: `option` (a command line such as `--awere CMD` gives, or an argument
    vector such as `[sys.executable, "-m", "awere"]`), else the `awere` beside
    `sys.executable`, else `awere` on `PATH`."""
    if option is not None:
        command = (
            tuple(shlex.split(option)) if isinstance(option, str) else tuple(option)
        )
        if not command:
            raise Refused(
                Refusal(
                    "awere_not_found",
                    stopped,
                    "the command that names awere is empty",
                    "name it, for example [sys.executable, '-m', 'awere']",
                    RefusalClass.ENGINEERING,
                )
            )
    else:
        found = beside_python() or shutil.which("awere")
        if found is None:
            raise Refused(
                Refusal(
                    "awere_not_found",
                    stopped,
                    "there is no `awere` command beside the Python interpreter or on"
                    " PATH",
                    "install awere (`uv add awere`) or activate its environment, or"
                    " name it with --awere CMD",
                    RefusalClass.ENGINEERING,
                )
            )
        command = (found,)
    # Resolve before changing directories. In module mode exclude the child
    # working directory and PYTHONPATH from both version and command lookup.
    executable = shutil.which(command[0])
    if executable is not None:
        command = (os.path.abspath(executable), *command[1:])
    # Isolated mode ignores every PYTHON* variable, so the caller's wish to write no
    # byte-code is passed as the option it stands for.
    isolated = ("-I", "-B") if os.environ.get("PYTHONDONTWRITEBYTECODE") else ("-I",)
    for index in range(1, len(command) - 1):
        if command[index : index + 2] == ("-m", "awere"):
            command = (*command[:index], *isolated, *command[index:])
            break
    if command in _CHECKED:
        return _CHECKED[command]
    try:
        completed = subprocess.run(
            [*command, "--version"], env=_environment(), capture_output=True, text=True
        )
    except OSError as error:
        raise Refused(
            Refusal(
                "awere_not_found",
                stopped,
                f"{command[0]} cannot be run: {error}",
                "install awere or activate its environment, or name it with"
                " --awere CMD",
                RefusalClass.ENGINEERING,
            )
        ) from None
    match = _VERSION.fullmatch(completed.stdout)
    if completed.returncode != 0 or match is None:
        raise Refused(
            Refusal(
                "awere_version_unsupported",
                stopped,
                f"`{shlex.join(command)} --version` printed"
                f" {completed.stdout.strip()!r}, not `awere X`",
                REQUIRED_AWERE_FIX,
                RefusalClass.ENGINEERING,
            )
        )
    version = match[1]
    if version != REQUIRED:
        raise Refused(
            Refusal(
                "awere_version_unsupported",
                stopped,
                f"awere {version} is not awere {REQUIRED}, which awere-sdk {REQUIRED}"
                " requires",
                f"install awere {REQUIRED} (`pip install awere=={REQUIRED}`), or the"
                f" awere-sdk of your awere ({version})",
                RefusalClass.ENGINEERING,
            )
        )
    _CHECKED[command] = checked = Awere(command, version)
    return checked


def translate(refusal: Refusal, staged: Path, project: Path) -> Refusal:
    """A refusal of `awere` with the staged path written as the project's."""

    def swap(text: str) -> str:
        return text.replace(str(staged), str(project))

    return Refusal(
        refusal.code,
        swap(refusal.stopped),
        swap(refusal.why),
        swap(refusal.fix),
        refusal.refusal_class,
        refusal.pointer,
    )


def relay(error: Refused, pairs: Sequence[tuple[Path, Path]]) -> Refused:
    translated = []
    for refusal in error.refusals:
        for staged, project in pairs:
            refusal = translate(refusal, staged, project)
        translated.append(refusal)
    return Refused(*translated)
