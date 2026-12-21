"""The one registry of object ownership by role (S7 7.2, 7.4).

Closure is by role, never by shape. Every journal record type, every metadata
kind, every record family of a store table or run export and every owned document
whose content owns further objects declares its role fields here, an empty
declaration included. A role field is a named position of one record or
document, for example an object value of a committed output or the component
snapshot of a checkpoint. Every other value, including inline message values,
metadata, changes and component state, stays exact data even when it has the
shape of an object reference: it is never collected, never resolved and never
keeps an object alive.

Export, verification, derivation, checkpoint publication and garbage collection
select owned objects through these declarations. An object's pages are the
object store's own layer and are never named here.

A role path is a tuple of steps: a key selects one member of an object, `*`
selects each element of an array and `{}` selects each value of an object.
Absent, null or differently shaped positions select nothing.

A journal record type that is not declared is not one AWERE writes: the store
or run export is newer or corrupt, and every reader here refuses it. Every type
the framework writes is declared, which `tests/unit/test_record_roles.py`
checks against the record writers and the format registry.

An owned document is read only validated (`document_reader`): a checkpoint
document or framework state that does not have the declared form is refused,
never read as owning nothing, so garbage collection cannot delete what an
invalid document should have kept.
"""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import cast

from awere.base.canonical import require_canonical_json
from awere.base.pointer import split
from awere.base.versions import check_version, version_error
from awere.schemas.documents import (
    DIRECTORY_TREE_FORMAT,
    REPLAY_LIST_FORMAT,
    TREE_MAX_DEPTH,
    read_document,
    tree_problem,
)
from awere.storage.core.codec import parse_cited_object
from awere.storage.objects.store import OBJECT_SCHEME
from awere.values.common import CitedObjectReference, freeze_portable
from awere.values.storage import ObjectStore, bounded_document

CHECKPOINT_MEDIA_TYPE = "application/vnd.awere.checkpoint+json"
CHECKPOINT_DOCUMENT = "checkpoint"
"""The document kind of a contract 1.0 checkpoint (`awere.attempt.checkpoints`)."""
CHECKPOINT_FORMAT = ("awere.checkpoint", 1)
"""The `format` and `version` of a checkpoint document."""
FRAMEWORK_STATE_MEDIA_TYPE = "application/vnd.awere.framework-state+json"
FRAMEWORK_STATE_DOCUMENT = "framework-state"
"""The document kind of a contract 1.0 framework state (`awere.framework-state`)."""
SNAPSHOT_MEDIA_TYPE = "application/vnd.awere.snapshot+json"
SNAPSHOT_DOCUMENT = "snapshot"
"""The document kind of a stored component snapshot (`awere.attempt.snapshots`)."""
SNAPSHOT_FORMAT = ("awere.snapshot", 1)
"""The `format` and `version` of a stored component snapshot."""
DIRECTORY_TREE_MEDIA_TYPE = "application/vnd.awere.directory-tree+json"
DIRECTORY_TREE_DOCUMENT = "directory-tree"
"""The document kind of a captured directory (`awere.directory-tree`, S7)."""
LOCK_DOCUMENT = "lock"
RECORDING_LIST_DOCUMENT = "recording-list"
RECORDING_LIST_MEDIA_TYPE = "application/vnd.awere.recording-list+json"

REPLAY_LIST_MEDIA_TYPE = "application/vnd.awere.replay-list+json"
REPLAY_LIST_DOCUMENT = "replay-list"
"""The document kind of a component's network lists (`awere.replay-list`, S7)."""
EVIDENCE_MEDIA_TYPE = "application/vnd.awere.evidence+json"
EVIDENCE_DOCUMENT = "evidence"
"""The document kind of a component's evidence record, which holds the objects
that its `run.evidence` record lists by pointer."""

ROLES = (
    "directory_tree",
    "network_request",
    "network_response",
    "replay_list",
    "checkpoint",
    "component_snapshot",
    "evidence",
    "lock",
    "log",
    "message",
)
"""Every role an owned object can have."""

type Root = tuple[str, CitedObjectReference]
"""One owned object and the role it is owned through."""

type ErrorFactory = Callable[[str], Exception]

type Reader = Callable[[str, CitedObjectReference], object]
"""Content document of one owned object, given its document kind (`DOCUMENTS`)."""


class Form(StrEnum):
    """How the value at a role field names its object."""

    OBJECT = "object"
    """An object reference document."""
    REF = "ref"
    """A `{digest, size, media_type}` object reference of the host protocol (S5
    5.10.1), held in the store."""
    POINTERS = "pointers"
    """A value with the objects inside it (S5 5.7.2): the path selects the mapping
    that holds the value (member `value` of the field) and `objects`, the sorted
    JSON pointers of the references in the value. A value kept only as its digest
    (member `value_digest` instead of `value`) owns no object."""


@dataclass(frozen=True, slots=True)
class RoleField:
    """One position of a record or document that owns an object.

    Attributes:
        role: Role the object is owned through; one of `ROLES`.
        path: Steps from the record or document to the value.
        form: How the value names its object.
        document: Kind (`DOCUMENTS`) of the owned object's content, whose own
            role fields are owned too.
    """

    role: str
    path: tuple[str, ...]
    form: Form = Form.OBJECT
    document: str | None = None
    value: str = "value"
    """For `Form.POINTERS`: the member that holds the value."""
    value_document: str | None = None
    """For `Form.POINTERS`: the document kind (`DOCUMENTS`) of the object whose
    object reference the value member holds, when the value is stored apart."""
    digest_only: bool = False
    """For `Form.REF`: the value may be kept as its digest only
    (`{"awere.digest": ...}`, a network body under digest recording, S7 7.6.1 item
    7), which owns no object."""

    def __post_init__(self) -> None:
        if self.role not in ROLES:
            raise ValueError(f"unknown object role {self.role!r}")
        if not self.path and self.form is not Form.POINTERS:
            raise ValueError("a role field needs a path")


@dataclass(frozen=True, slots=True)
class Owns:
    """Role fields of one record type, family or document; empty owns nothing."""

    fields: tuple[RoleField, ...] = ()

    def under(self, prefix: tuple[str, ...]) -> Owns:
        """The fields below `prefix`, relative to it."""
        size = len(prefix)
        return Owns(
            tuple(
                replace(value, path=value.path[size:])
                for value in self.fields
                if value.path[:size] == prefix and len(value.path) > size
            )
        )


def owns(*fields: RoleField) -> Owns:
    """Declare the role fields of one record type, family or document."""
    return Owns(fields)


@dataclass(frozen=True, slots=True)
class Document:
    """Role fields inside the content of an owned object.

    Attributes:
        owns: Fields of the content document.
        media_type: The media type of every object of this kind; an owned object
            of another media type is refused.
    """

    owns: Owns
    media_type: str


@dataclass(frozen=True, slots=True)
class Table:
    """How the rows of one store table own objects.

    Attributes:
        family: Record family (`FAMILIES`) of the rows; None for tables that
            hold no record documents (derived indexes and projections).
        columns: JSON columns holding a family document, or the part of it at
            `at`.
        at: Position of the column document inside the family document.
        kind_column: Column naming the record type or metadata kind.
    """

    family: str | None = None
    columns: tuple[str, ...] = ()
    at: tuple[str, ...] = ()
    kind_column: str | None = None


JOURNAL_RECORDS: dict[str, Owns] = {
    "run.recording_selected": owns(),
    # The attempt start and a checkpoint publication own the checkpoint
    # document, whose own role fields own its framework state and component
    # snapshots.
    "run.attempt_started": owns(
        RoleField("checkpoint", ("start", "checkpoint"), document=CHECKPOINT_DOCUMENT)
    ),
    "run.initialized": owns(),
    "run.called": owns(),
    # The objects inside output values (S5 5.7.2, 5.10): routed message payloads,
    # named by the pointers of the `objects` list next to each value, never found
    # by shape.
    "run.committed": owns(
        RoleField("message", ("result", "outputs", "*"), Form.POINTERS)
    ),
    "run.rejected": owns(
        RoleField("message", ("result", "outputs", "*"), Form.POINTERS)
    ),
    "run.violation": owns(),
    "run.instance_initialized": owns(),
    "run.framework_event": owns(),
    "run.stopped": owns(),
    "run.dropped": owns(),
    "run.pending_end": owns(),
    "run.dynamic_instance": owns(),
    # A network record owns its request and response bodies (S7 7.4.4).
    "run.network": owns(
        RoleField("network_request", ("request", "body"), Form.REF, digest_only=True),
        RoleField("network_response", ("response", "body"), Form.REF, digest_only=True),
    ),
    "run.ended": owns(),
    # The end of a failed host's standard error, private diagnostic data (S5 5.2.1
    # item 5): an object of the failure record.
    "run.failed": owns(RoleField("log", ("log",))),
    "run.retried": owns(),
    "run.held": owns(),
    "run.hold_expired": owns(),
    "run.paused": owns(),
    "run.resumed": owns(),
    "run.caught_up": owns(),
    "run.checkpoint_published": owns(
        RoleField("checkpoint", ("checkpoint",), document=CHECKPOINT_DOCUMENT)
    ),
    "run.attempt_ended": owns(),
    "run.host_started": owns(),
    # The tree of each output directory of an instance that ended (3.4.1); the tree owns
    # its files.
    "run.outputs_captured": owns(
        RoleField(
            "directory_tree",
            ("directories", "{}"),
            document=DIRECTORY_TREE_DOCUMENT,
        )
    ),
    # A component's evidence record document and the objects inside it (S2 2.8,
    # S7 7.5.1).
    "run.evidence": owns(
        RoleField("evidence", ("record",)),
        RoleField(
            "evidence",
            (),
            Form.POINTERS,
            value="record",
            value_document=EVIDENCE_DOCUMENT,
        ),
    ),
}
"""Role fields of every journal record type AWERE writes (`awere.attempt.records`).

Readers refuse any other type (`require_journal`). Only tests add entries, for
record types they invent, through the `declare_record_types` fixture.
"""


METADATA_KINDS: Mapping[str, Owns] = {
    "run": owns(
        RoleField("lock", ("lock",), document=LOCK_DOCUMENT),
        RoleField(
            "checkpoint",
            ("origin", "source_checkpoint_object"),
            document=CHECKPOINT_DOCUMENT,
        ),
    ),
    # The attempt record is written before `run.attempt_started`, so a derived
    # or restored attempt owns its starting checkpoint from the record on: a
    # crash between the two must not let collection delete it.
    "attempt": owns(
        RoleField("lock", ("lock",), document=LOCK_DOCUMENT),
        RoleField("checkpoint", ("start", "checkpoint"), document=CHECKPOINT_DOCUMENT),
    ),
}
"""Role fields of metadata record payloads, by metadata kind: a contract 1.0
store holds one run record and one record per attempt, each owning its lock; an
attempt that starts from a checkpoint owns that checkpoint."""

FAMILIES: Mapping[str, Owns] = {
    # Records whose type selects their declaration: `JOURNAL_RECORDS` applies to
    # a journal record's payload and `METADATA_KINDS` to a metadata payload.
    "journal_record": owns(),
    "metadata": owns(),
}
"""Role fields of every record family, in its run export document form."""

_DIRECTORY_CHILD = RoleField(
    "directory_tree",
    ("nodes", "*", "tree"),
    Form.REF,
    document=DIRECTORY_TREE_DOCUMENT,
)


DOCUMENTS: Mapping[str, Document] = {
    # A checkpoint owns its framework state and each author snapshot, which
    # owns the objects of its binary and JSON entries (S7 7.11.1).
    # So does each directory tree of a component or package and the objects it names, and
    # each replay list and the objects it names (`awere.checkpoint` 1).
    CHECKPOINT_DOCUMENT: Document(
        owns(
            RoleField(
                "checkpoint", ("framework_state",), document=FRAMEWORK_STATE_DOCUMENT
            ),
            RoleField(
                "component_snapshot",
                ("components", "{}", "snapshot"),
                document=SNAPSHOT_DOCUMENT,
            ),
            RoleField(
                "directory_tree",
                ("components", "{}", "directories", "{}"),
                document=DIRECTORY_TREE_DOCUMENT,
            ),
            RoleField(
                "replay_list",
                ("components", "{}", "network"),
                document=REPLAY_LIST_DOCUMENT,
            ),
            RoleField(
                "directory_tree",
                ("packages", "{}", "directories", "{}"),
                document=DIRECTORY_TREE_DOCUMENT,
            ),
        ),
        CHECKPOINT_MEDIA_TYPE,
    ),
    # A tree owns the files it names and the trees of its subdirectories, which own
    # theirs (S7 7.11.1): `DOCUMENT_MAX_DEPTH` bounds the nesting.
    DIRECTORY_TREE_DOCUMENT: Document(
        owns(
            RoleField("directory_tree", ("nodes", "*", "object"), Form.REF),
            _DIRECTORY_CHILD,
        ),
        DIRECTORY_TREE_MEDIA_TYPE,
    ),
    LOCK_DOCUMENT: Document(
        owns(
            RoleField(
                "replay_list",
                ("network", "routes", "{}", "target", "recording", "list"),
                Form.REF,
                document=RECORDING_LIST_DOCUMENT,
            ),
            *(
                RoleField(
                    "replay_list",
                    ("network", "routes", "{}", member, "list"),
                    Form.REF,
                    document=RECORDING_LIST_DOCUMENT,
                )
                for member in ("recording", "cache")
            ),
        ),
        "application/vnd.awere.lock+json",
    ),
    RECORDING_LIST_DOCUMENT: Document(
        owns(
            RoleField("replay_list", ("*", "request", "body"), Form.REF),
            RoleField("replay_list", ("*", "response", "body"), Form.REF),
        ),
        RECORDING_LIST_MEDIA_TYPE,
    ),
    REPLAY_LIST_DOCUMENT: Document(
        owns(
            RoleField(
                "replay_list",
                ("tasks", "*", "exchanges", "*", "request", "body"),
                Form.REF,
            ),
            RoleField(
                "replay_list",
                ("tasks", "*", "exchanges", "*", "response", "body"),
                Form.REF,
            ),
        ),
        REPLAY_LIST_MEDIA_TYPE,
    ),
    SNAPSHOT_DOCUMENT: Document(
        owns(RoleField("component_snapshot", ("entries", "{}", "object"), Form.REF)),
        SNAPSHOT_MEDIA_TYPE,
    ),
    # An evidence record owns nothing by itself: the `run.evidence` record that
    # owns it lists the objects inside it by pointer.
    EVIDENCE_DOCUMENT: Document(owns(), EVIDENCE_MEDIA_TYPE),
    # A framework state owns the objects inside the values of its pending and
    # held inputs and of the outputs a later dynamic instance may receive.
    FRAMEWORK_STATE_DOCUMENT: Document(
        owns(
            RoleField(
                "checkpoint", ("components", "{}", "pending", "*"), Form.POINTERS
            ),
            RoleField("checkpoint", ("components", "{}", "held", "*"), Form.POINTERS),
            RoleField("checkpoint", ("components", "{}", "parked", "*"), Form.POINTERS),
            RoleField("checkpoint", ("feed", "*"), Form.POINTERS),
        ),
        FRAMEWORK_STATE_MEDIA_TYPE,
    ),
}
"""Role fields of owned objects whose content owns further objects, by kind."""

_DERIVED = Table()

TABLES: Mapping[str, Table] = {
    "journal_records": Table(
        "journal_record", ("payload_json",), ("payload",), "record_type"
    ),
    "metadata_records": Table("metadata", ("payload_json",), ("payload",), "kind"),
    # The chained journal digests repeat what the journal records own, the
    # layout record names no objects, and an object row is an object, not a root.
    "journal_integrity": _DERIVED,
    "objects": _DERIVED,
    "store_layout": _DERIVED,
}
"""How the rows of every table of a working store own objects."""


def _at(value: object, path: tuple[str, ...]) -> Iterator[object]:
    """Values at one role path; absent or differently shaped positions yield none."""
    if not path:
        if value is not None:
            yield value
        return
    head, rest = path[0], path[1:]
    if head == "*":
        if isinstance(value, (list, tuple)):
            for item in value:
                yield from _at(item, rest)
        return
    if not isinstance(value, Mapping):
        return
    mapping = cast(Mapping[str, object], value)
    if head == "{}":
        for item in mapping.values():
            yield from _at(item, rest)
    else:
        yield from _at(mapping.get(head), rest)


def _plain(value: object) -> object:
    if isinstance(value, Mapping):
        return {key: _plain(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]
    return value


def _cited_object(value: object, error: ErrorFactory) -> CitedObjectReference:
    if isinstance(value, CitedObjectReference):
        return value
    try:
        return parse_cited_object(_plain(value))
    except (TypeError, ValueError) as exc:
        raise error("a declared role field holds a malformed object reference") from (
            exc
        )


def _referenced(
    field: RoleField, value: object, error: ErrorFactory
) -> CitedObjectReference:
    if field.form is Form.REF:
        if not isinstance(value, Mapping) or set(value) != {
            "digest",
            "size",
            "media_type",
        }:
            raise error(f"{field.role} object reference is malformed")
        reference = cast(Mapping[str, object], value)
        digest, size = reference["digest"], reference["size"]
        media_type = reference["media_type"]
        if (
            not isinstance(digest, str)
            or type(size) is not int
            or not isinstance(media_type, str)
        ):
            raise error(f"{field.role} object reference is malformed")
        return CitedObjectReference(
            OBJECT_SCHEME,
            digest,
            digest=digest,
            media_type=media_type,
            size=size,
        )
    return _cited_object(value, error)


def directory_child(value: object) -> CitedObjectReference:
    """The direct reference carried by a directory node."""
    return _referenced(_DIRECTORY_CHILD, value, ValueError)


DOCUMENT_MAX_DEPTH = TREE_MAX_DEPTH + 4
"""How many owned documents may contain one another: the trees of nested directories,
and the checkpoint above them."""


def roots(
    declaration: Owns,
    document: object,
    error: ErrorFactory = ValueError,
    read: Reader | None = None,
    depth: int = 0,
    seen: set[str] | None = None,
) -> list[Root]:
    """Objects one record or document owns through its declared role fields.

    Args:
        declaration: Role fields of the record type, family or document.
        document: The record or document, as JSON values or frozen values.
        error: Builds the exception raised for a malformed declared reference.
        read: Reads the content of an owned object whose field declares a
            `document`; without it, such content is not followed.
        depth: How many owned documents contain this one.
        seen: The digests of the directory trees followed already, in this walk: a
            tree that many trees name is followed once.

    Raises:
        Exception: Built by `error`, if documents contain one another deeper than
            `DOCUMENT_MAX_DEPTH`.
    """
    seen = set() if seen is None else seen
    result: list[Root] = []
    for field in declaration.fields:
        if field.form is Form.POINTERS:
            for value in _at(document, field.path):
                result.extend(_listed(field, value, error, read))
            continue
        for value in _at(document, field.path):
            if (
                field.digest_only
                and isinstance(value, Mapping)
                and set(value) == {DIGEST_KEY}
            ):
                continue
            cited_object = _referenced(field, value, error)
            result.append((field.role, cited_object))
            if field.document is not None and read is not None:
                if field.document == DIRECTORY_TREE_DOCUMENT:
                    if cited_object.locator in seen:
                        continue
                    seen.add(cited_object.locator)
                result.extend(
                    document_roots(
                        field.document, cited_object, error, read, depth + 1, seen
                    )
                )
    return result


def _listed(
    field: RoleField, holder: object, error: ErrorFactory, read: Reader | None
) -> list[Root]:
    """The objects at the pointers of one value with objects (`Form.POINTERS`).

    A value stored apart (`value_document`) is read only with `read`; without it,
    as for any owned document, its objects are not followed.
    """
    if not isinstance(holder, Mapping):
        return []
    container = cast(Mapping[str, object], holder)
    pointers = container.get("object_pointers")
    if pointers is None:
        return []
    if not isinstance(pointers, (list, tuple)) or not all(
        isinstance(item, str) for item in pointers
    ):
        raise error(f"{field.role} object pointers are malformed")
    if not pointers:
        return []
    value = container.get(field.value)
    if field.value_document is not None:
        if read is None:
            return []
        cited_object = _cited_object(value, error)
        if cited_object.scheme != OBJECT_SCHEME:
            return []
        value = read(field.value_document, cited_object)
    if (
        field.value == "value"
        and "value" not in container
        and "value_digest" in container
    ):
        return []
    found: list[Root] = []
    for at in pointers:
        member = _pointed(value, cast(str, at))
        if member is None:
            raise error(f"{field.role} object pointer {at!r} names no member")
        found.append((field.role, _referenced(_AS_REF, member, error)))
    return found


DIGEST_KEY = "awere.digest"
"""The member of a network body kept only as its digest (S7 7.6.1)."""

_AS_REF = RoleField("message", ("object_pointers",), Form.REF)


def _pointed(value: object, pointer: str) -> object | None:
    """The member a JSON pointer (RFC 6901) names, or None."""
    if pointer == "":
        return value
    if not pointer.startswith("/"):
        return None
    member = value
    for token in split(pointer):
        if isinstance(member, Mapping) and token in member:
            member = cast(Mapping[str, object], member)[token]
        elif (
            isinstance(member, (list, tuple))
            and token.isdigit()
            and (token == "0" or not token.startswith("0"))
            and int(token) < len(member)
        ):
            member = member[int(token)]
        else:
            return None
    return member


def document_roots(
    kind: str,
    cited_object: CitedObjectReference,
    error: ErrorFactory,
    read: Reader,
    depth: int = 0,
    seen: set[str] | None = None,
) -> list[Root]:
    """Objects the content of one owned object owns.

    An object outside the object store is an external citation, never read.

    Raises:
        Exception: Built by `error`, if the object's media type is not the
            one its document kind declares.
    """
    declared = DOCUMENTS[kind]
    if depth > DOCUMENT_MAX_DEPTH:
        raise error(f"owned documents contain one another deeper than {depth - 1}")
    if cited_object.scheme != OBJECT_SCHEME:
        return []
    if cited_object.media_type != declared.media_type:
        raise error(
            f"an owned {kind} document has media type {cited_object.media_type!r}, "
            f"not {declared.media_type!r}"
        )
    try:
        document = read(kind, cited_object)
    except ValueError as exc:
        raise error(str(exc)) from exc
    return roots(declared.owns, document, error, read, depth, seen)


DOCUMENT_MEMO_BYTES = 64 << 20
"""The stored bytes of the validated documents one `document_reader` remembers."""


def document_reader(objects: ObjectStore) -> Reader:
    """Read owned documents of `objects`, validated before their roles are read.

    A checkpoint document and a framework state are canonical JSON objects of
    their format whose role-bearing positions have the declared form; anything
    else raises `ValueError` (`validate_document`).

    Documents are content-addressed, so the reader remembers the validated ones it
    read (up to `DOCUMENT_MEMO_BYTES` of stored bytes, least recently used first
    out): a snapshot document that many checkpoints share is read and validated
    once.
    """
    memo: OrderedDict[tuple[str, str, int | None, str | None], object] = OrderedDict()
    sizes: dict[tuple[str, str, int | None, str | None], int] = {}
    held = 0

    def read(kind: str, cited_object: CitedObjectReference) -> object:
        nonlocal held
        if kind not in DOCUMENTS:
            raise ValueError(f"owned document kind {kind!r} has no reader")
        key = (kind, cited_object.locator, cited_object.size, cited_object.media_type)
        if key in memo:
            memo.move_to_end(key)
            return memo[key]
        data = bounded_document(objects.get, cited_object)
        document = freeze_portable(require_canonical_json(data))
        validate_document(kind, document)
        if len(data) <= DOCUMENT_MEMO_BYTES:
            memo[key], sizes[key] = document, len(data)
            held += len(data)
            while held > DOCUMENT_MEMO_BYTES:
                oldest, _ = memo.popitem(last=False)
                held -= sizes.pop(oldest)
        return document

    return read


_CHECKPOINT_FIELDS = frozenset(
    {
        "format",
        "version",
        "run_id",
        "attempt_id",
        "name",
        "kind",
        "lock_digest",
        "cut",
        "framework_state",
        "state_digest",
        "components",
        "recording",
        "excluded",
        "journal",
    }
)
_CHECKPOINT_TEXT = (
    "run_id",
    "attempt_id",
    "name",
    "kind",
    "lock_digest",
    "state_digest",
)


def check_capture_coverage(document: Mapping[str, object]) -> None:
    """The cut has one capture per live or initializing instance (S7 7.11.1)."""
    cut = _mapping(document.get("cut"), "checkpoint cut")
    components = _mapping(cut.get("components"), "components of the cut")
    expected = set()
    for name, row in components.items():
        status = _mapping(row, "component of the cut").get("status")
        if not isinstance(status, str):
            raise ValueError("missing or invalid component status in checkpoint cut")
        if status in ("initializing", "live"):
            expected.add(name)
    captures = _mapping(document.get("components"), "checkpoint components")
    if captures.keys() != expected:
        raise ValueError("incomplete checkpoint snapshot coverage")
    for item in captures.values():
        capture = _mapping(item, "component capture")
        kind = capture.get("capture")
        if (
            kind not in ("author", "none")
            or "snapshot" not in capture
            or (kind == "author") != (capture["snapshot"] is not None)
        ):
            raise ValueError("incomplete checkpoint snapshot coverage")


def validate_document(kind: str, document: object) -> None:
    """Refuse an owned document that is not of its kind's form.

    Only what this release relies on is checked: the format, the fields of a
    checkpoint document and the shape of every role-bearing position. The
    run layer reads the documents in full when it restores or derives.

    Raises:
        ValueError: The document is not a valid document of `kind`.
    """
    if kind == RECORDING_LIST_DOCUMENT:
        read_document(
            REPLAY_LIST_FORMAT,
            {
                "format": REPLAY_LIST_FORMAT,
                "version": 1,
                "tasks": [{"task": "1", "exchanges": _plain(document)}],
            },
        )
        return
    if not isinstance(document, Mapping):
        raise ValueError(f"an owned {kind} document is not a JSON object")
    data = cast(Mapping[str, object], document)
    if kind == CHECKPOINT_DOCUMENT:
        check_version(data, "awere.checkpoint", highest=CHECKPOINT_FORMAT[1])
        fields = _CHECKPOINT_FIELDS | {"packages"}
        if set(data) != fields:
            raise ValueError("checkpoint document fields are not exact")
        for name in _CHECKPOINT_TEXT:
            if not isinstance(data[name], str) or not data[name]:
                raise ValueError(f"checkpoint {name} is not nonempty text")
        state = _cited_object(data["framework_state"], ValueError)
        if state.media_type != FRAMEWORK_STATE_MEDIA_TYPE:
            raise ValueError(
                "checkpoint framework state is not an awere.framework-state"
            )
        for name in ("cut", "recording", "journal"):
            _mapping(data[name], f"checkpoint {name}")
        if not isinstance(data["excluded"], (list, tuple)):
            raise ValueError("checkpoint excluded calls are not an array")
        for capture in _mapping(data["components"], "checkpoint components").values():
            value = _mapping(capture, "component capture")
            capture_fields = {"capture", "snapshot", "entries"}
            capture_fields |= {"directories", "network"}
            if set(value) != capture_fields:
                raise ValueError("component capture fields are not exact")
            if value["snapshot"] is not None:
                snapshot = _cited_object(value["snapshot"], ValueError)
                if snapshot.media_type != SNAPSHOT_MEDIA_TYPE:
                    raise ValueError("component snapshot is not an awere.snapshot")
            entries = _mapping(value["entries"], "component capture entries")
            if not all(isinstance(item, str) for item in entries.values()):
                raise ValueError("component capture entries are not text")
            _check_trees(value["directories"], "component capture directories")
            if value["network"] is not None:
                _check_media(
                    value["network"],
                    REPLAY_LIST_MEDIA_TYPE,
                    "component network list",
                    "awere.replay-list",
                )
        check_capture_coverage(data)
        for package in _mapping(data["packages"], "checkpoint packages").values():
            kept = _mapping(package, "checkpoint package")
            if "directories" in kept:
                _check_trees(kept["directories"], "package directories")
        return
    if kind == FRAMEWORK_STATE_DOCUMENT:
        check_version(data, "awere.framework-state", highest=1)
        for component in _mapping(data.get("components"), "state components").values():
            value = _mapping(component, "component state")
            for name in ("pending", "held"):
                _array_of_objects(value.get(name), f"component {name} inputs")
            if "parked" in value:
                _array_of_objects(value["parked"], "component parked inputs")
        _array_of_objects(data.get("feed"), "state feed")
        return
    if kind == LOCK_DOCUMENT:
        _mapping(data, "lock")
        return
    if kind in (DIRECTORY_TREE_DOCUMENT, REPLAY_LIST_DOCUMENT):
        read = read_document(
            DIRECTORY_TREE_FORMAT
            if kind == DIRECTORY_TREE_DOCUMENT
            else REPLAY_LIST_FORMAT,
            _plain(data),
        )
        if kind == DIRECTORY_TREE_DOCUMENT:
            problem = tree_problem(read)
            if problem is not None:
                raise ValueError(f"a directory tree is not valid: {problem}")
        return
    if kind == SNAPSHOT_DOCUMENT:
        check_version(data, "awere.snapshot")
        if set(data) != {"format", "version", "entries"}:
            raise ValueError("snapshot document fields are not exact")
        for entry in _mapping(data["entries"], "snapshot entries").values():
            value = _mapping(entry, "snapshot entry")
            if set(value) != {"kind", "object"} or value["kind"] not in (
                "binary",
                "json",
            ):
                raise ValueError("snapshot entry fields are not exact")
            _referenced(_AS_REF, value["object"], ValueError)
        return
    if kind == EVIDENCE_DOCUMENT:
        return
    raise ValueError(f"owned document kind {kind!r} has no reader")


def _check_media(value: object, media_type: str, role: str, kind: str) -> None:
    if _cited_object(value, ValueError).media_type != media_type:
        raise ValueError(f"{role} is not an {kind}")


def _check_trees(value: object, role: str) -> None:
    """A mapping from a directory name to the reference of its `awere.directory-tree`."""
    for path, tree in _mapping(value, role).items():
        if not path:
            raise ValueError(f"{role} name a directory by an empty path")
        _check_media(
            tree, DIRECTORY_TREE_MEDIA_TYPE, f"{role} entry", "awere.directory-tree"
        )


def _mapping(value: object, role: str) -> Mapping[str, object]:
    if not isinstance(value, Mapping):
        raise ValueError(f"{role} is not a JSON object")
    return cast(Mapping[str, object], value)


def _array_of_objects(value: object, role: str) -> None:
    """An array of items, each a JSON object whose `objects`, when present, is an
    array of pointers: the role field must select every one."""
    if not isinstance(value, (list, tuple)) or not all(
        isinstance(item, Mapping) for item in value
    ):
        raise ValueError(f"{role} are not an array of objects")
    for item in value:
        objects = cast(Mapping[str, object], item).get("object_pointers", [])
        if not isinstance(objects, (list, tuple)) or not all(
            isinstance(entry, str) for entry in objects
        ):
            raise ValueError(f"{role} have malformed objects")


def require_journal(record_type: str, error: ErrorFactory = ValueError) -> Owns:
    """Declaration of one journal record type AWERE writes.

    A type outside the registry is refused.

    Raises:
        Exception: Built by `error`, naming the undeclared record type.
    """
    declaration = JOURNAL_RECORDS.get(record_type)
    if declaration is None:
        raise error(
            f"journal record type {record_type!r} is not one this release of AWERE "
            "writes; the store or run export is unsupported or corrupt"
        )
    return declaration


def journal_roots(
    record_type: str,
    payload: object,
    error: ErrorFactory = ValueError,
    read: Reader | None = None,
    *,
    version: int | None = None,
) -> list[Root]:
    """Objects one journal record owns through its role fields.

    `version` is the record's `record_version` when the reader has it; a
    record the caller builds itself in the current form passes none.

    Raises:
        Exception: Built by `error`, if AWERE does not write the record type, or
            for an unsupported record version.
    """
    declaration = require_journal(record_type, error)
    if version is not None:
        require_version(record_type, version, error)
    if record_type == "run.evidence" and (
        not isinstance(payload, Mapping)
        or set(payload)
        != {"instance", "execution", "sequence", "tag", "record", "object_pointers"}
    ):
        raise error("run.evidence payload fields are not exact")
    return roots(declaration, payload, error, read)


def require_version(
    record_type: str, version: object, error: ErrorFactory = ValueError
) -> None:
    """Refuse a journal record of a version that its type does not read.

    Raises:
        Exception: Built by `error`, naming an unsupported version of a known
            record type. The caller checks the record type before its version.
    """
    if type(version) is not int or version != 1:
        raise version_error("awere." + record_type.replace("_", "-"), version, error)


def metadata_roots(
    kind: str,
    payload: object,
    error: ErrorFactory = ValueError,
    read: Reader | None = None,
) -> list[Root]:
    """Objects a run or attempt record owns: locks and a starting checkpoint.

    Another metadata kind is refused.
    """
    declaration = METADATA_KINDS.get(kind)
    if declaration is None:
        raise error(f"metadata kind {kind!r} declares no roles")
    return roots(declaration, payload, error, read)


def family_roots(
    family: str,
    document: object,
    error: ErrorFactory = ValueError,
    read: Reader | None = None,
) -> list[Root]:
    """Objects one record of a family owns, in run export form."""
    raw = cast(Mapping[str, object], document)
    if family == "metadata":
        return metadata_roots(cast(str, raw["kind"]), raw["payload"], error, read)
    if family == "journal_record":
        return journal_roots(
            cast(str, raw["record_type"]),
            raw["payload"],
            error,
            read,
        )
    raise error(f"record family {family!r} declares no roles")


def stored_roots(
    found: tuple[CitedObjectReference, ...],
) -> tuple[CitedObjectReference, ...]:
    """The owned objects held by an object store; other schemes are citations."""
    return tuple(value for value in found if value.scheme == OBJECT_SCHEME)


def owned_cited_objects(found: list[Root]) -> tuple[CitedObjectReference, ...]:
    """The owned objects of `found`, without their roles."""
    return tuple(cited_object for _, cited_object in found)


__all__ = [
    "CHECKPOINT_DOCUMENT",
    "CHECKPOINT_MEDIA_TYPE",
    "FRAMEWORK_STATE_DOCUMENT",
    "FRAMEWORK_STATE_MEDIA_TYPE",
    "DIRECTORY_TREE_DOCUMENT",
    "DOCUMENTS",
    "FAMILIES",
    "JOURNAL_RECORDS",
    "METADATA_KINDS",
    "REPLAY_LIST_DOCUMENT",
    "ROLES",
    "TABLES",
    "Document",
    "Form",
    "Owns",
    "Reader",
    "RoleField",
    "Root",
    "Table",
    "document_reader",
    "document_roots",
    "family_roots",
    "journal_roots",
    "metadata_roots",
    "owned_cited_objects",
    "owns",
    "require_journal",
    "require_version",
    "roots",
    "stored_roots",
    "check_capture_coverage",
    "validate_document",
]
