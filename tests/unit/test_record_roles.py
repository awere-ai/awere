"""The one ownership registry declares every record the code can write (S7 7.2, 7.4).

A record type, metadata kind, record family or store table without a role
declaration would silently own nothing, so its objects would be missing from
archives and collected by garbage collection. These tests walk what the code
writes and require a declaration, an empty one included, for each.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Collection
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.records import RECORD_TYPES as RUN_RECORD_TYPES
from awere.formats import FORMATS
from awere.storage import LocalStorage
from awere.storage.record_roles import (
    CHECKPOINT_DOCUMENT,
    DOCUMENTS,
    FAMILIES,
    FRAMEWORK_STATE_DOCUMENT,
    JOURNAL_RECORDS,
    METADATA_KINDS,
    ROLES,
    TABLES,
    Document,
    Form,
    Owns,
    RoleField,
    Table,
    document_reader,
    family_roots,
    journal_roots,
    roots,
    validate_document,
)
from awere.values.common import CitedObjectReference, FrozenMap
from awere.values.storage import MetadataKind, cited_object_document

CHECKPOINT_MEDIA = "application/vnd.awere.checkpoint+json"


def _undeclared(record_types: Collection[str]) -> set[str]:
    return {value for value in record_types if value not in JOURNAL_RECORDS}


def test_every_record_type_the_framework_writes_declares_its_roles() -> None:
    assert set(JOURNAL_RECORDS) == set(RUN_RECORD_TYPES)
    # A type that is not registered is a foreign record and is caught.
    assert _undeclared({"a_record_without_declaration"}) == {
        "a_record_without_declaration"
    }
    for declarations in (JOURNAL_RECORDS, METADATA_KINDS, FAMILIES):
        assert all(isinstance(value, Owns) for value in declarations.values())
    # A contract 1.0 store holds one run record and one record per attempt.
    assert set(METADATA_KINDS) == {MetadataKind.RUN.value, MetadataKind.ATTEMPT.value}
    for document in DOCUMENTS.values():
        assert isinstance(document, Document)
    fields = [
        field
        for declarations in (JOURNAL_RECORDS, METADATA_KINDS, FAMILIES)
        for value in declarations.values()
        for field in value.fields
    ] + [field for value in DOCUMENTS.values() for field in value.owns.fields]
    for field in fields:
        assert field.role in ROLES
        assert field.document is None or field.document in DOCUMENTS
    assert {field.role for field in fields} == set(ROLES) - {"record-encoding"}


def test_every_journal_payload_format_names_a_declared_record_type() -> None:
    named: set[str] = set()
    for value in FORMATS:
        match = re.search(
            r"((?:`\w+`(?:, | and )?)+) journal payloads?$", value.identifier_text()
        )
        if match is not None:
            named |= set(re.findall(r"`(\w+)`", match.group(1)))
    assert _undeclared(named) == set()


def test_every_store_table_and_archive_family_declares_its_rows(
    tmp_path: Path,
) -> None:
    with LocalStorage(tmp_path / "store") as storage:
        tables = {
            str(row[0])
            for row in storage.sqlite_connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table' "
                "AND name NOT LIKE 'sqlite_%'"
            )
        }
    assert tables == set(TABLES)
    for table in TABLES.values():
        assert isinstance(table, Table)
        if table.family is None:
            assert table.columns == ()
            continue
        assert table.family in FAMILIES
        # Every role field of the family lies inside a stored column.
        declared = FAMILIES[table.family]
        assert all(field.path[: len(table.at)] == table.at for field in declared.fields)

    from awere.evidence import EvidenceKind

    assert {value.value for value in EvidenceKind} == set(FAMILIES)
    assert {
        value.family for value in TABLES.values() if value.family is not None
    } == set(FAMILIES)


_OWNED = CitedObjectReference(
    "awere-object",
    "sha256:" + "1" * 64,
    digest="sha256:" + "1" * 64,
    media_type="application/octet-stream",
    size=3,
)
_QUOTED_REF = CitedObjectReference(
    "awere-object",
    "sha256:" + "2" * 64,
    digest="sha256:" + "2" * 64,
    media_type=None,
    size=9,
)
_QUOTED = FrozenMap(cited_object_document(_QUOTED_REF))
_REF = {"digest": _OWNED.digest, "size": 3, "media_type": "application/octet-stream"}
_SNAPSHOT = CitedObjectReference(
    "awere-object",
    "sha256:" + "7" * 64,
    digest="sha256:" + "7" * 64,
    media_type="application/vnd.awere.snapshot+json",
    size=11,
)


def test_role_paths_select_declared_positions_only() -> None:
    declaration = Owns(
        (
            RoleField("message", ("nodes", "{}", "object")),
            RoleField("message", ("results", "*", "ref"), Form.REF),
        )
    )
    document = {
        "nodes": {"a": {"object": cited_object_document(_OWNED)}, "b": {}},
        "results": [{"ref": _REF}, {"value": {"x": 1}}],
        "elsewhere": _QUOTED,
    }
    owned = roots(declaration, document)
    assert [role for role, _ in owned] == ["message", "message"]
    assert {cited_object.locator for _, cited_object in owned} == {_OWNED.locator}
    # Inline values quoting a reference own nothing, whatever their shape.
    payload = {"result": {"outputs": [{"value": {"q": _QUOTED}}]}}
    assert journal_roots("run.committed", payload) == []
    # A 0.4 record family or metadata kind is not one 4.0 writes.
    with pytest.raises(ValueError, match="declares no roles"):
        family_roots("checkpoints", {})
    with pytest.raises(ValueError, match="declares no roles"):
        family_roots("metadata", {"kind": "experiment", "payload": {}})
    with pytest.raises(ValueError, match="unknown object role"):
        RoleField("failure-state", ("x",))


def _checkpoint(**changes: object) -> dict[str, object]:
    state = cited_object_document(
        CitedObjectReference(
            "awere-object",
            "sha256:" + "3" * 64,
            digest="sha256:" + "3" * 64,
            media_type="application/vnd.awere.framework-state+json",
            size=10,
        )
    )
    document: dict[str, object] = {
        "format": "awere.checkpoint",
        "version": 1,
        "packages": {},
        "run_id": "run",
        "attempt_id": "run:attempt-1",
        "name": "cp",
        "kind": "on_demand",
        "lock_digest": "sha256:" + "4" * 64,
        "framework_state": dict(state),
        "state_digest": "sha256:" + "5" * 64,
        "components": {
            "a": {
                "capture": "author",
                "snapshot": cited_object_document(_SNAPSHOT),
                "entries": {"k": "e"},
                "directories": {},
                "network": None,
            },
            "b": {
                "capture": "none",
                "snapshot": None,
                "entries": {},
                "directories": {},
                "network": None,
            },
        },
        "recording": {},
        "excluded": [],
        "journal": {"attempt": "run:attempt-1", "sequence": 3},
    }
    document.update(changes)
    document["cut"] = {
        "kind": "single",
        "time": 0,
        "components": {
            name: {"status": "live"} for name in cast(dict, document["components"])
        },
    }
    return document


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"version": 4}, "version 4 of awere.checkpoint"),
        ({"version": 3}, "version 3 of awere.checkpoint"),
        ({"version": 0}, "version 0 of awere.checkpoint"),
        ({"journal": None}, "checkpoint journal is not a JSON object"),
        ({"extra": 1}, "fields are not exact"),
        ({"name": ""}, "checkpoint name is not nonempty text"),
        ({"framework_state": {"x": 1}}, "malformed object"),
        ({"components": {"a": {"capture": "author"}}}, "capture fields"),
        (
            {
                "components": {
                    "a": {
                        "capture": "author",
                        "snapshot": 1,
                        "entries": {},
                        "directories": {},
                        "network": None,
                    }
                }
            },
            "malformed object",
        ),
        ({"excluded": {}}, "excluded calls are not an array"),
        (
            {
                "components": {
                    "a": {
                        "capture": "author",
                        "snapshot": cited_object_document(_OWNED),
                        "entries": {},
                        "directories": {},
                        "network": None,
                    }
                }
            },
            "not an awere.snapshot",
        ),
    ],
)
def test_a_checkpoint_document_is_validated_before_its_roles_are_read(
    changes: dict[str, object], message: str
) -> None:
    validate_document(CHECKPOINT_DOCUMENT, _checkpoint())
    with pytest.raises(ValueError, match=message):
        validate_document(CHECKPOINT_DOCUMENT, _checkpoint(**changes))


_TREE = CitedObjectReference(
    "awere-object",
    "sha256:" + "6" * 64,
    digest="sha256:" + "6" * 64,
    media_type="application/vnd.awere.directory-tree+json",
    size=10,
)
_LIST = CitedObjectReference(
    "awere-object",
    "sha256:" + "7" * 64,
    digest="sha256:" + "7" * 64,
    media_type="application/vnd.awere.replay-list+json",
    size=10,
)


def _capture(**changes: object) -> dict[str, object]:
    capture: dict[str, object] = {
        "capture": "none",
        "snapshot": None,
        "entries": {},
        "directories": {"work": cited_object_document(_TREE)},
        "network": cited_object_document(_LIST),
    }
    capture.update(changes)
    return capture


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"components": {"a": _capture(directories=[])}}, "directories"),
        ({"components": {"a": _capture(directories="x")}}, "directories"),
        ({"components": {"a": _capture(directories={"w": 1})}}, "malformed object"),
        ({"components": {"a": _capture(directories={"": {}})}}, "empty path"),
        (
            {
                "components": {
                    "a": _capture(directories={"w": cited_object_document(_LIST)})
                }
            },
            "not an awere.directory-tree",
        ),
        ({"components": {"a": _capture(network=[])}}, "malformed object"),
        (
            {"components": {"a": _capture(network=cited_object_document(_TREE))}},
            "not an awere.replay-list",
        ),
        ({"packages": []}, "packages"),
        ({"packages": {"p": []}}, "package"),
        ({"packages": {"p": {"directories": []}}}, "directories"),
        (
            {"packages": {"p": {"directories": {"c": cited_object_document(_LIST)}}}},
            "not an awere.directory-tree",
        ),
    ],
)
def test_a_checkpoint_of_version_2_checks_its_trees_lists_and_packages(
    changes: dict[str, object], message: str
) -> None:
    good = _checkpoint(
        version=1,
        packages={"p": {"directories": {"c": cited_object_document(_TREE)}}},
        components={"a": _capture()},
    )
    validate_document(CHECKPOINT_DOCUMENT, good)
    with pytest.raises(ValueError, match=message):
        validate_document(CHECKPOINT_DOCUMENT, {**good, **changes})


def test_a_framework_state_is_validated_before_its_roles_are_read() -> None:
    item = {"value": {"image": _REF}, "object_pointers": ["/image"]}
    state = {
        "format": "awere.framework-state",
        "version": 1,
        "components": {"a": {"pending": [item], "held": [item]}},
        "feed": [item, {"value": {"quoted": _REF}}],
    }
    validate_document(FRAMEWORK_STATE_DOCUMENT, state)
    assert [
        role for role, _ in roots(DOCUMENTS[FRAMEWORK_STATE_DOCUMENT].owns, state)
    ] == [
        "checkpoint",
        "checkpoint",
        "checkpoint",
    ]
    for broken, message in (
        (
            {**state, "format": "awere.framework-state@4"},
            "not an awere.framework-state",
        ),
        ({**state, "version": 5}, "version 5 of awere.framework-state"),
        ({**state, "version": 0}, "version 0 of awere.framework-state"),
        ({**state, "feed": [{"value": 1, "object_pointers": {}}]}, "malformed objects"),
        (
            {**state, "feed": [{"value": 1, "object_pointers": [_REF]}]},
            "malformed objects",
        ),
        (
            {
                **state,
                "feed": [{"value": 1, "object_pointers": [{"at": "", "ref": _REF}]}],
            },
            "malformed objects",
        ),
        ({**state, "feed": None}, "state feed"),
        ({**state, "components": {"a": {"pending": [1], "held": []}}}, "pending"),
        ({**state, "components": []}, "state components"),
    ):
        with pytest.raises(ValueError, match=message):
            validate_document(FRAMEWORK_STATE_DOCUMENT, broken)


def test_the_reader_validates_and_refuses_a_document_of_another_media_type() -> None:
    from awere.base.canonical import canonical_bytes

    state = canonical_bytes(
        {"format": "awere.framework-state", "version": 1, "components": {}, "feed": []}
    )
    snapshot = canonical_bytes(
        {
            "format": "awere.snapshot",
            "version": 1,
            "entries": {"k": {"kind": "binary", "object": _REF}},
        }
    )

    class Objects:
        """The checkpoint document under `6...` and its framework state under `3...`."""

        def __init__(self, data: bytes) -> None:
            self.data = data

        def get(self, cited_object: CitedObjectReference) -> bytes:
            if cited_object.digest == _SNAPSHOT.digest:
                return snapshot
            return state if cited_object.digest == "sha256:" + "3" * 64 else self.data

    def owner(media_type: str) -> CitedObjectReference:
        return CitedObjectReference(
            "awere-object",
            "sha256:" + "6" * 64,
            digest="sha256:" + "6" * 64,
            media_type=media_type,
            size=1,
        )

    read = document_reader(cast(Any, Objects(canonical_bytes(_checkpoint()))))
    payload = {"checkpoint": cited_object_document(owner(CHECKPOINT_MEDIA))}
    owned = journal_roots("run.checkpoint_published", payload, read=read)
    assert [role for role, _ in owned][:2] == ["checkpoint", "checkpoint"]
    assert ("component_snapshot", _SNAPSHOT) in owned
    assert [
        cited_object.digest
        for role, cited_object in owned
        if role == "component_snapshot"
    ] == [
        _SNAPSHOT.digest,
        _OWNED.digest,
    ]
    payload = {"checkpoint": cited_object_document(owner("application/json"))}
    with pytest.raises(ValueError, match="has media type 'application/json'"):
        journal_roots("run.checkpoint_published", payload, read=read)
    broken = document_reader(
        cast(Any, Objects(canonical_bytes(_checkpoint(version=4))))
    )
    payload = {"checkpoint": cited_object_document(owner(CHECKPOINT_MEDIA))}
    with pytest.raises(ValueError, match="version 4"):
        journal_roots("run.checkpoint_published", payload, read=broken)


def test_a_checkpoint_of_version_2_owns_its_trees_its_lists_and_what_they_name() -> (
    None
):
    """`awere.checkpoint` 2 (S7 7.11.1): one rule gives every closure."""
    from awere.base.canonical import canonical_bytes
    from awere.storage.record_roles import (
        DIRECTORY_TREE_MEDIA_TYPE,
        REPLAY_LIST_MEDIA_TYPE,
    )

    stored: dict[str, bytes] = {}

    def add(data: bytes, media_type: str) -> CitedObjectReference:
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        stored[digest] = data
        return CitedObjectReference(
            "awere-object", digest, digest=digest, media_type=media_type, size=len(data)
        )

    def plain(reference: CitedObjectReference) -> dict[str, object]:
        return {
            "digest": reference.digest,
            "size": reference.size,
            "media_type": reference.media_type,
        }

    def tree(path: str, data: bytes) -> tuple[CitedObjectReference, bytes]:
        node = {"kind": "file", "name": path, "mode": 0o644}
        node["object"] = plain(add(data, "application/octet-stream"))
        inner = {
            "format": "awere.directory-tree",
            "version": 1,
            "mode": 0o755,
            "nodes": [node],
        }
        below = add(canonical_bytes(inner), DIRECTORY_TREE_MEDIA_TYPE)
        document = {
            "format": "awere.directory-tree",
            "version": 1,
            "mode": 0o755,
            "nodes": [{"kind": "directory", "name": "sub", "tree": plain(below)}],
        }
        return add(canonical_bytes(document), DIRECTORY_TREE_MEDIA_TYPE), data

    state = add(
        canonical_bytes(
            {
                "format": "awere.framework-state",
                "version": 1,
                "components": {},
                "feed": [],
            }
        ),
        "application/vnd.awere.framework-state+json",
    )
    component_tree, _ = tree("a.txt", b"held by a component")
    package_tree, _ = tree("b.txt", b"held by a package")
    request = add(b"a request", "application/octet-stream")
    response = add(b"a response", "application/octet-stream")
    replay = {
        "format": "awere.replay-list",
        "version": 1,
        "tasks": [
            {
                "task": "t",
                "exchanges": [
                    {
                        "network": "1/3",
                        "source": "a",
                        "source_execution": "e",
                        "route": "example.org",
                        "authority": "https://example.org:443",
                        "request": {
                            "digest": "sha256:" + "8" * 64,
                            "method": "POST",
                            "target": "/",
                            "headers": [["host", "example.org"]],
                            "body": plain(request),
                        },
                        "response": {
                            "status": 200,
                            "headers": [],
                            "body": plain(response),
                        },
                        "outcome": "ok",
                        "code": None,
                        "interval": None,
                    }
                ],
            }
        ],
    }
    replay_list = add(canonical_bytes(replay), REPLAY_LIST_MEDIA_TYPE)
    checkpoint = _checkpoint(
        version=1,
        framework_state=cited_object_document(state),
        packages={"p": {"directories": {"cache": cited_object_document(package_tree)}}},
        components={
            "a": {
                "capture": "none",
                "snapshot": None,
                "entries": {},
                "directories": {"work": cited_object_document(component_tree)},
                "network": cited_object_document(replay_list),
            }
        },
    )
    owner = add(canonical_bytes(checkpoint), CHECKPOINT_MEDIA)

    class Objects:
        def get(self, cited_object: CitedObjectReference) -> bytes:
            assert cited_object.digest is not None
            return stored[cited_object.digest]

    owned = journal_roots(
        "run.checkpoint_published",
        {"checkpoint": cited_object_document(owner)},
        read=document_reader(cast(Any, Objects())),
    )
    assert {reference.digest for _, reference in owned} == set(stored)
    assert {"directory_tree", "replay_list"} <= {role for role, _ in owned}


def _trees(depth: int, *, twice: bool) -> tuple[dict[str, bytes], CitedObjectReference]:
    """`depth` trees one inside the other, each naming the one below once or twice."""
    from awere.base.canonical import canonical_bytes
    from awere.storage.record_roles import DIRECTORY_TREE_MEDIA_TYPE

    stored: dict[str, bytes] = {}

    def add(document: dict[str, object]) -> dict[str, object]:
        data = canonical_bytes(document)
        digest = "sha256:" + hashlib.sha256(data).hexdigest()
        stored[digest] = data
        return {
            "digest": digest,
            "size": len(data),
            "media_type": DIRECTORY_TREE_MEDIA_TYPE,
        }

    def tree(entries: list[dict[str, object]]) -> dict[str, object]:
        return {
            "format": "awere.directory-tree",
            "version": 1,
            "mode": 0o755,
            "nodes": entries,
        }

    below = add(tree([]))
    for _ in range(depth - 1):
        names = ("a", "b") if twice else ("a",)
        below = add(
            tree([{"name": n, "kind": "directory", "tree": below} for n in names])
        )
    top = cast(dict[str, Any], below)
    return stored, CitedObjectReference(
        "awere-object",
        top["digest"],
        digest=top["digest"],
        media_type=top["media_type"],
        size=top["size"],
    )


def _closure_of(stored: dict[str, bytes], top: CitedObjectReference) -> list[object]:
    from awere.storage.record_roles import DIRECTORY_TREE_DOCUMENT, document_roots

    class Objects:
        def get(self, cited_object: CitedObjectReference) -> bytes:
            assert cited_object.digest is not None
            return stored[cited_object.digest]

    reader = document_reader(cast(Any, Objects()))
    return list(document_roots(DIRECTORY_TREE_DOCUMENT, top, ValueError, reader))


def test_trees_owning_trees_are_followed_to_a_bounded_depth() -> None:
    from awere.schemas.documents import TREE_MAX_DEPTH

    stored, top = _trees(TREE_MAX_DEPTH, twice=False)
    assert len(_closure_of(stored, top)) == TREE_MAX_DEPTH - 1
    stored, top = _trees(TREE_MAX_DEPTH + 20, twice=False)
    with pytest.raises(ValueError, match="deeper"):
        _closure_of(stored, top)


def test_a_tree_that_many_trees_name_is_followed_once() -> None:
    """Two names per level over 150 levels would be 2**150 walks if every name were
    followed."""
    stored, top = _trees(150, twice=True)
    owned = _closure_of(stored, top)
    assert len(owned) == 2 * 149


def test_version_errors_are_found_by_their_mark_and_through_wrappers() -> None:
    from awere.base.versions import (
        find_version_error,
        version_error,
        version_fix,
        version_message,
    )
    from awere.runs.support import version_refusal
    from awere.storage.record_roles import require_version
    from awere.values.errors import StorageConflictError

    with pytest.raises(StorageConflictError) as caught:
        require_version("run.committed", 4, StorageConflictError)
    assert find_version_error(caught.value) is caught.value
    refusal = version_refusal(caught.value, "reading")
    assert refusal is not None
    assert refusal.refusal.why == version_message("awere.run.committed", 4)
    assert refusal.refusal.fix == version_fix("awere.run.committed")
    try:
        try:
            raise version_error("awere.run.committed", 2)
        except ValueError as inner:
            raise RuntimeError("could not read") from inner
    except RuntimeError as wrapper:
        assert version_refusal(wrapper, "reading") is not None
    assert (
        version_refusal(
            ValueError(version_message("awere.run.committed", 2)), "reading"
        )
        is None
    )
