"""One capture of a component's state, and the reading of it back.

A `CaptureSession` turns the author state, the delayed steps and the tasks into the
entries of one snapshot (S5 5.7.4): it owns the layout of the author state, the placement
of its payloads, the inline budget and the memos of that capture. What one capture leaves
for the next is a `CaptureMemory`; `snapshot()` of the test driver runs a session on an
empty memory and a backend of its own, so the engine's stay as they are.
"""

from __future__ import annotations

import copy
import dataclasses
import hashlib
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, cast

from awere_sdk._blobs import (
    GroupMemo,
    Placer,
    Roots,
    Snapshot,
    TreeItem,
    scan_directory,
    scan_file,
    tree_documents,
)
from awere_sdk._errors import AuthorError
from awere_sdk._plan import Step
from awere_sdk._protocol.objects import HostObjects
from awere_sdk._state import (
    PLAIN_KINDS,
    Encoder,
    Payload,
    Rec,
    decode,
    in_order,
)
from awere_sdk._state import token as pointer_token
from awere_sdk._tasks import Tasks
from awere_sdk._values import Object, split_objects
from awere_sdk._versions import check_version
from awere_sdk._wire import host_protocol_1 as wire
from awere_sdk.canonical import JsonValue, canonical_bytes, parse_json_bytes

INLINE_ENTRY_BYTES = 1 << 20
"""A snapshot entry above this size (canonical JSON) is a binary entry, held as an object."""
STATE_MEDIA_TYPE = "application/json"
SMALL_ATTRIBUTE_BYTES = 64 << 10
"""A field of the author state above this size (canonical JSON) is an entry of its own."""
SPLIT_KEYS = 2048
"""A map field with at least this many keys is split into entries by key."""
BUCKET_KEYS = 1024
"""The keys per entry a split map aims at (a power-of-two number of entries, at most 256)."""
MAX_BUCKETS = 256
MAX_ENTRIES = 20_000
"""The most entries one capture may have: each is about 200 bytes of the `captured`
message, which has to fit one frame (16 MiB locally)."""
INLINE_PART_BYTES = 16 << 10
"""A part of the author state above this size is a binary entry: the framework decodes a JSON entry
value several times, a binary entry is only an object reference."""
INLINE_PARTS_BYTES = 4 << 20
"""The parts of the author state that one capture sends as JSON together: the answer is one frame
(16 MiB locally), so the parts beyond this are binary entries."""
SDK_STATE_FORMAT = "awere.sdk-state"
SDK_STATE_VERSION = 1
"""The SDK's state format (`docs/reference/sdk-state.md`) keeps exact
author-state types and object bytes outside JSON. Every part is ``{"records",
"value"}``: the plain value and records describing its special positions (tuple, set,
frozenset, bytes, bytearray, sdk.Object, sdk.FileState, sdk.DirectoryState and
dataclass instances), with each JSON pointer and kind. Object bytes are named snapshot
entries or members of grouped entries. Delayed outputs retain their objects in the
same form, without base64. The snapshot captures `self.state` and the open tasks
of coroutine handlers with their logs and the serial queue. Each open task records
the configurations it ran under (`config`, `switches`), kept once in `tasks.configs`.
Log effects record their `parts`. This SDK reads version 1 only."""


class NotThisSdk(Exception):
    """The snapshot is not one that this SDK captured."""


def _payload_key(scope: str, pointer: str, path: str | None = None) -> bytes:
    """Frame each UTF-8 field separately (docs/reference/sdk-state.md, Records).

    Map keys and paths may contain any delimiter.
    """
    fields = (scope, pointer) if path is None else (scope, pointer, path)
    tag = b"P" if path is None else b"D"
    return tag + b"".join(
        len(data).to_bytes(8, "big") + data
        for data in (field.encode() for field in fields)
    )


def _position(scope: str, record: Rec) -> str:
    """Where a record is in the state, for messages: ``state field 'x' at /a/0``."""
    if scope.startswith("a:"):
        where = f"state field {scope[2:]!r}"
    elif scope == "v":
        where = "the state"
    else:
        where = "a delayed output"
    return f"{where} at {record.pointer}" if record.pointer else where


def author_fields(state: object) -> dict[str, Any] | None:
    """The fields of an author state that is a dataclass; a capture splits it by
    field. None for any other state, which is one entry."""
    if (
        dataclasses.is_dataclass(state)
        and not isinstance(state, type)
        and not isinstance(state, Object)
    ):
        return {f.name: getattr(state, f.name) for f in dataclasses.fields(state)}
    return None


def _plain(value: object, what: str = "the component's snapshot") -> bytes:
    """The canonical bytes of author state, or the author's error."""
    try:
        return canonical_bytes(value)
    except (TypeError, ValueError) as error:
        raise AuthorError(
            f"{what} is not plain data ({error}); keep only "
            "values of the state format in the state"
        ) from None


def _part_value(
    plain: object, records: Sequence[Rec], prefix: str = ""
) -> dict[str, object]:
    """What an entry of the author state holds: the plain value and its records."""
    return {"records": [r.document(prefix) for r in records], "value": plain}


def _finish_output(output: dict[str, Any]) -> dict[str, Any]:
    finished = {k: v for k, v in output.items() if k != "records"}
    finished["objects"] = [r.document() for r in output["records"]]
    return finished


@dataclass
class CaptureMemory:
    """What the last capture leaves for the next: its baseline of `unchanged` parts
    and the binary entries the framework may still fetch."""

    parts: dict[str, tuple[str, wire.SnapshotEntryBinary]] = field(default_factory=dict)
    """The large texts of the last capture by entry key, with their binary entries."""
    digests: dict[int, tuple[object, str]] = field(default_factory=dict)
    """The digests of the `bytes` and `sdk.Object`s of the last capture, by identity:
    a held value that is the same instance is not hashed again."""
    groups: GroupMemo = field(default_factory=GroupMemo)
    snapshot_objects: list[set[str]] = field(default_factory=list)
    """The digests of the binary entries of the last captures, newest last."""


class CaptureSession:
    """One capture: it reads `memory`, and updates it when it succeeds. `output_objects`
    are the digests that the current call holds as outputs, never freed here."""

    def __init__(
        self,
        memory: CaptureMemory,
        objects: HostObjects | None,
        *,
        roots: Roots,
        credentials: Mapping[str, str],
        output_objects: set[str],
    ) -> None:
        self.memory = memory
        self.objects = objects
        self.roots = roots
        self.credentials = credentials
        self.output_objects = output_objects
        self.digests_seen: dict[int, tuple[object, str]] = {}
        self.inline_left = INLINE_PARTS_BYTES
        self.binary_digests: set[str] = set()

    def capture(
        self,
        state: object,
        fields: dict[str, Any] | None,
        document: dict[str, Any],
        steps: Mapping[str, Step],
        tasks: Tasks,
    ) -> dict[str, wire.SnapshotEntry]:
        """The entries of a capture. `state` is the author state and `fields` its
        fields when it is split (`author_fields`); `document` is the SDK state, which
        gets the members that the capture places.

        The author state is several entries (S5 5.7.4): when it is a dataclass, its
        small fields are the entry `author`, each large one is an entry of its own and
        a map with many keys is split by key; the document in the entry `sdk` names
        them. The bytes that the state holds outside JSON (objects, bytes, files) are
        entries of their own or are packed into a few group entries (`_blobs`). A part
        that did not change since the baseline is sent as `unchanged`, so it is neither
        transferred nor stored again.
        """
        encoder = Encoder(self.digest_of)
        encoded: dict[str, tuple[object, list[Rec]]] | None = None
        whole: tuple[object, list[Rec]] | None = None
        keyed: list[tuple[str, Rec]] = []
        if fields is not None:
            encoded = {
                name: encoder.encode(value, f"state field {name!r}")
                for name, value in fields.items()
            }
            for name, (_, records) in encoded.items():
                keyed.extend((f"a:{name}", record) for record in records)
        else:
            whole = encoder.encode(state, "the state")
            keyed.extend(("v", record) for record in whole[1])
        step_parts, step_records = self._encode_steps(steps)
        keyed.extend(step_records)
        task_parts = tasks.document(encoder, keyed)
        entries = self._place(keyed)
        memo: dict[str, tuple[str, wire.SnapshotEntryBinary]] = {}
        if encoded is not None:
            assert fields is not None
            document["author"] = self._capture_fields(fields, encoded, entries, memo)
            document["author"]["class"] = Encoder.class_name(type(state))
        else:
            assert whole is not None
            entries["author"] = self._entry(
                _part_value(*whole), _plain(_part_value(*whole))
            )
            document["author"] = {"layout": "value"}
        document["steps"] = {
            step_id: {**described, "outputs": [_finish_output(o) for o in outputs]}
            for step_id, (described, outputs) in step_parts.items()
        }
        document["tasks"] = tasks.finish(task_parts)
        entries["sdk"] = self._entry(document)
        if len(entries) > MAX_ENTRIES:
            raise AuthorError(
                f"the component's state has {len(entries)} parts, more than the "
                f"{MAX_ENTRIES} that one snapshot can list in a message; keep fewer, "
                "larger values (a map instead of many large fields)"
            )
        self.binary_digests.update(
            e.object.digest
            for e in entries.values()
            if isinstance(e, wire.SnapshotEntryBinary)
        )
        self.memory.parts = memo
        self.memory.digests = self.digests_seen
        self._free_snapshot_objects(self.binary_digests)
        return entries

    def digest_of(self, value: bytes | bytearray | Object) -> str:
        if type(value) is bytearray:
            # Mutable: a memo would have to keep a copy, and could never be reused.
            return "sha256:" + hashlib.sha256(value).hexdigest()
        held = self.memory.digests.get(id(value))
        if held is not None and held[0] is value:
            digest = held[1]
        else:
            data = value.data if isinstance(value, Object) else value
            digest = "sha256:" + hashlib.sha256(data).hexdigest()
        self.digests_seen[id(value)] = (value, digest)
        return digest

    def _encode_steps(
        self, steps: Mapping[str, Step]
    ) -> tuple[
        dict[str, tuple[dict[str, object], list[dict[str, Any]]]],
        list[tuple[str, Rec]],
    ]:
        """The delayed steps: each output's value with its objects as records."""
        described: dict[str, tuple[dict[str, object], list[dict[str, Any]]]] = {}
        keyed: list[tuple[str, Rec]] = []
        for step_id, step in sorted(steps.items()):
            outputs: list[dict[str, Any]] = []
            for index, output in enumerate(step.outputs):
                value, objects = split_objects(
                    output.value, f"the output on {output.port!r}"
                )
                records = []
                for at, item in objects:
                    payload = Payload(
                        size=len(item.data),
                        media_type=item.media_type,
                        digest=self.digest_of(item),
                        data=item.data,
                    )
                    record = Rec(
                        at,
                        "object",
                        payload=payload,
                        extra={"media_type": item.media_type},
                    )
                    records.append(record)
                    keyed.append((f"s:{step_id}:{index}", record))
                document: dict[str, Any] = {
                    "port": output.port,
                    "request_id": output.request_id,
                    "reply_to": output.reply_to,
                    "value": value,
                    "records": records,
                }
                if output.receiver is not None:
                    document["receiver"] = output.receiver
                outputs.append(document)
            end = step.end
            described[step_id] = (
                {
                    "at": step.at,
                    "end": None if end is None else [end.outcome, end.reason],
                },
                outputs,
            )
        return described, keyed

    def _place(self, keyed: Sequence[tuple[str, Rec]]) -> dict[str, wire.SnapshotEntry]:
        """Read the component's files, then give every payload of the capture its
        entry; return the entries of the payloads."""
        payloads: list[Payload] = []
        trees: list[tuple[Rec, list[TreeItem]]] = []
        credentials = [s.encode() for s in self.credentials.values() if s]
        self._locate_files(keyed)
        for scope, record in keyed:
            if record.kind in PLAIN_KINDS:
                continue
            if record.kind in ("file", "directory"):
                assert record.reference is not None
                what = "FileState" if record.kind == "file" else "DirectoryState"
                if record.kind == "file":
                    record.payload = scan_file(record.reference, what, credentials)
                    record.payload.key = _payload_key(scope, record.pointer)
                    record.extra["exec"] = record.payload.executable
                    payloads.append(record.payload)
                else:
                    items = scan_directory(
                        record.reference, self.roots.reserved, credentials
                    )
                    self._refuse_credential_path(
                        [item.below for item in items]
                        + [item.target for item in items if item.target is not None],
                        f"the DirectoryState of {_position(scope, record)}",
                    )
                    for item in items:
                        if item.payload is not None:
                            item.payload.key = _payload_key(
                                scope, record.pointer, item.below
                            )
                            payloads.append(item.payload)
                    trees.append((record, items))
            else:
                assert record.payload is not None
                record.payload.key = _payload_key(scope, record.pointer)
                payloads.append(record.payload)
        if payloads and self.objects is None:
            raise AuthorError(
                "this host serves no objects, so the component's state cannot hold "
                "bytes, an sdk.Object, an sdk.FileState or an sdk.DirectoryState"
            )
        entries: dict[str, wire.SnapshotEntry] = {}
        if payloads:
            assert self.objects is not None
            placer = Placer(self.objects, self.memory.groups)
            entries = placer.place(payloads)
            self.memory.groups = placer.memo
        else:
            self.memory.groups = GroupMemo()
        for record, items in trees:
            record.extra["tree"] = tree_documents(items)
        return entries

    def _locate_files(self, keyed: Sequence[tuple[str, Rec]]) -> None:
        """Record where each `sdk.FileState` and `sdk.DirectoryState` is, below which
        root. A path that holds a granted credential, and two references to one place or
        to places inside one another, are refused: a restore writes each file once,
        and a directory into a new or empty directory, so it could not rebuild them."""
        claimed: dict[tuple[str, str], tuple[str, Rec]] = {}
        for scope, record in keyed:
            if record.kind not in ("file", "directory"):
                continue
            assert record.reference is not None
            what = "FileState" if record.kind == "file" else "DirectoryState"
            directory = self.roots.in_directory(
                record.reference, inward=record.kind == "directory"
            )
            if directory is not None:
                raise AuthorError(
                    f"the {what} of {_position(scope, record)}, {record.reference}, "
                    f"overlaps the snapshot directory {directory}, which the framework "
                    "keeps whole. A restore would write it twice; keep one of the two"
                )
            root, below = self.roots.locate(record.reference, what)
            record.extra.update(root=root, path=below)
            role = _position(scope, record)
            self._refuse_credential_path([below], f"the {what} of {role}")
            first = claimed.get((root, below))
            if first is not None:
                raise AuthorError(
                    f"the state names {record.reference} twice: {first[0]} and {role}. "
                    "A restore writes each file and directory once, so it could not "
                    "rebuild both; keep one reference to it"
                )
            claimed[(root, below)] = (role, record)
        for (root, below), (role, record) in sorted(claimed.items()):
            parts = below.split("/") if below else []
            for depth in range(len(parts)):
                outer = claimed.get((root, "/".join(parts[:depth])))
                if outer is not None:
                    raise AuthorError(
                        f"{role}, {record.reference}, lies inside the DirectoryState "
                        f"{outer[1].reference} of {outer[0]}. A restore writes a "
                        "directory into a new or empty directory, so it could not "
                        "rebuild both; keep only the directory, or move one of them"
                    )

    def _refuse_credential_path(self, paths: Sequence[str], what: str) -> None:
        """A recorded path or file name is persisted: it must hold no granted credential.
        The message does not repeat the path."""
        credentials = [s for s in self.credentials.values() if s]
        for path in paths:
            if any(credential in path for credential in credentials):
                raise AuthorError(
                    f"{what} holds a granted credential in a path that a snapshot records, "
                    "and credentials are never persisted: keep the credential out of file and "
                    "directory names"
                )

    def _capture_fields(
        self,
        author: dict[str, Any],
        encoded: dict[str, tuple[object, list[Rec]]],
        entries: dict[str, wire.SnapshotEntry],
        memo: dict[str, tuple[str, wire.SnapshotEntryBinary]],
    ) -> dict[str, object]:
        """The entries of an author state that is a dataclass, by field; its layout."""
        small: dict[str, Any] = {}
        small_records: list[dict[str, Any]] = []
        parts: dict[str, object] = {}
        layout: dict[str, object] = {"layout": "fields", "parts": parts}
        field_keys: set[str] = set()
        for name, (plain, records) in encoded.items():
            value = author[name]
            what = f"the state field {name!r}"
            key = "author/" + hashlib.sha256(name.encode()).hexdigest()[:16]
            if key in field_keys:
                raise AuthorError(f"duplicate author entry name for {what}")
            field_keys.add(key)
            if (
                type(plain) is dict
                and len(plain) >= SPLIT_KEYS
                and all(type(k) is str for k in plain)
            ):
                count = min(
                    MAX_BUCKETS, 1 << ((len(plain) // BUCKET_KEYS) - 1).bit_length()
                )
                buckets: list[dict[str, Any]] = [{} for _ in range(count)]
                bucket_records: list[list[Rec]] = [[] for _ in range(count)]
                for item_key, item in cast(dict[str, Any], plain).items():
                    buckets[zlib.crc32(item_key.encode()) % count][item_key] = item
                described: dict[str, object] = {"entries": [], "split": True}
                for record in records:
                    if record.pointer == "":
                        # The map's own key order: kept beside its entries.
                        assert record.kind == "order"
                        described["order"] = record.extra["order"]
                        continue
                    first = record.pointer[1:].split("/", 1)[0]
                    item_key = first.replace("~1", "/").replace("~0", "~")
                    bucket_records[zlib.crc32(item_key.encode()) % count].append(record)
                names = cast(list[str], described["entries"])
                for number, bucket in enumerate(buckets):
                    names.append(f"{key}/{number}")
                    doc = _part_value(bucket, bucket_records[number])
                    entries[names[-1]] = self._entry(doc, _plain(doc, what), part=True)
                parts[name] = described
                continue
            reused = self._memoized(key, value)
            if reused is not None:
                entries[key] = reused
                memo[key] = self.memory.parts[key]
                parts[name] = {"entries": [key], "split": False}
                continue
            doc = _part_value(plain, records)
            data = _plain(doc, what)
            if len(data) <= SMALL_ATTRIBUTE_BYTES:
                small[name] = plain
                small_records.extend(
                    r.document("/" + pointer_token(name)) for r in records
                )
                continue
            entry = self._entry(doc, data, part=True)
            entries[key] = entry
            if type(value) is str and isinstance(entry, wire.SnapshotEntryBinary):
                memo[key] = (value, entry)
            parts[name] = {"entries": [key], "split": False}
        entries["author"] = self._entry({"records": small_records, "value": small})
        return layout

    def _memoized(self, key: str, value: object) -> wire.SnapshotEntryBinary | None:
        """The binary entry of a large text that is the one captured last time."""
        held = self.memory.parts.get(key)
        if held is None or type(value) is not str:
            return None
        text, entry = held
        if (text is not value and text != value) or self.objects is None:
            return None
        if not self.objects.holds(entry.object.digest):
            return None
        self.binary_digests.add(entry.object.digest)
        return entry

    def _entry(
        self,
        value: object,
        data: bytes | None = None,
        *,
        part: bool = False,
    ) -> wire.SnapshotEntry:
        """A snapshot entry: JSON, or a binary entry through the object exchange when
        the value is larger than `INLINE_ENTRY_BYTES`, so that a large state does not
        have to fit one frame (S5 5.7.4, 5.10). `data` is the value's canonical
        bytes when the caller already has them. The parts of the author state
        (`part`) are JSON entries only while the capture's parts together stay within
        `INLINE_PARTS_BYTES` and each is small (`INLINE_PART_BYTES`)."""
        if data is None:
            data = canonical_bytes(value)
        if self.objects is None or (
            len(data) <= INLINE_ENTRY_BYTES
            and (not part or len(data) <= min(INLINE_PART_BYTES, self.inline_left))
        ):
            if part:
                self.inline_left -= len(data)
            return wire.SnapshotEntryJson(value=cast(JsonValue, value))
        reference = self.objects.add(data, STATE_MEDIA_TYPE)
        self.binary_digests.add(reference.digest)
        return wire.SnapshotEntryBinary(object=reference)

    def _free_snapshot_objects(self, current: set[str]) -> None:
        """Keep the binary entries of this capture and of the one before (the framework
        holds the baseline); free the older ones, so that repeated captures of a
        large state do not accumulate in memory."""
        if self.objects is None:
            return
        remembered = self.memory.snapshot_objects
        remembered.append(current)
        while len(remembered) > 2:
            for digest in remembered.pop(0):
                if digest not in current and digest not in self.output_objects:
                    if digest not in remembered[0]:
                        self.objects.drop(digest)


def entry_value(
    entry: wire.SnapshotEntry | None, objects: HostObjects | None
) -> JsonValue:
    """The value of an entry that a capture made."""
    if isinstance(entry, wire.SnapshotEntryJson):
        # A copy: decoding builds the state in place, and the entry is the
        # caller's.
        return copy.deepcopy(entry.value)
    if isinstance(entry, wire.SnapshotEntryBinary) and objects is not None:
        reader = objects.open(entry.object)
        if reader is None:
            raise ValueError(f"object {entry.object.digest} is not held by the host")
        try:
            return cast(JsonValue, parse_json_bytes(reader.read(0, entry.object.size)))
        finally:
            reader.close()
    raise NotThisSdk


def read_author_value(
    entries: Mapping[str, wire.SnapshotEntry],
    document: dict[str, Any],
    source: Snapshot,
    objects: HostObjects | None,
) -> object:
    """The author state a capture made, put together from its entries."""
    check_version(document, SDK_STATE_FORMAT, version=SDK_STATE_VERSION)
    # The objects of the delayed steps are decoded later, from the same groups.
    source.expect(
        held
        for step in document["steps"].values()
        for output in step["outputs"]
        for held in output["objects"]
    )
    for task_part in Tasks.parts(document["tasks"]):
        source.types.check_part(task_part["value"], task_part["records"])
        source.expect(task_part["records"])
    layout = document["author"]
    if layout["layout"] not in ("value", "fields"):
        raise ValueError("the layout of the author state is unknown")
    keys = ["author"] + [
        key
        for described in (
            layout["parts"].values() if layout["layout"] == "fields" else ()
        )
        for key in described["entries"]
    ]
    # Every part is read before any is decoded, so that the payloads in memory of
    # all of them are known and each group entry is read once.
    held: dict[str, dict[str, Any]] = {}
    for key in keys:
        if key not in entries:
            raise ValueError(f"the entry {key!r} of the author state is absent")
        value = entry_value(entries[key], objects)
        if not isinstance(value, dict):
            raise ValueError(f"the entry {key!r} is not a state part")
        held[key] = cast(dict[str, Any], value)
        source.types.check_part(value["value"], held[key]["records"])
        source.expect(held[key]["records"])
    if layout["layout"] == "fields":
        main = held["author"]["value"]
        if not isinstance(main, dict):
            raise ValueError("the author fields must be a map")
        source.types.check(layout["class"], main | layout["parts"])

    def part(key: str) -> object:
        found = held.pop(key)
        return decode(found["value"], found["records"], source)

    if layout["layout"] == "value":
        return part("author")
    fields = part("author")
    if not isinstance(fields, dict):
        raise ValueError("the layout of the author state is unknown")
    for name, described in layout["parts"].items():
        values = [part(key) for key in described["entries"]]
        if described["split"]:
            merged: dict[str, Any] = {}
            for bucket in values:
                merged.update(cast(dict[str, Any], bucket))
            order = described.get("order")
            fields[name] = (
                dict(sorted(merged.items()))
                if order is None
                else in_order(merged, order, f"state field {name!r}")
            )
        else:
            (fields[name],) = values
    return source.types.build(layout["class"], fields)
