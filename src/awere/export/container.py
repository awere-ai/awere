"""The ZIP container of an export: members, limits and reading (S7A 7A.1)."""

from __future__ import annotations

import hashlib
import stat
import zipfile
import zlib
from collections.abc import Iterable, Iterator, Mapping
from pathlib import Path, PurePosixPath
from typing import cast

from awere.base.canonical import (
    JsonValue,
    require_canonical_json,
)
from awere.base.limits import (
    EXPORT_STRUCTURAL_LIMIT,
    SIZE_FIX,
    max_decoded_bytes,
    size_limit_reason,
)
from awere.base.refusing import refuse
from awere.base.terminal import visible_controls
from awere.export.run_export import RunExportError
from awere.export.sealing import (
    ENVELOPE_PATH,
    Envelope,
    ErrorFactory,
    Members,
    SealedReader,
    open_seal,
    plain_size,
    read_envelope,
)
from awere.storage.objects.store import OBJECT_SCHEME
from awere.storage.record_roles import ROLES
from awere.values.common import (
    CitedObjectReference,
    Sha256Digest,
)
from awere.values.keys import ExportKey

STRUCTURAL_LIMIT = EXPORT_STRUCTURAL_LIMIT
"""Bytes of one structural unit: an object read whole, one JSONL record, the root."""
CHUNK = 1024 * 1024
MANIFEST_SEGMENT_RECORDS = 65_536
"""Records of one manifest segment; every segment but the last is full."""
_SEGMENT_FIELDS = {"path", "digest", "size", "count"}


def decoded_zip_size(infos: Iterable[zipfile.ZipInfo], *, sealed: bool) -> int:
    """Total logical member bytes, using ZIP sizes before decoding any member."""
    total = 0
    for info in infos:
        size = info.file_size
        if sealed and info.filename != ENVELOPE_PATH:
            plain = plain_size(size)
            if plain is not None:
                size = plain
        total += size
    return total


def export_zip_size(path: Path) -> int:
    with zipfile.ZipFile(path) as archive:
        return decoded_zip_size(
            archive.infolist(), sealed=ENVELOPE_PATH in archive.NameToInfo
        )


def check_load_size(path: Path) -> None:
    """Bound a run or checkpoint before importing or verifying its members."""
    size = export_zip_size(path)
    limit = max_decoded_bytes.get()
    if size > limit:
        refuse(
            "export_too_large",
            f"load of {path}",
            size_limit_reason("decoded export bytes", limit),
            SIZE_FIX,
        )


RUN_LISTS = {
    "entries": "entries",
    "journal_streams": "journal-streams",
    "run_locks": "run-locks",
}
"""Run fields that grow with the run, with their manifest segment directory."""
OBJECT_SEGMENTS = "manifest/objects/"
VIEW_SEGMENTS = "manifest/views/"
VIEW_PREFIX = "views/"
"""Member prefix of the view files of a run export (`views/<attempt>/<instance>.jsonl`)."""


RUN_PREFIX = "run/"
"""Member prefix of the run export's one run (a run export holds one run)."""


class ObjectIndex:
    """Verified object table rows by digest in a private scratch database.

    Lookups after verification read one row. Sealed exports use an in-memory database.
    """

    def __init__(self, *, sealed: bool = False) -> None:
        import sqlite3

        self._db = (
            sqlite3.connect(":memory:", check_same_thread=False)
            if sealed
            else sqlite3.connect("", check_same_thread=False)
        )
        if sealed:
            self._db.execute("PRAGMA temp_store = MEMORY")
        self._db.execute("PRAGMA cache_size = -8192")
        self._db.execute(
            "CREATE TABLE objects (digest TEXT PRIMARY KEY, document BLOB) "
            "WITHOUT ROWID"
        )
        self.count = 0

    def add(self, digest: str, document: Mapping[str, object]) -> None:
        from awere.base.canonical import canonical_bytes

        self._db.execute(
            "INSERT INTO objects VALUES (?, ?)",
            (digest, canonical_bytes(document)),
        )
        self.count += 1

    def get(self, digest: str) -> dict[str, object] | None:
        from awere.base.canonical import require_canonical_json

        row = self._db.execute(
            "SELECT document FROM objects WHERE digest = ?", (digest,)
        ).fetchone()
        return cast(dict[str, object], require_canonical_json(row[0])) if row else None

    def close(self) -> None:
        self._db.close()


def structural_member(archive: Members, info: zipfile.ZipInfo) -> bytes:
    """Check ZIP metadata before reading a document into memory."""
    if info.file_size > STRUCTURAL_LIMIT:
        raise RunExportError("structural member exceeds the bounded limit")
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        raise RunExportError("structural member has an unsupported ZIP encoding")
    with archive.open(info) as stream:
        data = stream.read(info.file_size + 1)
    if len(data) != info.file_size:
        raise RunExportError("structural member size differs from its ZIP header")
    return data


def structural_file(path: Path) -> bytes:
    """Read a structural file from a working directory within the same bound."""
    with path.open("rb") as stream:
        data = stream.read(STRUCTURAL_LIMIT + 1)
    if len(data) > STRUCTURAL_LIMIT:
        raise RunExportError("structural file exceeds the bounded limit")
    return data


def read_structural_object(
    archive: Members,
    infos: Mapping[str, zipfile.ZipInfo],
    cited_object: CitedObjectReference,
) -> bytes:
    if cited_object.scheme != OBJECT_SCHEME or cited_object.size is None:
        raise RunExportError("structural object is not an embedded AWERE object")
    if cited_object.size > STRUCTURAL_LIMIT:
        raise RunExportError("structural object exceeds the bounded limit")
    info = infos.get(object_path(cited_object.locator))
    if info is None:
        raise RunExportError("structural object is absent")
    if info.file_size != cited_object.size:
        raise RunExportError("structural member size differs from reference")
    data = structural_member(archive, info)
    if Sha256Digest.from_bytes(data).value != cited_object.digest:
        raise RunExportError("structural object digest differs")
    return data


ZIP64_EXTRA = 0x0001
"""The one ZIP extra field a member may carry (S7A 7A.1)."""


def _only_zip64_extra(extra: bytes) -> bool:
    """Whether `extra` is a well-formed sequence of ZIP64 extra fields only."""
    offset = 0
    while offset < len(extra):
        if offset + 4 > len(extra):
            return False
        field_id = int.from_bytes(extra[offset : offset + 2], "little")
        size = int.from_bytes(extra[offset + 2 : offset + 4], "little")
        offset += 4 + size
        if field_id != ZIP64_EXTRA or offset > len(extra):
            return False
    return True


def _check_local_header(
    error_type: ErrorFactory, archive: zipfile.ZipFile, info: zipfile.ZipInfo
) -> None:
    stream = archive.fp
    assert stream is not None
    stream.seek(info.header_offset)
    header = stream.read(30)
    name = info.filename
    if len(header) != 30 or header[:4] != b"PK\x03\x04":
        raise error_type(f"member {name} has an invalid local ZIP header")
    flags = int.from_bytes(header[6:8], "little")
    compression = int.from_bytes(header[8:10], "little")
    if flags != info.flag_bits or compression != info.compress_type:
        raise error_type(f"member {name} has inconsistent ZIP headers")
    name_length = int.from_bytes(header[26:28], "little")
    extra_length = int.from_bytes(header[28:30], "little")
    local = stream.read(name_length + extra_length)
    if len(local) != name_length + extra_length:
        raise error_type(f"member {name} has a truncated local ZIP header")
    if local[:name_length] != info.orig_filename.encode("utf-8"):
        raise error_type(f"member {name} has inconsistent ZIP names")
    if not _only_zip64_extra(local[name_length:]):
        raise error_type(
            f"member {name} carries an extra field other than ZIP64 (S7A 7A.1)"
        )


def validated_members(
    error_type: ErrorFactory, archive: zipfile.ZipFile
) -> dict[str, zipfile.ZipInfo]:
    """Validate every member; return the run export's own name index, not a copy."""
    for info in archive.infolist():
        name = safe_member(error_type, info.orig_filename)
        if name != info.filename or (not name.isascii() and not info.flag_bits & 0x800):
            raise error_type("invalid UTF-8 ZIP member name")
        mode = info.external_attr >> 16
        if (
            info.is_dir()
            or info.create_system != 3
            or not stat.S_ISREG(mode)
            or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED)
            or info.flag_bits & 0x1
        ):
            raise error_type(
                "run export contains a nonregular, unsupported encoding, or encrypted member"
            )
        if not _only_zip64_extra(info.extra):
            raise error_type(
                f"member {name} carries an extra field other than ZIP64 (S7A 7A.1)"
            )
        _check_local_header(error_type, archive, info)
        if archive.NameToInfo.get(name) is not info:
            raise error_type("run export contains duplicate members")
    if len(archive.NameToInfo) != len(archive.infolist()):
        raise error_type("run export contains duplicate members")
    return archive.NameToInfo


def open_members(
    archive: zipfile.ZipFile,
    infos: Mapping[str, zipfile.ZipInfo],
    key: ExportKey | None,
    container: tuple[str, int],
    noun: str,
) -> tuple[Members, Mapping[str, zipfile.ZipInfo], Envelope | None]:
    """Plaintext members of a validated container, unsealing a sealed one.

    A sealed container's envelope and stored member structure are checked
    before the key is needed; reading anything else needs the key.
    """
    if ENVELOPE_PATH not in infos:
        return archive, infos, None
    envelope = read_envelope(archive, infos, container[0], container[1], RunExportError)
    if key is None:
        raise RunExportError(
            f"the {noun} is encrypted ({envelope.option['suite']}) under key "
            f"{envelope.option['key_id']}; reading it needs that key. Without the "
            "key only its envelope and member structure can be checked, and they "
            "were"
        )
    reader = SealedReader(archive, open_seal(envelope.option, key, RunExportError))
    return reader, reader.NameToInfo, envelope


def safe_member(error_type: ErrorFactory, value: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or "\\" in value
        or visible_controls(value) != value
    ):
        raise error_type("run export member path is unsafe")
    path = PurePosixPath(value)
    if (
        not path.parts
        or path.is_absolute()
        or any(part in {"", ".", ".."} for part in path.parts)
    ):
        raise error_type("run export member path is unsafe")
    if str(path) != value:
        raise error_type("run export member path is not normalized")
    return value


def object_path(digest: str) -> str:
    if not digest.startswith("sha256:") or len(digest) != 71:
        raise RunExportError("object digest is not canonical SHA-256")
    return f"objects/sha256-{digest[7:]}"


def zip_info(
    error_type: ErrorFactory, path: str, *, compression: int = zipfile.ZIP_DEFLATED
) -> zipfile.ZipInfo:
    safe_member(error_type, path)
    info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
    info.compress_type = compression
    # Python 3.12 exposes the member compression level under a private name.
    setattr(
        info,
        "compress_level" if hasattr(info, "compress_level") else "_compresslevel",
        3,
    )
    info.create_system = 3
    info.external_attr = 0o100600 << 16
    return info


def object_compression(prefix: bytes) -> int:
    """Bounded probe: avoid wrapping a checkpoint stream or ineffective data.

    No file extension/media guess changes payload meaning. Only the ZIP method
    changes; verification is identical.
    """
    if len(prefix) >= 4096 and len(zlib.compress(prefix, 3)) >= len(prefix) * 0.98:
        return zipfile.ZIP_STORED
    return zipfile.ZIP_DEFLATED


def write_bytes(archive: Members, path: str, data: bytes) -> None:
    # Both sealed formats write their envelope directly to the physical ZIP.
    method = zipfile.ZIP_STORED if path == ENVELOPE_PATH else zipfile.ZIP_DEFLATED
    archive.writestr(zip_info(RunExportError, path, compression=method), data)


def hash_member(archive: Members, info: zipfile.ZipInfo) -> str:
    hasher = hashlib.sha256()
    with archive.open(info, "r") as stream:
        for chunk in iter(lambda: stream.read(CHUNK), b""):
            hasher.update(chunk)
    return f"sha256:{hasher.hexdigest()}"


def exact_object(value: object, fields: set[str], role: str) -> dict[str, object]:
    result = require_mapping(value, role)
    if set(result) != fields:
        raise RunExportError(f"{role} fields are not exact")
    return result


def require_mapping(value: object, role: str) -> dict[str, object]:
    if not isinstance(value, dict) or not all(isinstance(key, str) for key in value):
        raise RunExportError(f"{role} must be an object")
    return cast(dict[str, object], value)


def require_sequence(value: object, role: str) -> list[object]:
    if not isinstance(value, list):
        raise RunExportError(f"{role} must be an array")
    return value


def require_text(value: object, role: str) -> str:
    if not isinstance(value, str):
        raise RunExportError(f"{role} must be text")
    return value


def require_integer(value: object, role: str) -> int:
    if type(value) is not int:
        raise RunExportError(f"{role} must be an integer")
    return value


def write_segments(
    archive: Members,
    prefix: str,
    documents: Iterable[Mapping[str, object]],
) -> dict[str, object]:
    """Write a growing manifest list as JSONL segments; return its descriptor.

    Each segment holds at most `MANIFEST_SEGMENT_RECORDS` records and each
    record at most `STRUCTURAL_LIMIT` bytes. The descriptor names every
    segment with its digest, size and record count; readers stream it.
    """
    from awere.base.canonical import canonical_bytes

    segments: list[dict[str, object]] = []
    total = 0
    iterator = iter(documents)
    pending = next(iterator, None)
    while pending is not None:
        path = f"{prefix}{len(segments) + 1:06d}.jsonl"
        hasher = hashlib.sha256()
        size = count = 0
        with archive.open(
            zip_info(RunExportError, path), "w", force_zip64=True
        ) as target:
            while pending is not None and count < MANIFEST_SEGMENT_RECORDS:
                line = canonical_bytes(pending) + b"\n"
                if len(line) > STRUCTURAL_LIMIT:
                    raise RunExportError("one manifest record exceeds its bound")
                target.write(line)
                hasher.update(line)
                size += len(line)
                count += 1
                pending = next(iterator, None)
        segments.append(
            {
                "path": path,
                "digest": f"sha256:{hasher.hexdigest()}",
                "size": size,
                "count": count,
            }
        )
        total += count
    return {"count": total, "segments": segments}


def read_segments(
    archive: Members,
    infos: Mapping[str, zipfile.ZipInfo],
    descriptor: object,
    prefix: str,
    role: str,
    members: set[str] | None = None,
) -> Iterator[dict[str, object]]:
    """Stream the records of a segmented manifest list, verifying each segment.

    Memory holds one record. A segment's digest and count are checked when it
    ends, so a consumer that verifies sees the error before it trusts a result.
    """
    from awere.base.canonical import require_canonical_json

    value = exact_object(descriptor, {"count", "segments"}, role)
    expected = require_integer(value["count"], f"{role} count")
    raw_segments = require_sequence(value["segments"], f"{role} segments")
    total = 0
    for ordinal, raw in enumerate(raw_segments, start=1):
        segment = exact_object(raw, _SEGMENT_FIELDS, f"{role} segment")
        path = f"{prefix}{ordinal:06d}.jsonl"
        if segment["path"] != path:
            raise RunExportError(f"{role} segment path differs")
        info = infos.get(path)
        size = require_integer(segment["size"], f"{role} segment size")
        count = require_integer(segment["count"], f"{role} segment count")
        if info is None or info.file_size != size:
            raise RunExportError(f"{role} segment is absent or its size differs")
        if not (
            0 < count <= MANIFEST_SEGMENT_RECORDS
            and (count == MANIFEST_SEGMENT_RECORDS or ordinal == len(raw_segments))
        ):
            raise RunExportError(f"{role} segment record count is not canonical")
        if members is not None:
            members.add(path)
        hasher = hashlib.sha256()
        seen = 0
        with archive.open(info, "r") as stream:
            while True:
                line = stream.readline(STRUCTURAL_LIMIT + 1)
                if not line:
                    break
                if len(line) > STRUCTURAL_LIMIT or not line.endswith(b"\n"):
                    raise RunExportError(f"{role} record is oversized or truncated")
                hasher.update(line)
                seen += 1
                yield require_mapping(
                    require_canonical_json(line[:-1]), f"{role} record"
                )
        if seen != count or f"sha256:{hasher.hexdigest()}" != segment["digest"]:
            raise RunExportError(f"{role} segment differs from its descriptor")
        total += count
    if total != expected:
        raise RunExportError(f"{role} record count differs")


def embedded_object(
    archive: Members,
    infos: Mapping[str, zipfile.ZipInfo],
    raw: object,
    previous: str,
) -> tuple[str, dict[str, object]]:
    """One row of a run export's or checkpoint file's object table, checked against its
    member: `(digest, row)`. `previous` is the digest of the row before, or `""`: the
    rows are in digest order without repeats (S7A 7A.2)."""
    value = exact_object(
        raw,
        {"digest", "size", "media_types", "roles", "path"},
        "embedded object",
    )
    digest = require_text(value["digest"], "object digest")
    if value["path"] != object_path(digest):
        raise RunExportError("embedded object path is not content-addressed")
    if digest <= previous:
        raise RunExportError(
            "embedded object digest is duplicated"
            if digest == previous
            else "embedded objects are not in digest order"
        )
    for field in ("media_types", "roles"):
        items = require_sequence(value[field], f"object {field}")
        if not all(isinstance(item, str) and item for item in items) or items != (
            sorted(set(cast(list[str], items)))
        ):
            raise RunExportError(f"embedded object {field} are not canonical")
    if not value["roles"] or not set(cast(list[str], value["roles"])) <= set(ROLES):
        raise RunExportError("embedded object roles are absent or unknown")
    info = infos.get(cast(str, value["path"]))
    size = require_integer(value["size"], "object byte size")
    if info is None or info.file_size != size:
        raise RunExportError("embedded object member is absent or its size differs")
    if hash_member(archive, info) != digest:
        raise RunExportError("embedded object digest differs")
    return digest, value


SCHEMAS_PREFIX = "schemas/"
"""The members of the schemas that a run export's or checkpoint file's locks name
(`schemas/<id>/<major>.<minor>.json`)."""


def schema_member(key: str) -> str:
    """The member of the schema `<id>@<major>.<minor>` that a lock names."""
    schema_id, _, version = key.rpartition("@")
    return f"{SCHEMAS_PREFIX}{schema_id}/{version}.json"


def in_path_order(required: Mapping[str, str]) -> list[tuple[str, str]]:
    """The schemas a lock names, `(<id>@<major>.<minor>, digest)`, in the order of their
    members' paths, as the content lists them (S7A 7A.2)."""
    return sorted(required.items(), key=lambda item: schema_member(item[0]))


def verify_schemas(
    archive: Members,
    infos: Mapping[str, zipfile.ZipInfo],
    declared: object,
    required: Mapping[str, str],
    members: set[str],
) -> None:
    """The export carries exactly the schemas its locks name (but the built-ins), each
    the document whose digest the lock records (S7A 7A.2 and 7A.3)."""
    found: dict[str, str] = {}
    paths: list[str] = []
    for raw in require_sequence(declared, "schemas"):
        value = exact_object(raw, {"path", "digest", "size"}, "schema")
        path = require_text(value["path"], "schema path")
        paths.append(path)
        relative = path.removeprefix(SCHEMAS_PREFIX)
        schema_id, _, name = relative.partition("/")
        if (
            not path.startswith(SCHEMAS_PREFIX)
            or "/" in name
            or not name.endswith(".json")
        ):
            raise RunExportError(f"{path} is not a schema member")
        key = f"{schema_id}@{name.removesuffix('.json')}"
        if key in found:
            raise RunExportError(f"the schema {key} is listed twice")
        digest = require_text(value["digest"], "schema digest")
        found[key] = digest
        info = infos.get(safe_member(RunExportError, path))
        size = require_integer(value["size"], "schema size")
        if info is None or info.file_size != size:
            raise RunExportError(
                f"the schema member {path} is absent or its size differs"
            )
        data = structural_member(archive, info)
        if Sha256Digest.from_bytes(data).value != digest:
            raise RunExportError(f"the schema member {path} differs from its digest")
        _check_schema_member(data, path, schema_id, name)
        members.add(path)
    if paths != sorted(paths):
        raise RunExportError("the schemas are not in order")
    if found != dict(required):
        missing = sorted(set(required) - set(found))
        if missing:
            raise RunExportError(
                f"the run's lock names the schema {missing[0]}, which the export lacks"
            )
        differing = sorted(key for key in found if required.get(key) != found[key])
        raise RunExportError(
            f"the schema {differing[0]} is not the document the run's lock records"
        )


def _check_schema_member(data: bytes, path: str, schema_id: str, name: str) -> None:
    """A schema member is a schema document in its canonical encoding, whose `id` and
    `version` are those of its path `schemas/<id>/<major>.<minor>.json`."""
    try:
        value = require_canonical_json(data)
    except ValueError as problem:
        raise RunExportError(
            f"the schema member {path} is not canonical awere-json-1: {problem}"
        ) from None
    from awere.base.schema import schema_from_value

    try:
        schema = schema_from_value(cast(JsonValue, value))
    except ValueError as problem:
        raise RunExportError(
            f"the schema member {path} is not a schema document: {problem}"
        ) from None
    if schema.id != schema_id or str(schema.version) != name.removesuffix(".json"):
        raise RunExportError(
            f"the schema member {path} is the document {schema.id} {schema.version},"
            " not the one its path names"
        )
