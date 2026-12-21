"""S7A and S7B 7B.2: the run export container, its journal chains and its objects.

The checks ``container``, ``chain`` and ``objects`` covering S7A 7A.1, 7A.2 and 7A.6. The export is
read member by member from the ZIP file; nothing is extracted."""

import hashlib
import itertools
import re
import stat
import zipfile
import zlib
from contextlib import contextmanager
from typing import BinaryIO

from . import canonical, observations, records
from .interfaces import Fail
from .run_index import Documents, ObjectIndex
from .run_lock import read_lock
from .run_objects import METADATA, Closure
from .schema_document import SCHEMA_ID, check_carried_schema
from .terminal import visible_controls
from .wire import (
    Invalid,
    TooLarge,
    decode,
    form_check,
    max_decoded_bytes,
    schema_catalog,
    size_refusal,
    unknown_builtin,
)

ROOT = "run-export.json"
LOCK_TYPE = "application/vnd.awere.lock+json"
SEGMENT_MAX, LINE_MAX = 65536, 64 * 2**20
DOCUMENT_MAX, OBJECT_MAX, CHUNK = 64 << 20, 512 << 30, 1 << 20
JOURNALS_KEPT, END = 16 << 20, object()
ZIP_ERRORS = (
    KeyError,
    zipfile.BadZipFile,
    zlib.error,
    EOFError,
    NotImplementedError,
    ValueError,
    RuntimeError,
    OSError,
)
TAGS = tuple(
    f"{cause}, {choice}"
    for cause in ("host log", "protected data")
    for choice in ("public-hub upload permitted", "unprotected export")
)

SEGMENTS = records.fields(
    count=records.NAT,
    segments=records.listof(
        records.fields(
            path=records.text,
            digest=records.DIGEST,
            size=records.NAT,
            count=records.POS1,
        )
    ),
)
NONEMPTY = records.pattern(r"(?s).+")
RUN = records.fields(
    run_id=NONEMPTY,
    lock_digest=records.DIGEST,
    origin=records.anything,
    entries=SEGMENTS,
    journal_streams=SEGMENTS,
    run_locks=SEGMENTS,
)
PROTECTION = records.fields(
    encryption=records.anything,
    redaction=records.nothing,
    public_hub_upload=records.enum("permitted", "refused"),
)
SCHEMA_ROW = records.fields(path=records.text, digest=records.DIGEST, size=records.NAT)
CONTENT_FIELDS = dict(
    run=RUN,
    objects=SEGMENTS,
    external_objects=records.listof(records.CITED, order=canonical.encode),
    protection=PROTECTION,
    schemas=records.listof(SCHEMA_ROW, order=lambda s: s["path"]),
    tags=records.listof(records.enum(*TAGS), order=str),
    protect_data=records.boolean,
    project_protect_data=records.boolean,
    completeness=records.mapof(records.anything),
    counts=records.mapof(records.NAT),
    warnings=records.listof(records.mapof(records.anything), order=canonical.encode),
)
CONTENT = records.struct(CONTENT_FIELDS | dict(views=records.nullable(SEGMENTS)))
CREATION = records.fields(
    created_at_unix_ns=records.NAT,
    producer=records.enum("awere"),
    producer_version=NONEMPTY,
)
ROOT_FIELDS = dict(
    format=records.anything,
    version=records.anything,
    creation=CREATION,
    content_root=records.DIGEST,
)
ROOT_FORM = records.struct(ROOT_FIELDS | {"content": CONTENT})
ENTRY = records.fields(
    path=records.text,
    kind=records.enum("metadata", "journal_record"),
    digest=records.DIGEST,
    size=records.NAT,
    record_count=records.NAT,
)
STREAM = records.fields(
    stream_id=records.text,
    path=records.text,
    record_count=records.NAT,
    journal_digest=records.DIGEST,
)
LOCK_FIELDS = dict(
    object=records.CITED,
    content_digest=records.DIGEST,
    instances=records.IDS,
    recording=records.fields(messages=records.enum("full", "digest")),
)
RUN_LOCK = records.struct(LOCK_FIELDS | {"dynamic_groups": records.IDS})
OBJECT = records.fields(
    digest=records.DIGEST,
    size=records.NAT,
    path=records.text,
    media_types=records.listof(NONEMPTY, order=str, nonempty=True),
    roles=records.listof(NONEMPTY, order=str),
)
VIEW = records.fields(
    path=records.text,
    attempt=records.text,
    instance=records.text,
    formats=records.IDS,
    digest=records.DIGEST,
    size=records.NAT,
    lines=records.NAT,
)
VIEW_LINE = records.struct(
    dict(
        commit=records.NAT,
        data=records.anything,
        format=records.text,
        position=records.tup(records.NAT, records.NAT),
        sequence=records.NAT,
        sync=records.boolean,
        version=records.INT,
    ),
    opt=dict(gap=records.POS1),
)
VIEW_MAX = 32 << 20
META = records.fields(
    kind=records.enum("run", "attempt"),
    identity=records.text,
    revision=records.POS1,
    record_version=records.anything,
    created_at_unix_ns=records.NAT,
    updated_at_unix_ns=records.NAT,
    payload_digest=records.DIGEST,
    payload=records.anything,
)
JOURNAL_LINE = records.fields(
    stream_id=records.text,
    sequence=records.POS1,
    record_type=records.pattern(r"run\.[a-z_]+"),
    record_version=records.anything,
    payload_digest=records.DIGEST,
    payload=records.anything,
    created_at_unix_ns=records.NAT,
)


class Unreadable(Exception):
    """The input is not a run export this verifier reads at all (exit status 2)."""


class KeyNeeded(Unreadable):
    """An intact sealed envelope for which no usable key was supplied."""


class MissingExport(Unreadable):
    """The supplied export path does not exist."""


def chain_start(stream_id):
    """The chain head of an empty stream (S7B 7B.2)."""
    return canonical.digest(
        {"format": "awere.journal-chain", "version": 1, "stream_id": stream_id}
    )


def chain_link(prior, record):
    """``record`` holds stream_id, sequence, record_type, record_version and
    payload_digest.
    """
    return canonical.digest(
        {
            "format": "awere.journal-chain",
            "version": 1,
            "prior": prior,
            "record": record,
        }
    )


def _member_name_ok(info):
    """A normalized relative UTF-8 member name (S7A 7A.1 Container)."""
    name = info.orig_filename
    return (
        name == info.filename == visible_controls(name)
        and "\\" not in name
        and all(part not in ("", ".", "..") for part in name.split("/"))
        and (name.isascii() or bool(info.flag_bits & 0x800))
    )


def _extra_ids(extra):
    """The header ids of a ZIP extra field (S7A 7A.1: only ZIP64, 0x0001)."""
    ids, offset = [], 0
    while offset + 4 <= len(extra):
        ids.append(int.from_bytes(extra[offset : offset + 2], "little"))
        offset += 4 + int.from_bytes(extra[offset + 2 : offset + 4], "little")
    return ids if offset == len(extra) else [None]


def member_problems(archive, info):
    """ZIP metadata common to S7A containers, including their local headers."""
    name = info.filename
    if not _member_name_ok(info):
        raise Unreadable(
            f"member name {name!r} is not a normalized relative UTF-8 path"
        )
    if info.create_system != 3 or not stat.S_ISREG(info.external_attr >> 16):
        yield f"member {name!r} is not a regular Unix file"
    if info.flag_bits & 0x1:
        yield f"member {name!r} is encrypted"
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
        yield f"member {name!r}: compression {info.compress_type}"
    archive.fp.seek(info.header_offset)
    local = archive.fp.read(30)
    if len(local) != 30 or local[:4] != b"PK\x03\x04":
        yield f"member {name!r} has an invalid local header"
        return
    name_length = int.from_bytes(local[26:28], "little")
    extra_length = int.from_bytes(local[28:30], "little")
    local_fields = archive.fp.read(name_length + extra_length)
    if len(local_fields) != name_length + extra_length:
        yield f"member {name!r} has a truncated local header"
    elif local_fields[:name_length] != info.orig_filename.encode("utf-8"):
        raise Unreadable(f"member {name!r} has inconsistent ZIP names")
    elif any(
        i != 0x0001
        for i in _extra_ids(info.extra) + _extra_ids(local_fields[name_length:])
    ):
        yield f"member {name!r} has an extra field other than ZIP64"
    local_flags = int.from_bytes(local[6:8], "little")
    local_compression = int.from_bytes(local[8:10], "little")
    if local_flags != info.flag_bits or local_compression != info.compress_type:
        yield f"member {name!r} has inconsistent ZIP headers"


def decoded_zip_size(archive):
    infos = archive.infolist()
    if "envelope.json" not in archive.NameToInfo:
        return sum(info.file_size for info in infos)
    from .sealed import plaintext_size

    return sum(
        plain
        if info.filename != "envelope.json"
        and (plain := plaintext_size(info.file_size)) is not None
        else info.file_size
        for info in infos
    )


def hash_prefix(stream, size, *, count_lines=False):
    """Read up to size bytes from the current position in bounded chunks."""
    digest = hashlib.sha256()
    total = lines = 0
    while total < size and (data := stream.read(min(size - total, CHUNK))):
        total += len(data)
        digest.update(data)
        if count_lines:
            lines += data.count(b"\n")
    return total, "sha256:" + digest.hexdigest(), lines


class Export:
    """A run export being verified. ``fail(check, detail, key)`` records a failure."""

    def __init__(
        self, path: str | BinaryIO, fail: Fail, key: bytes | None = None
    ) -> None:
        self.fail, self.sealed, self.key_id = fail, None, None
        self.listed = {ROOT}
        self.malformed, self.publications = set(), {}
        self.journals, self.docs, self.locks = {}, {}, {}
        self.objects = None
        self.unknown_schemas = set()
        self.pending_retry_total = None
        self.attempts, self.run_line, self.content = {}, None, None
        self.kept = 0
        try:
            self.zip = zipfile.ZipFile(path)
        except FileNotFoundError:
            raise MissingExport("no such file") from None
        except (OSError, UnicodeError, zipfile.BadZipFile) as e:
            raise Unreadable(f"not a ZIP container: {e}") from None
        try:
            self._read_root(key)
        except BaseException:
            self.zip.close()
            raise

    def _read_root(self, key):
        """Read the root, opening the sealed layer when present."""
        if decoded_zip_size(self.zip) > max_decoded_bytes.get():
            raise size_refusal("decoded export bytes")
        self.infos = {}
        for info in self.zip.infolist():
            self._member_rules(info)
        if "envelope.json" in self.infos:
            try:
                from . import sealed
            except ImportError:
                raise Unreadable(
                    "a sealed export: install awere-verify[sealed] to read it"
                ) from None
            self.sealed = sealed.Sealed(self, key)  # raises Unreadable without the key
        if not self.has(ROOT):
            raise Unreadable(f"no {ROOT}: not a run or experiment export")
        try:
            self.root = canonical.decode(self.read(ROOT))
        except (canonical.DecodeError, KeyError, zipfile.BadZipFile) as e:
            raise Unreadable(f"{ROOT} unreadable: {e}") from None
        if type(self.root) is not dict or self.root.get("format") != "awere.run-export":
            raise Unreadable(f"{ROOT} is not an awere.run-export document")
        if "version" not in self.root:
            raise Unreadable(f"{ROOT}: missing version of awere.run-export")
        self.version = self.root["version"]
        if type(self.version) is not int or self.version != 1:
            raise Unreadable(records.unsupported("awere.run-export", self.version, "1"))

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        try:
            if self.objects is not None:
                self.objects.close()
        finally:
            self.zip.close()

    def _member_rules(self, info):
        """Record the common ZIP checks and name uniqueness."""
        name = info.filename
        if name in self.infos:
            self.fail("container", f"member {name!r} repeats")
        if problem := next(member_problems(self.zip, info), None):
            raise Unreadable(problem)
        self.infos[name] = info

    def stored(self, name):
        """The member that holds a logical member: an object of a sealed export is
        stored under its HMAC name.
        """
        return self.sealed.stored(name) if self.sealed else name

    def has(self, name):
        """Whether the export holds a logical member."""
        return self.stored(name) in self.infos

    @contextmanager
    def open(self, name):
        """Open plaintext bytes, authenticating sealed chunks as they are read."""
        info = self.infos[self.stored(name)]
        with self.zip.open(info) as handle:
            if self.sealed:
                with self.sealed.reader(name, handle, info.file_size) as plaintext:
                    yield plaintext
            else:
                yield handle

    def read(self, name):
        """Read a bounded structural document, never a journal or opaque object."""
        try:
            with self.open(name) as stream:
                data = stream.read(DOCUMENT_MAX + 1)
            if len(data) > DOCUMENT_MAX:
                raise TooLarge(f"export_too_large: {name} exceeds {DOCUMENT_MAX} bytes")
            return data
        except ZIP_ERRORS as error:
            self.fail("container", f"member {name} cannot be read: {error}", name)
            return b""

    def hash_member(self, name, digest, size, *, count=None, check="container"):
        """Hash a member in bounded chunks, optionally counting its newlines."""
        if not self.has(name):
            return self.fail(check, f"member {name} is missing")
        try:
            with self.open(name) as stream:
                total, actual, lines = hash_prefix(
                    stream, size + 1, count_lines=count is not None
                )
        except ZIP_ERRORS as error:
            return self.fail(
                "container", f"member {name} cannot be read: {error}", name
            )
        if total != size or actual != digest:
            self.fail(check, f"member {name}: size or digest differs")
        if count is not None and count != lines:
            self.fail(check, f"member {name}: count {count}, lines {lines}")

    def stream_matches(self, p, segments, released, full):
        """Hash the journaled ranges in one pass. Closure checks the entire object."""
        response = observations.mapping(p["response"])
        body = observations.mapping(response.get("body"))
        count = p["bytes"]["response"]
        offsets = [part["offset"] for part in segments]
        if not segments or count < released:
            return False
        if count > released and p["outcome"] == "ok":
            offsets.append(released)
        elif count > released and p["outcome"] != "not_delivered":
            return False
        head = {key: response.get(key) for key in ("status", "headers")}
        if not canonical.same(head, segments[0].get("response")) or not canonical.same(
            offsets, response.get("segments")
        ):
            return False
        if not full and body.keys() == {"awere.digest"}:
            digest = body["awere.digest"]
            return not records.check(records.DIGEST, digest) and (
                len(segments) != 1
                or count != released
                or segments[0]["digest"] == digest
            )
        if body.get("size") != count or records.check(records.DIRECT_OBJECT, body):
            return False
        try:
            with self.open("objects/sha256-" + body["digest"][7:]) as stream:
                for part in segments:
                    size, digest, _ = hash_prefix(stream, part["size"])
                    if size != part["size"] or digest != part["digest"]:
                        return False
        except ZIP_ERRORS:
            return False
        return True

    def jsonl(self, name, check="container", *, limit=None):
        """Yield one bounded canonical line at a time."""
        limit = LINE_MAX if limit is None else limit
        try:
            with self.open(name) as stream:
                number = 0
                while data := stream.readline(limit + 1):
                    number += 1
                    if len(data) > limit or not data.endswith(b"\n"):
                        why = (
                            "line exceeds the byte limit"
                            if len(data) > limit
                            else "last line has no newline"
                        )
                        self.fail(check, f"{name} line {number}: {why}", name)
                        yield None
                        return
                    try:
                        value = canonical.decode_canonical(data[:-1])
                        if type(value) is not dict:
                            raise canonical.DecodeError("not a JSON object")
                    except canonical.DecodeError as error:
                        self.fail(check, f"{name} line {number}: {error}", name)
                        value = None
                    yield value
        except ZIP_ERRORS as error:
            self.fail("container", f"member {name} cannot be read: {error}", name)
            yield None

    def segments(self, doc, prefix, form):
        """Stream the rows of a segmented manifest (S7A 7A.1)."""
        if records.check(SEGMENTS, doc):
            return
        segment_rows = doc["segments"]
        for number, segment in enumerate(segment_rows, 1):
            path = segment["path"]
            if (
                path != f"{prefix}/{number:06}.jsonl"
                or segment["count"] > SEGMENT_MAX
                or (number < len(segment_rows) and segment["count"] != SEGMENT_MAX)
            ):
                self.fail("container", f"segment {path}: wrong path or count")
            self.listed.add(path)
            self.hash_member(
                path, segment["digest"], segment["size"], count=segment["count"]
            )
            if not self.has(path):
                continue
            for line_number, row in enumerate(self.jsonl(path), 1):
                if line_number > segment["count"]:
                    break
                if row is not None and (errors := records.check(form, row)):
                    self.fail(
                        "container",
                        f"{path} line {line_number}: invalid at {errors[0] or '/'}",
                    )
                elif row is not None:
                    yield row
        if sum(segment["count"] for segment in segment_rows) != doc["count"]:
            self.fail(
                "container",
                f"{prefix}: count {doc['count']} is not the sum of its segments",
            )

    def _ordered(self, rows, key, what):
        """Ascending without repeats (S7A 7A.2 manifest row rules)."""
        keys = [key(row) for row in rows]
        if any(earlier >= later for earlier, later in zip(keys, keys[1:])):
            self.fail("container", f"{what} are not in ascending order without repeats")

    # -- container
    # -----------------------------------------------------------------------
    def container(self, expect_root=None):
        """The check `container` (S7A 7A.1, 7A.2 and 7A.6)."""
        root_bytes = self.read(ROOT)
        if canonical.encode(self.root) != root_bytes:
            self.fail("container", f"{ROOT} is not canonical awere-json-1")
        if errors := records.check(ROOT_FORM, self.root):
            return self.fail("container", f"{ROOT}: invalid at {errors[0]}")
        content = self.content = self.root["content"]
        if self.sealed:
            self.sealed.check(self)
        root = canonical.digest(content)
        if root != self.root["content_root"]:
            self.fail(
                "container",
                f"content_root recorded {self.root['content_root']}, recomputed {root}",
            )
        if expect_root is not None and expect_root != root:
            self.fail("container", f"content_root {root}, expected {expect_root}")
        run = content["run"]
        self.run_id = run["run_id"]
        entries = list(self.segments(run["entries"], "run/manifest/entries", ENTRY))
        self.streams = list(
            self.segments(
                run["journal_streams"], "run/manifest/journal-streams", STREAM
            )
        )
        self.run_locks = list(
            self.segments(run["run_locks"], "run/manifest/run-locks", RUN_LOCK)
        )
        self.objects = ObjectIndex(bool(self.sealed))
        self.docs = Documents(self.objects)
        prior = ""
        for row in self.segments(content["objects"], "manifest/objects", OBJECT):
            if row["digest"] <= prior:
                self.fail(
                    "container",
                    "object rows are not in ascending order without repeats",
                    "objects",
                )
            self.objects.insert(row)
            self.listed.add(row["path"])
            prior = row["digest"]
        self._entries(entries)
        self._streams()
        self._ordered(self.run_locks, lambda x: x["content_digest"], "run locks")
        for row in self.run_locks:
            object_row = row["object"]
            if (
                object_row["media_type"] != LOCK_TYPE
                or object_row["digest"] != row["content_digest"]
            ):
                self.fail(
                    "container",
                    f"run lock {row['content_digest']}: object {object_row['digest']} "
                    f"{object_row['media_type']}",
                )
        self._metadata()
        self._schemas(content["schemas"])
        if content.get("views") is not None:
            self._views(self.segments(content["views"], "manifest/views", VIEW))
        for name in sorted(
            set(self.infos) - {self.stored(n) for n in self.listed} - {"envelope.json"}
        ):
            self.fail("container", f"member {name} is not listed by the root")

    def _entries(self, entries):
        """Entry rows: path order, one per `run/` member, digest, size, lines
        (S7A 7A.2)."""
        self._ordered(entries, lambda x: x["path"], "entries")
        self.entry = {entry["path"]: entry for entry in entries}
        for name in sorted(self.infos.keys() - self.entry.keys()):
            if name.startswith("run/") and not name.startswith("run/manifest/"):
                self.fail("container", f"member {name} has no entry")
        for entry in entries:
            ok = (entry["path"] == "run/metadata.jsonl") == (
                entry["kind"] == "metadata"
            )
            if not ok or not re.fullmatch(
                r"run/(metadata|journals/[0-9]{6})\.jsonl", entry["path"]
            ):
                self.fail("container", f"entry {entry['path']}: kind {entry['kind']}")
            self.listed.add(entry["path"])
            self.hash_member(
                entry["path"],
                entry["digest"],
                entry["size"],
                count=entry["record_count"],
            )

    def _streams(self):
        """JournalStream rows: stream id order, numbered paths (S7A 7A.2)."""
        self._ordered(self.streams, lambda x: x["stream_id"], "journal streams")
        for i, row in enumerate(self.streams, 1):
            entry = self.entry.get(row["path"])
            if (
                row["path"] != f"run/journals/{i:06}.jsonl"
                or entry is None
                or entry["kind"] != "journal_record"
            ):
                self.fail(
                    "container",
                    f"journal stream {row['stream_id']}: path {row['path']}",
                )
            elif entry["record_count"] != row["record_count"]:
                self.fail(
                    "container",
                    f"journal stream {row['stream_id']}: record_count differs from its "
                    "entry",
                )
        journals = {
            path
            for path, entry in self.entry.items()
            if entry["kind"] == "journal_record"
        }
        if journals != {row["path"] for row in self.streams}:
            self.fail("container", "journal entries and journal streams differ")

    def _metadata(self):
        """MetadataLine rows: order, payload digests, the run and its attempts
        (S7A 7A.2)."""
        entry = self.entry.get("run/metadata.jsonl")
        if entry is None or not self.has(entry["path"]):
            return self.fail("container", "no run/metadata.jsonl entry and member")
        prior = None
        for i, line in enumerate(self.jsonl(entry["path"]), 1):
            where = f"run/metadata.jsonl line {i}"
            if line is None:
                continue
            if errors := records.check(META, line):
                self.fail("container", f"{where}: invalid at {errors[0]}")
                continue
            key = line["kind"], line["identity"]
            if prior is not None and key <= prior:
                self.fail(
                    "container", "metadata lines are not ordered by kind, then identity"
                )
            prior = key
            if type(line["record_version"]) is not int or line["record_version"] != 1:
                format_id = f"awere.{line['kind']}-metadata"
                self.fail(
                    "container",
                    f"{where}: {records.unsupported(format_id, line['record_version'], '1')}",
                )
            if canonical.digest(line["payload"]) != line["payload_digest"]:
                self.fail("container", f"{where}: payload_digest differs")
            ident = line["identity"]
            if line["kind"] == "run" and ident == self.run_id and self.run_line is None:
                self.run_line = line
            elif line["kind"] == "attempt" and (
                m := re.fullmatch(r"(.*):attempt-([1-9][0-9]*)", ident)
            ):
                if m[1] != self.run_id or int(m[2]) in self.attempts:
                    self.fail(
                        "container",
                        f"{where}: attempt {ident} of another run or repeated",
                    )
                self.attempts[int(m[2])] = line
            else:
                self.fail(
                    "container",
                    f"{where}: {line['kind']} record {ident!r} does not belong to "
                    f"{self.run_id}",
                )
        if self.run_line is None or sorted(self.attempts) != list(
            range(1, len(self.attempts) + 1)
        ):
            self.fail(
                "container",
                "metadata: one run record and attempts 1..N needed, got "
                f"{sorted(self.attempts)}",
            )
        run = self.run_line["payload"] if self.run_line else {}
        lock = run.get("lock") if type(run) is dict else None
        if (
            type(lock) is not dict
            or lock.get("digest") != self.content["run"]["lock_digest"]
        ):
            self.fail(
                "container",
                "run.lock_digest is not the digest of the run record's lock",
            )
        if type(run) is not dict or not canonical.same(
            run.get("origin"), self.content["run"]["origin"]
        ):
            self.fail("container", "run.origin differs from the run record's origin")

    def lock(self, digest):
        """The validated lock projection, or None after an invalid lock."""
        if digest not in self.locks:
            try:
                doc = self.object_document(digest)
                names = doc.get("schemas") if type(doc) is dict else None
                for key in names if type(names) is dict else ():
                    if not re.fullmatch(SCHEMA_ID, key.rpartition("@")[0]):
                        self.fail("container", f"locks name {key!r}: not a schema id")
                self.locks[digest] = read_lock(doc, f"lock {digest}")
            except Invalid as error:
                self.fail("objects", str(error), digest)
                self.locks[digest] = None
        return self.locks[digest]

    def _schemas(self, rows):
        """The schema members against the locks' digests (S7A 7A.2)."""
        expected = {}
        got = {row["path"]: row["digest"] for row in rows}
        for row in self.run_locks:
            digest = row["content_digest"]
            lock = self.lock(digest)
            if lock is None:
                continue
            want = dict(
                instances=sorted(lock["instances"]),
                dynamic_groups=sorted(g["id"] for g in lock["dynamic_instances"]),
                recording={"messages": lock["recording"]["messages"]},
            )
            if any(not canonical.same(row[k], v) for k, v in want.items()):
                self.fail(
                    "objects", f"run lock row {digest} differs from the lock document"
                )
            for key, d in lock["schemas"].items():
                schema_id, _, schema_version = key.rpartition("@")
                if key in schema_catalog():
                    if d != schema_catalog()[key]:
                        self.fail(
                            "container", f"built-in schema {key} has a different digest"
                        )
                else:
                    path = f"schemas/{schema_id}/{schema_version}.json"
                    if unknown_builtin(key):
                        self.unknown_schemas.add(key)
                        if path not in got:
                            continue
                    if expected.setdefault(path, d) != d:
                        self.fail("container", f"locks name {key} with two digests")
        if got != expected:
            self.fail(
                "container",
                f"schemas {sorted(got)} differ from the locks' {sorted(expected)}",
            )
        for row in rows:
            path = row["path"]
            self.listed.add(path)
            if not self.has(path):
                self.fail("container", f"schema: member {path} is missing")
                continue
            data = self.read(path)
            if (
                len(data) != row["size"]
                or canonical.digest_bytes(data) != row["digest"]
            ):
                self.fail("container", f"schema: member {path} size or digest differs")
                continue
            try:
                check_carried_schema(decode(data, path), path)
            except Invalid as error:
                self.fail("container", str(error))

    def _views(self, rows):
        """The optional view inventory (S7A 7A.2 Views)."""
        prior = None
        for view in rows:
            attempt, instance, path = view["attempt"], view["instance"], view["path"]
            key = attempt, instance
            if prior is not None and key <= prior:
                self.fail(
                    "container", "view rows are not in ascending order without repeats"
                )
            prior = key
            number = attempt.rpartition(":attempt-")[2]
            if (
                attempt != f"{self.run_id}:attempt-{number}"
                or path != f"views/attempt-{number}/{instance}.jsonl"
            ):
                self.fail(
                    "container", f"view {path}: path differs from attempt and instance"
                )
            self.listed.add(path)
            self.hash_member(path, view["digest"], view["size"], count=view["lines"])
            if not self.has(path):
                continue
            formats = set()
            bad = False
            count = 0
            for count, line in enumerate(self.jsonl(path, limit=VIEW_MAX), 1):
                if records.check(VIEW_LINE, line) or not valid_view_sequence(line):
                    bad = True
                    continue
                formats.add(line["format"])
            if count != view["lines"] or sorted(formats) != view["formats"] or bad:
                self.fail(
                    "container",
                    f"view {path}: lines, formats or line shape differ from its row",
                )

    # -- chain
    # ---------------------------------------------------------------------------
    def chain(self):
        """The check `chain`: one stream per attempt (S7 7.4.4, S7B 7B.2)."""
        attempts = {}
        for number, line in self.attempts.items():
            if type(line["payload"]) is dict:
                attempts[f"journal:{self.run_id}:attempt-{number}"] = (
                    number,
                    line["payload"],
                )
        rows = {row["stream_id"]: row for row in self.streams}
        for stream_id in sorted(set(rows) - set(attempts)):
            self.fail(
                "chain", f"stream {stream_id} belongs to no attempt record", stream_id
            )
        for stream_id, (number, attempt) in sorted(attempts.items()):
            if stream_id not in rows and attempt.get("state") not in (
                "starting",
                "interrupted",
            ):
                self.fail(
                    "chain",
                    f"attempt {number} has no journal stream {stream_id}",
                    stream_id,
                )
            elif stream_id in rows:
                self._stream(rows[stream_id], number, attempt)

    def _stream(self, row, number, attempt):
        """Sequences, payload digests, the chain head and the first record
        (S7 7.5.1)."""
        stream_id, name = row["stream_id"], row["path"]
        if not self.has(name):
            return self.fail(
                "chain", f"{stream_id}: journal member {name} missing", stream_id
            )
        journal = self.journals[stream_id] = Journal(self, name)
        head = chain_start(stream_id)
        sequence, first = 0, None
        for sequence, line in enumerate(journal, 1):
            where = f"{stream_id} sequence {sequence}"
            if line is None or records.check(JOURNAL_LINE, line):
                return self.fail("chain", f"{where}: not a journal line", stream_id)
            if line["stream_id"] != stream_id or line["sequence"] != sequence:
                return self.fail(
                    "chain",
                    f"{where}: line names {line['stream_id']} {line['sequence']}",
                    stream_id,
                )
            if (recomputed := canonical.digest(line["payload"])) != line[
                "payload_digest"
            ]:
                return self.fail(
                    "chain",
                    f"{where}: payload_digest {line['payload_digest']}, recomputed "
                    f"{recomputed}",
                    stream_id,
                )
            if sequence == 1:
                first = line
            keys = (
                "stream_id",
                "sequence",
                "record_type",
                "record_version",
                "payload_digest",
            )
            head = chain_link(head, {k: line[k] for k in keys})
        if head != row["journal_digest"] or sequence != row["record_count"]:
            return self.fail(
                "chain",
                f"{stream_id}: journal_digest {row['journal_digest']}, recomputed "
                f"{head}",
                stream_id,
            )
        lock = attempt.get("lock")
        want = dict(
            run_id=self.run_id,
            attempt=f"{self.run_id}:attempt-{number}",
            start=attempt.get("start"),
        )
        if (
            first is None
            or first["record_type"] != "run.attempt_started"
            or type(first["payload"]) is not dict
        ):
            return self.fail(
                "chain",
                f"{stream_id}: does not start with run.attempt_started",
                stream_id,
            )
        want["lock_digest"] = lock.get("digest") if type(lock) is dict else None
        if any(not canonical.same(first["payload"].get(k), v) for k, v in want.items()):
            self.fail(
                "chain",
                f"{stream_id}: run.attempt_started does not repeat the attempt's "
                "start, run, attempt, lock",
                stream_id,
            )

    # -- objects
    # -------------------------------------------------------------------------
    def objects_check(self):
        """The check `objects`: embedded objects and those checks read."""
        for row in self.objects.values():
            digest = row["digest"]
            if row["path"] != "objects/sha256-" + digest[7:]:
                self.fail("objects", f"object {digest}: path {row['path']}")
            elif row["size"] > OBJECT_MAX:
                raise TooLarge(
                    f"export_too_large: object {digest} exceeds {OBJECT_MAX} bytes"
                )
            else:
                self.hash_member(row["path"], digest, row["size"], check="objects")
        closure = self.closure = Closure(self)
        used = {}
        for line in (self.run_line, *self.attempts.values()):
            if line is None:
                continue
            payload = line["payload"]
            try:
                closure.fields(payload, METADATA[line["kind"]])
                ref = payload["lock"]
                prior = used.setdefault(ref["digest"], ref)
                if not canonical.same(prior, ref):
                    self.fail(
                        "objects", "metadata cites a lock with conflicting references"
                    )
            except (Invalid, KeyError, TypeError) as error:
                self.fail("objects", f"{line['identity']}: {error}", line["identity"])
        listed = {row["content_digest"]: row["object"] for row in self.run_locks}
        if not canonical.same(used, listed):
            self.fail("objects", "run locks differ from the locks the records cite")
        for stream, journal in self.journals.items():
            for line in journal:
                if line is None:
                    continue
                try:
                    closure.journal(line["record_type"], line["payload"])
                except Invalid as error:
                    self.fail(
                        "objects",
                        f"{stream} sequence {line['sequence']}: {error}",
                        stream,
                    )
        closure.compare()

    def object_document(self, digest):
        """Read a bounded, canonical structural object."""
        row = self.objects.get(digest)
        if row is None or not self.has(row["path"]):
            raise Invalid(f"object {digest} is not embedded")
        try:
            return canonical.decode_canonical(self.read(row["path"]))
        except canonical.DecodeError as error:
            raise Invalid(f"object {digest}: {error}") from None

    # -- records
    # -------------------------------------------------------------------------
    def records_check(self):
        """Every payload decodes strictly: metadata, journals and the documents
        ``objects`` read.
        """
        self._protection()
        for what, form, value in self._documents():
            try:
                form_check(form, value, what)
            except Invalid as error:
                self.fail("records", str(error))
        locks = [
            x["payload"].get("lock")
            for x in (self.run_line, self.attempts.get(1))
            if x and type(x["payload"]) is dict
        ]
        if len(locks) == 2 and not canonical.same(*locks):
            self.fail("records", "the run record's lock is not the lock of attempt 1")
        for number, line in sorted(self.attempts.items()):
            attempt = line["payload"]
            stream_id = f"journal:{self.run_id}:attempt-{number}"
            want = dict(run_id=self.run_id, number=number, journal_stream_id=stream_id)
            if type(attempt) is dict and not all(
                canonical.same(attempt.get(k), v) for k, v in want.items()
            ):
                self.fail(
                    "records",
                    f"attempt record {number}: run_id, number or journal_stream_id is "
                    f"not {want}",
                )
        for stream_id, lines in sorted(self.journals.items()):
            for line in lines:
                if records.check(JOURNAL_LINE, line):
                    self.malformed.add(stream_id)
                    break  # chain has reported the line
                kind, version, payload = (
                    line["record_type"],
                    line["record_version"],
                    line["payload"],
                )
                sequence = line["sequence"]
                where = f"{stream_id} sequence {sequence} {kind} {version}"
                errors = records.record(kind, version, payload)
                if errors:
                    detail = f"invalid at {errors[0]}"
                    if errors[0] == "/record_version":
                        detail = records.unsupported(
                            "awere." + kind.replace("_", "-"), version, "1"
                        )
                    self.fail("records", f"{where}: {detail}", stream_id)
                    self.malformed.add(stream_id)
                    break
                if kind == "run.checkpoint_published":
                    attempt = stream_id.removeprefix("journal:")
                    number = int(attempt.rpartition(":attempt-")[2])
                    digest = payload["content_digest"]
                    self.publications[digest] = min(
                        self.publications.get(digest, number), number
                    )
                    self._publication(payload, attempt, sequence, where)

        observations.check_records(self, self.fail)

    def _documents(self):
        """The documents the `records` check decodes (S7B 7B.7-7B.9)."""
        if self.run_line:
            yield "run record", records.RUN_RECORD, self.run_line["payload"]
        for number, line in sorted(self.attempts.items()):
            yield f"attempt record {number}", records.ATTEMPT_RECORD, line["payload"]
        for digest, doc in self.docs.items():
            checkpoint = type(doc) is dict and doc.get("format") == "awere.checkpoint"
            yield (
                f"object {digest}",
                records.CHECKPOINT if checkpoint else records.FRAMEWORK_STATE,
                doc,
            )

    def _publication(self, publication, attempt, sequence, where):
        """S7B 7B.9.1: a publication repeats the document it owns."""
        doc = self.docs.get(publication["checkpoint"]["digest"])
        if type(doc) is not dict or doc.get("format") != "awere.checkpoint":
            return
        journal = observations.mapping(doc.get("journal"))
        keys = ("name", "kind", "cut", "state_digest")
        same = (
            all(canonical.same(doc.get(k), publication[k]) for k in keys)
            and publication["content_digest"] == publication["checkpoint"]["digest"]
            and [row["execution"] for row in doc["excluded"]] == publication["excluded"]
        )
        if (
            not same
            or journal.get("attempt") != attempt
            or type(journal.get("sequence")) is not int
            or not 0 <= journal["sequence"] < sequence
            or doc.get("attempt_id") != attempt
            or doc.get("run_id") != self.run_id
        ):
            self.fail(
                "records",
                f"{where}: does not repeat its checkpoint document's "
                f"{', '.join(keys)}, run and attempt",
            )

    def _protection(self):
        """S7A 7A.6: derive protection and tags from the run and its journals."""
        run = (
            self.run_line["payload"]
            if self.run_line and type(self.run_line["payload"]) is dict
            else {}
        )
        recorded = run.get("protect_data")
        content = self.content
        if type(recorded) is not bool or content["protect_data"] is not (
            recorded or content["project_protect_data"]
        ):
            self.fail(
                "container", "protect_data differs from the run record and project"
            )
        host_log = any(
            line
            and line.get("record_type") == "run.failed"
            and type(line.get("payload")) is dict
            and line["payload"].get("log") is not None
            for journal in self.journals.values()
            for line in journal
        )
        if problem := protection_problem(
            content, self.sealed is not None, host_log=host_log
        ):
            self.fail("container", problem)


class Journal:
    """A journal that the stages read in turn. Its lines are decoded once and kept while
    the journals kept hold at most JOURNALS_KEPT bytes; a larger one is decoded for each
    stage, so that memory does not grow with it."""

    def __init__(self, export, name):
        self.export, self.name, self.lines = export, name, None
        size = export.infos[export.stored(name)].file_size
        if export.kept + size <= JOURNALS_KEPT:
            export.kept += size
            self.lines, self.stream = [], export.jsonl(name, "chain")

    def __iter__(self):
        if self.lines is None:
            yield from self.export.jsonl(self.name, "chain")
            return
        for index in itertools.count():
            if index == len(self.lines):
                if (line := next(self.stream, END)) is END:
                    return
                self.lines.append(line)
            yield self.lines[index]


def valid_view_sequence(line):
    """The closing gap line uses sequence zero and may have no commit stamp."""
    return (line["commit"] > 0 and line["sequence"] > 0) or (
        line["sequence"] == 0
        and not line["sync"]
        and "gap" in line
        and line["data"] is None
    )


def protection_problem(content, sealed, *, host_log=False):
    """S7A 7A.6: derive tags and upload permission from the export evidence."""
    protection = content["protection"]
    if (protection["encryption"] is not None) != sealed:
        return "protection.encryption must name encryption exactly when sealed"
    cause = (
        "protected data"
        if content["protect_data"]
        else "host log"
        if host_log
        else None
    )
    permit_hub = protection["public_hub_upload"] == "permitted"
    tags = []
    if cause and permit_hub:
        tags.append(f"{cause}, public-hub upload permitted")
    if cause and not sealed:
        tags.append(f"{cause}, unprotected export")
    if content["tags"] != tags:
        return f"protection tags {content['tags']} differ from the derived {tags}"
    if cause is None and not permit_hub:
        return "ordinary exports require public_hub_upload permitted"
    return None
