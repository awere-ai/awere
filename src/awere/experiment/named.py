"""Named run specs and change sets of an experiment (S7 7.4.1)."""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, NoReturn

from awere.attempt.inputs import AUTHORED_INPUT_LIMIT, AuthoredInput
from awere.attempt.inputs import InputKind as InputKind
from awere.base.digest import is_digest
from awere.base.lock.reading import DeclarationError, join
from awere.base.lock.selectors import ComponentName
from awere.base.refusal import Notice, RefusalClass
from awere.base.refusing import refuse
from awere.experiment import transaction
from awere.runs.refusals import declaration_refusal
from awere.values.common import Sha256Digest

if TYPE_CHECKING:
    from awere.lock.runspec import RunSpec
    from awere.runs.changes import Change
    from awere.runs.history import RunHistory

DIRECTORIES = {"run_spec": "specs", "change_set": "changes"}
COMMANDS = {"run_spec": "spec", "change_set": "change"}
DOCUMENTS = {"run_spec": "the run spec", "change_set": "the change set"}
_NAME = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")
_DEVICES = re.compile(r"con|prn|aux|nul|com[1-9]|lpt[1-9]")


@dataclass(frozen=True, slots=True)
class Name:
    """A name selector, distinct from a path argument."""

    value: str


def _valid_name(name: str) -> bool:
    return _NAME.fullmatch(name) is not None and _DEVICES.fullmatch(name) is None


def check_name(name: str) -> None:
    if not _valid_name(name):
        refuse(
            "spec_name_invalid",
            f"naming a document {name!r}",
            "the name is malformed or reserved",
            "use 1–64 lowercase letters, digits, underscores or hyphens, "
            "starting with a letter or digit, and avoid reserved device names",
            RefusalClass.VALIDITY,
        )


def _not_found(kind: InputKind, name: str) -> NoReturn:
    command = COMMANDS[kind]
    refuse(
        "spec_not_found",
        f"looking up {command} {name!r}",
        f"no named {command} {name!r}",
        f"use `awere list {command}s` to list names, or prefix a file path with `./`",
        RefusalClass.VALIDITY,
    )


def _read(
    path: str | Path, *, directory: int | None = None, bounded: bool = False
) -> bytes:
    flags = os.O_RDONLY | os.O_NONBLOCK
    if directory is not None:
        flags |= os.O_NOFOLLOW
    with os.fdopen(os.open(path, flags, dir_fd=directory), "rb") as stream:
        if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
            raise OSError(f"{path} must be a regular file")
        return stream.read(AUTHORED_INPUT_LIMIT + 1 if bounded else -1)


def read_file(path: Path, kind: InputKind, *, bounded: bool = False) -> bytes:
    """Read an explicitly supplied file once."""
    try:
        return _read(path, bounded=bounded)
    except OSError as error:
        raise declaration_refusal(
            DeclarationError("", f"{path}: {error}"), DOCUMENTS[kind]
        ) from None


def capture(kind: InputKind, source: str | None, data: bytes) -> AuthoredInput:
    try:
        return AuthoredInput.from_bytes(kind, source, data)
    except UnicodeDecodeError as error:
        raise declaration_refusal(
            DeclarationError("", "input is not strict UTF-8 JSON"), DOCUMENTS[kind]
        ) from error


@contextmanager
def _directory(
    root: Path, kind: InputKind, *, create: bool = False
) -> Iterator[int | None]:
    path = root / DIRECTORIES[kind]
    try:
        if create:
            path.mkdir(exist_ok=True)
        descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError:
        yield None
    else:
        try:
            yield descriptor
        finally:
            os.close(descriptor)


def read(root: Path, kind: InputKind, name: str, *, bounded: bool = False) -> bytes:
    """Read a named document under the caller's experiment hold."""
    if not _valid_name(name):
        _not_found(kind, name)
    try:
        with _directory(root, kind) as directory:
            if directory is not None:
                return _read(f"{name}.json", directory=directory, bounded=bounded)
    except FileNotFoundError:
        pass
    except OSError as error:
        raise declaration_refusal(
            DeclarationError("", str(error)), DOCUMENTS[kind]
        ) from None
    _not_found(kind, name)


def _path_refused(pointer: str) -> None:
    refuse(
        "spec_path_reference",
        "validating a named document",
        "a named document contains a path reference",
        "install the component or data and use a name or digest",
        RefusalClass.VALIDITY,
        pointer,
    )


def spec(data: bytes, *, named: bool) -> RunSpec:
    from awere.runs.spec import read_spec

    document = read_spec(data)
    if named:
        for name, ref in document.components.items():
            if ref.path is not None:
                _path_refused(join(join("/components", name), "path"))
        for prefix, entries in (
            ("/instances", document.instances.items()),
            ("/dynamic_instances", enumerate(document.dynamic_instances)),
        ):
            for key, instance in entries:
                for name, source in instance.data_bindings.items():
                    if "path" in source:
                        base = join(join(prefix, str(key)), "data_bindings")
                        _path_refused(join(join(base, name), "path"))
    return document


def changes(
    data: bytes, *, named: bool, base: Path | None = None
) -> tuple[Change, ...]:
    from awere.runs.changes import Rebind, read_changes

    document = read_changes(data, base=base)
    if named:
        for index, change in enumerate(document):
            if (
                isinstance(change, Rebind)
                and not isinstance(change.component, ComponentName)
                and not is_digest(str(change.component))
            ):
                _path_refused(f"/changes/{index}/component")
    return document


def validate(kind: InputKind, data: bytes) -> None:
    """Validate a named document, including all path forms."""
    if kind == "run_spec":
        spec(data, named=True)
    else:
        changes(data, named=True)


def listing(root: Path, kind: InputKind) -> list[dict[str, str]]:
    """List names and digests under the caller's shared experiment hold."""
    with _directory(root, kind) as directory:
        if directory is None:
            return []
        return [
            {
                "name": filename[:-5],
                "digest": digest(_read(filename, directory=directory)),
            }
            for filename in sorted(os.listdir(directory))
            if filename.endswith(".json") and _valid_name(filename[:-5])
        ]


def export_files(root: Path, kind: InputKind) -> Iterator[tuple[str, bytes]]:
    """Read and validate every named member under the held experiment view."""
    with _directory(root, kind) as directory:
        if directory is None:
            return
        for filename in sorted(os.listdir(directory)):
            if not filename.endswith(".json"):
                continue
            check_name(filename[:-5])
            yield (
                f"{DIRECTORIES[kind]}/{filename}",
                _read(filename, directory=directory),
            )


def digest(data: bytes) -> str:
    return Sha256Digest.from_bytes(data).value


def unavailable(stopped: str, error: Exception) -> NoReturn:
    refuse(
        "spec_unavailable",
        stopped,
        str(error),
        "check the named document directory and its permissions",
    )


def check_save(root: Path, kind: InputKind, name: str) -> None:
    """Check the existing destination and its input without creating anything."""
    check_name(name)
    try:
        with _directory(root, kind) as directory:
            if directory is not None:
                _read(f"{name}.json", directory=directory)
    except FileNotFoundError:
        pass
    except OSError as error:
        unavailable(f"saving the run spec as {name!r}", error)


def save(root: Path, kind: InputKind, name: str, data: bytes) -> Notice | None:
    """Atomically replace one validated document under the caller's exclusive hold."""
    check_name(name)
    filename = f"{name}.json"
    with _directory(root, kind, create=True) as directory:
        assert directory is not None
        try:
            old = _read(filename, directory=directory)
        except FileNotFoundError:
            old = None
        if old == data:
            return None
        with transaction.staging(root) as workspace:
            staged = workspace / filename
            with staged.open("xb") as stream:
                stream.write(data)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(staged, filename, dst_dir_fd=directory)
            os.fsync(directory)
            root_fd = os.open(root, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(root_fd)
            finally:
                os.close(root_fd)
    if old is None:
        return None
    before, after = digest(old), digest(data)
    return Notice(
        "spec_replaced", f"replaced {name} ({before} → {after})", (name, before, after)
    )


def recorded(
    history: RunHistory,
    *,
    attempt: int | None = None,
    kind: InputKind | None = None,
) -> AuthoredInput:
    """Select the attempt as required by read spec or add --from-run."""
    from awere.runs.support import reading

    stopped = f"reading the authored input of {history.run_id}"
    with reading(stopped):
        records = history.observed.attempts()
    if attempt is not None:
        selected = [record for record in records if record[1]["number"] == attempt]
        if not selected:
            choices = ", ".join(str(doc["number"]) for _, doc in records)
            refuse(
                "attempt_unknown",
                f"{stopped} at attempt {attempt}",
                "the run has no such attempt",
                f"choose one of the recorded attempts: {choices}"
                if choices
                else "choose a run with a recorded attempt",
                RefusalClass.VALIDITY,
            )
        records = selected
    elif records and kind is not None:
        records = [records[0] if kind == "run_spec" else records[-1]]
    value = next(
        (doc["input"] for _, doc in records if doc.get("input") is not None), None
    )
    if value is None:
        refuse(
            "spec_not_recorded",
            stopped,
            "the requested selection has no stored input",
            "choose a run or attempt with a recorded input",
            RefusalClass.VALIDITY,
        )
    if isinstance(value, dict):
        found, checksum, source, text = (
            value.get(key) for key in ("kind", "digest", "source", "text")
        )
        if (
            found in ("run_spec", "change_set")
            and isinstance(checksum, str)
            and ("source" not in value or isinstance(source, str))
            and isinstance(text, str)
            and digest(text.encode("utf-8")) == checksum
        ):
            if kind is not None and kind != found:
                refuse(
                    "input_kind_mismatch",
                    stopped,
                    f"the attempt stores a {found}, expected {kind}",
                    "choose a run or attempt with an input of the requested kind",
                    RefusalClass.VALIDITY,
                )
            return AuthoredInput(
                "run_spec" if found == "run_spec" else "change_set",
                checksum,
                source if isinstance(source, str) else None,
                text,
            )
    refuse(
        "input_invalid",
        stopped,
        "the stored input is malformed or has the wrong digest",
        "use an intact copy of the run",
        RefusalClass.VALIDITY,
    )
