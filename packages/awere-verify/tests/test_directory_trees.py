"""Directory trees must be restorable from either kind of export."""

from types import SimpleNamespace

import pytest

from awere_verify import canonical
from awere_verify.experiment_evidence import CheckpointFile
from awere_verify.run_objects import MEDIA, Closure
from awere_verify.wire import Invalid


@pytest.mark.parametrize("reader", ["run", "checkpoint"])
@pytest.mark.parametrize(
    "defect", ["name", "target", "absent", "depth", "entries", "paths"]
)
def test_export_readers_check_expanded_directory_validity(reader, defect):
    media = MEDIA["directory-tree"]
    docs = {}

    def add(nodes, present=True):
        doc = {"format": "awere.directory-tree", "version": 1, "nodes": nodes}
        if present:
            doc["mode"] = 0o700
        data = canonical.encode(doc)
        digest = canonical.digest_bytes(data)
        docs[digest] = doc
        ref = {"digest": digest, "size": len(data), "media_type": media}
        return ref

    def directory(name, tree):
        return {"name": name, "kind": "directory", "tree": tree}

    root = add([])
    if defect == "name":
        root = add([{"name": "\0C3\0A9", "kind": "socket"}])
    if defect == "target":
        root = add([{"name": "link", "kind": "link", "target": "a\0ff"}])
    if defect == "absent":
        root = add([directory("sub", add([], present=False))])
    if defect == "depth":
        for _ in range(200):
            root = add([directory("sub", root)])
    if defect in ("entries", "paths"):
        width = 255 if defect == "paths" else 1
        for _ in range(19 if defect == "entries" else 17):
            root = add([directory("a" * width, root), directory("b" * width, root)])

    root |= {"scheme": "awere-object", "locator": root["digest"]}
    with pytest.raises(Invalid, match="directory tree"):
        _read_evidence(reader, docs, [])(root, "directory-tree")


def _read_evidence(reader, docs, reads):
    def load(digest):
        reads.append(digest)
        return docs[digest]

    objects = {
        digest: {
            "digest": digest,
            "size": len(canonical.encode(doc)),
            "path": digest,
            "media_types": [MEDIA[doc["format"].removeprefix("awere.")]],
        }
        for digest, doc in docs.items()
    }
    visited = set()

    def visit(digest, kind):
        if (digest, kind) in visited:
            return False
        visited.add((digest, kind))
        return True

    index = SimpleNamespace(
        get=objects.get, own=lambda *_: None, visit=visit, insert=lambda _: None
    )
    if reader == "checkpoint":
        archive = SimpleNamespace(document=load, stored=str, infos=docs)
        export = CheckpointFile(archive, {"objects": list(objects.values())}, index)
    else:
        export = SimpleNamespace(
            objects=index, has=docs.__contains__, object_document=load
        )
    check = Closure(export, checkpoint=reader == "checkpoint")
    return lambda ref, kind: check.add(kind.replace("-", "_"), ref, kind)


def _evidence_object(docs, kind, **members):
    doc = dict(format="awere." + kind, version=1, **members)
    data = canonical.encode(doc)
    digest = canonical.digest_bytes(data)
    docs[digest] = doc
    return dict(digest=digest, size=len(data), media_type=MEDIA[kind])


def _cited(ref):
    return dict(ref, scheme="awere-object", locator=ref["digest"])


@pytest.mark.parametrize("reader", ["run", "checkpoint"])
def test_distinct_directory_roots_reuse_a_shared_subtree(reader):
    docs, reads = {}, []
    kind = "directory-tree"
    leaf = _evidence_object(docs, kind, nodes=[], mode=0o700)
    roots = [
        _evidence_object(
            docs, kind, mode=0o700, nodes=[dict(name=name, kind="directory", tree=leaf)]
        )
        for name in ("one", "two")
    ]
    read = _read_evidence(reader, docs, reads)
    for root in roots:
        read(_cited(root), kind)
    assert reads.count(leaf["digest"]) == 1


@pytest.mark.parametrize("reader", ["run", "checkpoint"])
@pytest.mark.parametrize(
    ("height", "mode", "reason"),
    [(1, None, "is absent"), (200, 0o700, "exceeds depth")],
)
def test_a_cached_root_is_checked_in_child_context(reader, height, mode, reason):
    docs, reads = {}, []
    kind = "directory-tree"
    leaf = _evidence_object(docs, kind, nodes=[], **({"mode": mode} if mode else {}))

    def parent(tree):
        return _evidence_object(
            docs,
            kind,
            mode=0o700,
            nodes=[dict(name="sub", kind="directory", tree=tree)],
        )

    for _ in range(height - 1):
        leaf = parent(leaf)
    root = parent(leaf)
    read = _read_evidence(reader, docs, reads)
    read(_cited(leaf), kind)
    with pytest.raises(Invalid, match=f"directory tree {reason}"):
        read(_cited(root), kind)
    assert reads.count(leaf["digest"]) == 1


@pytest.mark.parametrize("reader", ["run", "checkpoint"])
def test_snapshot_unknown_member_is_named(reader):
    docs = {}
    ref = _evidence_object(docs, "snapshot", entries={}, extra=True)
    with pytest.raises(Invalid, match=r"snapshot .*extra"):
        _read_evidence(reader, docs, [])(_cited(ref), "snapshot")


@pytest.mark.parametrize("reader", ["run", "checkpoint"])
@pytest.mark.parametrize("response", [True, 0, []])
def test_replay_list_response_must_be_null_or_an_object(reader, response):
    docs = {}
    digest = "sha256:" + "0" * 64
    exchange = dict(
        network="attempt-1/1",
        source="world",
        source_execution=None,
        route="api.test",
        authority="https://api.test:443",
        request=dict(digest=digest, method="GET", target="/", headers=[], body=None),
        response=response,
        outcome="ok",
        code=None,
        interval=None,
    )
    ref = _evidence_object(
        docs, "replay-list", tasks=[dict(task="1", exchanges=[exchange])]
    )
    with pytest.raises(Invalid, match=r"response"):
        _read_evidence(reader, docs, [])(_cited(ref), "replay-list")
