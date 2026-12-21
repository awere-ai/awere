"""The serialization schemas of the spec, kept executable.

`spec/schema/awere/schemas/` holds the schemas of the run spec (`awere.run-spec`), the
change set (`awere.change-set`), the lock (`awere.lock`), export containers,
journal payloads, framework states and scheduling specs (S6A, S6B, S10 10.8, S7A,
S7B).
`install()` wraps the framework's readers and writers so that
every document the test suite reads strictly or writes is also validated against its
schema, in the process of the test. A reader that accepts a document, or a writer that
emits one, must satisfy the schema; a schema that is stricter than its reader is a
defect of the schema. Violations are collected, never raised inside the code under
test, and the autouse fixture of `tests/conftest.py` fails the test that caused them.

The schema language cannot express every reader rule (the annexes list them), so a
schema may accept a document that the reader refuses; the direction checked here is
the one that matters: nothing a reader accepts or a writer emits is outside its schema.
The export containers are checked as files, because every writer and reader of them
works on a ZIP file: a ZIP file that a test closes after writing, and a container that a
reader (`inspect_run_export`, the run export, checkpoint file and experiment export
readers) accepts, have their JSON members validated (`check_container`). The rows of the
JSONL members of a run export are validated with the schema types of their rows; a sealed
export keeps only its envelope in plaintext.
Processes that the tests start (the `awere` command) are not covered.
"""

from __future__ import annotations

import functools
import hashlib
import json
import sys
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any, cast

from awere.base.canonical import JsonValue
from awere.base.schema import Schema, ValidationError, read_schema, validate

SCHEMAS = Path(__file__).resolve().parents[2] / "spec" / "schema" / "awere" / "schemas"

VIOLATIONS: list[str] = []
"""Documents that a schema refused, with their format and pointer."""
SEEN: dict[str, int] = {}
"""Validations by format: emitted payloads and distinct other documents."""

_SCHEMAS: dict[str, Schema] = {}
_CHECKED: set[str] = set()
_INSTALLED = False


def record_document(record: Any) -> dict[str, JsonValue]:
    """A fold record with its external version header (S7B 7B.1)."""
    from awere.attempt.records import written_version

    return {
        "record_type": record.record_type,
        "record_version": written_version(record),
        "payload": cast(JsonValue, dict(record.payload)),
    }


def validate_record(document: dict[str, JsonValue]) -> None:
    """Validate the header and the schema type it selects."""
    from awere.attempt.payloads import _check_members, type_name
    from awere.storage.record_roles import require_version

    schema = schema_of("journal-record", 2)
    validate(schema, document)
    kind = cast(str, document["record_type"])
    version = cast(int, document["record_version"])
    require_version(kind, version, lambda why: ValidationError("/record_version", why))
    name = type_name(kind)
    try:
        validate(schema, document["payload"], name)
        _check_members(kind, cast(dict[str, object], document["payload"]))
    except ValidationError as error:
        raise ValidationError("/payload" + error.pointer, error.reason) from None


def check_record(document: dict[str, JsonValue], where: str) -> None:
    """Check every emitted payload, without failing inside the code under test."""
    key = f"journal-record/{document['record_type']}/{document['record_version']}"
    SEEN[key] = SEEN.get(key, 0) + 1
    try:
        validate_record(document)
    except ValidationError as error:
        VIOLATIONS.append(f"{where}: {key}{error.pointer}: {error.reason}")


def check_state(document: JsonValue, where: str) -> None:
    """Check framework state against its published schema."""
    check("framework-state", document, where, "FrameworkState", 4)


def schema_of(name: str, version: object = None) -> Schema:
    """The schema document `name` at the major `version`, or at its newest."""
    key = f"{name}-{version}.0.json"
    if not (SCHEMAS / key).exists():
        key = max(path.name for path in SCHEMAS.glob(f"{name}-[0-9]*.0.json"))
    if key not in _SCHEMAS:
        _SCHEMAS[key] = read_schema(SCHEMAS / key)
    return _SCHEMAS[key]


def check(
    name: str,
    document: JsonValue,
    where: str,
    type_name: str | None = None,
    version: object = None,
) -> None:
    """Validate `document` against the schema `name`, at the major `version` for a row of
    a container and at its own for a root; record a violation."""
    key = f"{name}/{type_name}"
    text = json.dumps(document, sort_keys=True, default=str)
    token = f"{key}/{version}/" + hashlib.sha256(text.encode()).hexdigest()
    if token in _CHECKED:
        return
    SEEN[key] = SEEN.get(key, 0) + 1
    try:
        validate(
            schema_of(
                name,
                document.get("version")
                if version is None and isinstance(document, dict)
                else version,
            ),
            document,
            type_name,
        )
    except ValidationError as error:
        VIOLATIONS.append(f"{where}: {name}{error.pointer}: {error.reason}")
    else:
        _CHECKED.add(token)


def validated_text(
    name: str,
    data: bytes,
    where: str,
    type_name: str | None = None,
    version: object = None,
) -> None:
    """Validate the JSON in `data` (a member of a container)."""
    from awere.base.canonical import parse_json_bytes

    check(name, cast(JsonValue, parse_json_bytes(data)), where, type_name, version)


_ROWS = (
    ("run/metadata.jsonl", "MetadataLine"),
    ("run/journals/", "JournalLine"),
    ("run/manifest/entries/", "Entry"),
    ("run/manifest/journal-streams/", "JournalStream"),
    ("run/manifest/run-locks/", "RunLock"),
    ("manifest/objects/", "EmbeddedObject"),
)
_ROWS_PER_MEMBER = 200
"""Rows validated per JSONL member, read from its start: they are many, and alike, and\na test of memory must not see this check."""
_ROOTS = {
    "run-export.json": "run-export",
    "checkpoint-file.json": "checkpoint-file",
    "experiment-export.json": "experiment-export",
}
_CONTAINERS: set[tuple[str, int, int]] = set()
_READING = False


def check_container(path: object) -> None:
    """Validate the JSON members of the export container `path` against its schemas."""
    global _READING
    if not isinstance(path, (str, Path)) or _READING:
        return
    file = Path(path)
    try:
        stat = file.stat()
    except OSError:
        return
    token = (str(file), stat.st_size, stat.st_mtime_ns)
    if token in _CONTAINERS:
        return
    _CONTAINERS.add(token)
    _READING = True
    try:
        with zipfile.ZipFile(file) as archive:
            names = archive.namelist()
            for root, schema in _ROOTS.items():
                if root in names:
                    validated_text(schema, archive.read(root), f"{root} of {file.name}")
            if "envelope.json" in names:
                validated_text(
                    "sealed-export", archive.read("envelope.json"), "envelope.json"
                )
            if "run-export.json" not in names:
                return
            root = json.loads(archive.read("run-export.json"))
            for member in names:
                for prefix, row in _ROWS:
                    if member.startswith(prefix) and member.endswith(".jsonl"):
                        with archive.open(member) as stream:
                            for _ in range(_ROWS_PER_MEMBER):
                                line = stream.readline(64 * 1024 * 1024)
                                if not line:
                                    break
                                validated_text(
                                    "run-export",
                                    line,
                                    f"{member} of {file.name}",
                                    row,
                                    root["version"],
                                )
    except (OSError, zipfile.BadZipFile, ValueError):
        return  # not a container: the code under test is the one to say so
    finally:
        _READING = False


def _written_by_the_framework() -> bool:
    """Whether a writer of `awere.export` is closing the ZIP file: a test that builds
    a damaged container by hand is not a writer of the framework."""
    frame = sys._getframe(2)
    for _ in range(12):
        if frame is None:
            return False
        if str(frame.f_globals.get("__name__", "")).startswith("awere.export."):
            return True
        frame = frame.f_back
    return False


def _after(owner: Any, attribute: str, handler: Callable[..., None]) -> None:
    """Replace `owner.attribute` by a wrapper that calls `handler(result, *args)`
    after the original returns."""
    original = getattr(owner, attribute)
    if isinstance(original, (classmethod, staticmethod)):
        raise TypeError("wrap the bound function, not the descriptor")

    @functools.wraps(original)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        result = original(*args, **kwargs)
        handler(result, *args, **kwargs)
        return result

    setattr(owner, attribute, wrapper)


def install() -> None:
    """Wrap the readers and writers once per process."""
    global _INSTALLED
    if _INSTALLED:
        return
    _INSTALLED = True
    from awere.attempt import changes as engine

    # Validate generated records at their production boundaries. Hand-built damaged
    # journal fixtures are reader inputs, not framework writers. In particular,
    # wrapping Record.__init__ would also check deliberate malformed replay inputs.
    from awere.attempt.controller import RunController
    from awere.attempt.fold import Fold
    from awere.attempt.records import NETWORK_RECORD_VERSION
    from awere.lock.lock import Lock
    from awere.lock.runspec import RunSpec
    from awere.network.attempt import NetworkAttempt
    from awere.runs import changes as _changes
    from awere.schedule.engine import Scheduler
    from awere.schedule.records import Trajectory

    def records_written(records: Any) -> None:
        for record in records:
            check_record(record_document(record), "journal payload written")

    for method in ("call", "offer"):
        _after(
            Fold,
            method,
            lambda result, *_a, **_k: records_written(result.records),
        )
    for method in ("violation", "initialize_instance", "stop", "fail"):
        _after(Fold, method, lambda result, *_a, **_k: records_written(result))
    _after(Fold, "step", lambda result, *_a, **_k: records_written(result[1]))
    _after(
        RunController,
        "_journal",
        lambda _result, _self, records, *_a, **_k: records_written(records),
    )
    _after(
        Scheduler,
        "state",
        lambda result, *_a, **_k: check_state(result, "framework state written"),
    )

    _after(
        Trajectory,
        "document",
        lambda result, *_a, **_k: check(
            "trajectory", result, "trajectory document computed", version=1
        ),
    )

    attach = NetworkAttempt.attach

    @functools.wraps(attach)
    def attach_checked(
        self: Any, write: Any, put: Any, spool: Any = None, **kwargs: Any
    ) -> None:
        def write_checked(payload: Any, *a: Any, **k: Any) -> Any:
            check_record(
                {
                    "record_type": "run.network",
                    "record_version": NETWORK_RECORD_VERSION,
                    "payload": payload,
                },
                "network payload written",
            )
            return write(payload, *a, **k)

        attach(self, write_checked, put, spool, **kwargs)

    setattr(NetworkAttempt, "attach", attach_checked)

    _after(
        RunSpec,
        "from_document",
        lambda _result, document, *_a, **_k: check(
            "run-spec", document, "run spec read"
        ),
    )
    _after(
        Lock,
        "from_document",
        lambda _result, document, *_a, **_k: check("lock", document, "lock read"),
    )
    _after(
        Lock,
        "to_document",
        lambda result, *_a, **_k: check("lock", result, "lock written"),
    )
    # The scheduling spec of each attempt record (S7B 7B.8): the controller writes it.
    from awere.attempt import controller as _controller

    def spec_written(result: Any, *_a: Any, **_k: Any) -> None:
        check("schedule-spec", result, "scheduling spec written")

    _after(_controller, "spec_document", spec_written)
    for cls in (
        engine.Rebind,
        engine.SetConfig,
        engine.Inject,
        engine.ReplacePending,
        engine.Settings,
    ):
        _after(
            cls,
            "document",
            lambda result, *_a, **_k: check(
                "change-set", result, "change written", "Change"
            ),
        )
    read_document = _changes._read_document

    @functools.wraps(read_document)
    def read_whole(document: object) -> Any:
        result = read_document(document)
        # The header here; each change is checked once the reader accepts it.
        header = {**cast(dict[str, JsonValue], document), "changes": []}
        check("change-set", header, "change set read")
        return result

    _changes._read_document = read_whole  # ty: ignore[invalid-assignment]
    original = _changes._read_change

    @functools.wraps(original)
    def read_change(document: object, pointer: str) -> Any:
        result = original(document, pointer)
        check("change-set", cast(JsonValue, document), "change read", "Change")
        return result

    _changes._read_change = read_change  # ty: ignore[invalid-assignment]

    # The export containers: written ZIP files, and the readers that accept a file.
    original_close = zipfile.ZipFile.close

    def close(self: zipfile.ZipFile) -> None:
        writing = self.mode in "wxa" and self.fp is not None
        original_close(self)
        if writing and _written_by_the_framework():
            check_container(self.filename)

    zipfile.ZipFile.close = close
    from awere.export import checkpoint_file
    from awere.export.experiment_export import ExperimentExport
    from awere.export.verification import VerifiedRunExport

    _after(
        VerifiedRunExport,
        "__init__",
        lambda _result, self, path, *_a, **_k: check_container(path),
    )
    verify_checkpoint = checkpoint_file._verify

    def verify(physical: Any, *a: Any, **k: Any) -> Any:
        mounted = verify_checkpoint(physical, *a, **k)
        check_container(physical.filename)
        return mounted

    setattr(checkpoint_file, "_verify", verify)
    _after(
        ExperimentExport,
        "__init__",
        lambda _result, self, path, *_a, **_k: check_container(path),
    )
