"""Reconstruct the owned run evidence from the role fields in S7 and S7B."""

import re
from typing import Any, cast

from . import canonical, records
from .wire import Invalid, form_check, ordered, require, validate_document

MEDIA = {
    kind: f"application/vnd.awere.{kind}+json"
    for kind in (
        "lock",
        "checkpoint",
        "framework-state",
        "snapshot",
        "directory-tree",
        "replay-list",
        "recording-list",
        "evidence",
    )
}
DIGEST_ONLY = {"awere.digest"}

# A role path uses [] for list elements and {} for map values. Only these
# positions own objects. In particular, a reference-shaped inline value does not.
METADATA = {
    "run": (
        ("lock", "lock", "lock"),
        ("checkpoint", "origin/source_checkpoint_object", "checkpoint"),
    ),
    "attempt": (
        ("lock", "lock", "lock"),
        ("checkpoint", "start/checkpoint", "checkpoint"),
    ),
}
JOURNAL = {
    "run.attempt_started": (("checkpoint", "start/checkpoint", "checkpoint"),),
    "run.checkpoint_published": (("checkpoint", "checkpoint", "checkpoint"),),
    "run.failed": (("log", "log", None),),
    "run.outputs_captured": (("directory_tree", "directories/{}", "directory-tree"),),
    "run.evidence": (("evidence", "record", None),),
}
CHECKPOINT = (
    ("checkpoint", "framework_state", "framework-state"),
    ("component_snapshot", "components/{}/snapshot", "snapshot"),
    ("directory_tree", "components/{}/directories/{}", "directory-tree"),
    ("replay_list", "components/{}/network", "replay-list"),
    ("directory_tree", "packages/{}/directories/{}", "directory-tree"),
)


def selected(value, path):
    """Yield the present values at a declared role path."""
    if not path:
        if value is not None:
            yield value
        return
    step, *tail = path
    if step == "[]":
        children = value if type(value) is list else ()
    elif type(value) is dict:
        children = value.values() if step == "{}" else (value.get(step),)
    else:
        return
    for item in children:
        yield from selected(item, tail)


def at_pointer(value, pointer, *, checkpoint=False):
    """Resolve an RFC 6901 pointer to a declared reference."""
    label = "checkpoint object pointer" if checkpoint else f"object pointer {pointer!r}"
    require(
        type(pointer) is str and (pointer == "" or pointer.startswith("/")),
        f"invalid {label}",
    )
    for token in pointer.split("/")[1:]:
        require(re.search(r"~(?![01])", token) is None, f"invalid {label}")
        token = token.replace("~1", "/").replace("~0", "~")
        if type(value) is dict and token in value:
            value = value[token]
            continue
        if type(value) is list and token.isascii() and token.isdecimal():
            # Checkpoint files accept decimal indexes with leading zeros.
            index = (token.lstrip("0") or "0") if checkpoint else token
            if (
                (index == "0" or not index.startswith("0"))
                and len(index) <= len(str(len(value)))
                and int(index) < len(value)
            ):
                value = value[int(index)]
                continue
        raise Invalid(f"{label} does not resolve")
    return value


def state_messages(state):
    """Messages that may own objects in a checkpoint framework state."""
    for component in state["components"].values():
        for field in ("pending", "held", "parked"):
            yield from component.get(field, [])
    yield from state["feed"]


SNAPSHOT = records.fields(
    format=records.enum("awere.snapshot"),
    version=records.pred(lambda value: type(value) is int and value == 1),
    entries=records.mapof(
        records.fields(
            kind=records.enum("json", "binary"), object=records.DIRECT_OBJECT
        )
    ),
)


def snapshot_objects(doc, label):
    form_check(SNAPSHOT, doc, f"snapshot {label}")
    return (entry["object"] for entry in doc["entries"].values())


def replay_bodies(doc, label):
    require(doc.get("format") == "awere.replay-list", f"{label}: invalid at /format")
    require("version" in doc, f"{label}: missing member at /version")
    version = doc["version"]
    if type(version) is not int or version != 1:
        detail = records.unsupported("awere.replay-list", version, "1")
        raise Invalid(f"{label} /version: {detail}")
    validate_document("replay-list-1.0", doc, label)
    for exchange in selected(doc, ("tasks", "[]", "exchanges", "[]")):
        for head in (exchange["request"], exchange["response"] or {}):
            if (body := head.get("body")) is not None:
                yield body


def _tree_text(text, limit):
    raw = re.sub(r"\x00([89A-F][0-9A-F])", lambda m: chr(0xDC00 + int(m[1], 16)), text)
    require("\0" not in raw, "directory tree has a malformed byte escape")
    raw = raw.encode("utf-8", "surrogateescape")
    canonical = "".join(
        f"\0{ord(c) - 0xDC00:02X}" if 0xDC80 <= ord(c) <= 0xDCFF else c
        for c in raw.decode("utf-8", "surrogateescape")
    )
    require(text == canonical, "directory tree has noncanonical text")
    require(0 < len(raw) <= limit, "directory tree has invalid text length")
    return raw


class DirectoryTrees:
    """Cache valid subtrees across an export and count every expanded occurrence."""

    def __init__(self, read, file):
        self.read, self.file = read, file
        self.summaries = {}

    def check(self, ref, depth=1):
        key = ref["digest"], ref["size"], ref["media_type"]
        require(depth <= 200, "directory tree exceeds depth 200")
        if key not in self.summaries:
            self.summaries[key] = self._summarize(self.read(ref), depth)
        count, paths, height, present = self.summaries[key]
        require(present or depth == 1, "directory tree is absent")
        require(depth + height <= 201, "directory tree exceeds depth 200")
        return count, paths, height

    def _summarize(self, doc, depth):
        validate_document("directory-tree-1.0", doc, "directory tree")
        nodes = doc["nodes"]
        present = "mode" in doc
        require(present or not nodes, "directory tree is absent")
        ordered([node["name"] for node in nodes], "directory tree names")
        count, paths, height = len(nodes), 0, 1
        for node in nodes:
            name = node["name"]
            raw = _tree_text(name, 255)
            require(
                raw not in (b".", b"..") and b"/" not in raw,
                "directory tree has an invalid name",
            )
            length = len(name.encode())
            paths += length
            if node["kind"] == "directory":
                children, child_paths, child_height = self.check(
                    node["tree"], depth + 1
                )
                count += children
                paths += child_paths + children * (length + 1)
                height = max(height, child_height + 1)
            elif node["kind"] == "file":
                self.file(node["object"])
            elif node["kind"] == "link":
                _tree_text(node["target"], 4095)
        require(
            count <= 1_000_000 and paths <= 256 << 20,
            "directory tree exceeds the entry or path-byte limit",
        )
        return count, paths, height, present


class Closure:
    """Collect and check every embedded and external reference by role."""

    def __init__(self, export, *, checkpoint=False):
        self.checkpoint = checkpoint
        self.export = export
        self.external = {}
        self.trees = DirectoryTrees(self._tree_document, self._tree_file)

    def _tree_document(self, ref):
        require(
            ref["media_type"] == MEDIA["directory-tree"],
            "wrong directory tree media type",
        )
        if "scheme" not in ref:
            self._tree_file(ref)
        return self.export.object_document(ref["digest"])

    def _tree_file(self, ref):
        self.add("directory_tree", ref, direct=True)

    def compare(self):
        for row in self.export.objects.values():
            digest = row["digest"]
            ownership = self.export.objects.ownership(digest)
            if ownership is None:
                self.export.fail(
                    "objects", f"object {digest} is not owned by a role field"
                )
            elif ownership != (row["media_types"], row["roles"]):
                detail = "media types or roles differ from the records"
                self.export.fail("objects", f"object {digest}: {detail}")
        if sorted(self.external) != [
            canonical.encode(ref) for ref in self.export.content["external_objects"]
        ]:
            self.export.fail("objects", "external objects differ from the role fields")

    def fields(self, source, paths, depth=0):
        for role, path, kind in paths:
            for ref in selected(source, path.split("/")):
                self.add(role, ref, kind, depth=depth)

    def journal(self, record, payload):
        self.fields(payload, JOURNAL.get(record, ()))
        if record in ("run.committed", "run.rejected"):
            for output in selected(payload, ("result", "outputs", "[]")):
                self.pointers("message", output)
        elif record == "run.evidence":
            ref = payload.get("record")
            form_check(records.CITED, ref, "evidence reference")
            if payload.get("object_pointers") and ref["scheme"] == "awere-object":
                value = self.export.object_document(ref["digest"])
                self.pointers("evidence", payload, value=value, separate=True)
        elif record == "run.network":
            for role, part in (
                ("network_request", "request"),
                ("network_response", "response"),
            ):
                for ref in selected(payload, (part, "body")):
                    if type(ref) is not dict or ref.keys() != DIGEST_ONLY:
                        self.add(role, ref, direct=True)

    def pointers(self, role, holder, *, value=None, separate=False):
        pointers = holder.get("object_pointers") if type(holder) is dict else None
        if pointers is None:
            return
        require(type(pointers) is list, f"{role} object pointers must be an array")
        if not separate:
            if "value_digest" in holder and "value" not in holder:
                return
            value = holder.get("value")
        for pointer in pointers:
            self.add(
                role,
                at_pointer(value, pointer, checkpoint=self.checkpoint),
                direct=True,
            )

    def add(self, role, ref, kind=None, *, direct=False, depth=0):
        label = f"{role} reference"
        form_check(records.DIRECT_OBJECT if direct else records.CITED, ref, label)
        digest, media = ref["digest"], ref["media_type"]
        require(MEDIA.get(kind, media) == media, f"{label} has wrong media type")
        if not direct and ref["scheme"] != "awere-object":
            require(kind is None, f"{role} structural object must be embedded")
            self.external[canonical.encode(ref)] = ref
            return
        require(
            direct or ref["locator"] == digest,
            f"{role} object locator differs from digest",
        )
        row = self.export.objects.get(digest)
        require(
            row is not None and self.export.has(row["path"]),
            f"{role} object {digest} is not embedded",
        )
        require(
            row["size"] == ref["size"], f"{role} object {digest} has a different size"
        )
        self.export.objects.own(digest, media, role)
        if kind == "directory-tree":
            self.trees.check(ref)
        elif kind is not None and self.export.objects.visit(digest, kind):
            require(depth < 204, "owned documents exceed the nesting limit")
            self.document(kind, digest, depth + 1)

    def document(self, kind, digest, depth):
        if kind == "lock":
            doc = self.export.lock(digest)
            require(doc is not None, f"lock {digest} is unreadable")
            for path in (("target", "recording"), ("recording",), ("cache",)):
                for ref in selected(doc, ("network", "routes", "{}", *path, "list")):
                    self.add(
                        "replay_list", ref, "recording-list", direct=True, depth=depth
                    )
            return
        doc = self.export.object_document(digest)
        if kind == "recording-list":
            tasks = [{"task": "1", "exchanges": doc}]
            doc = dict(format="awere.replay-list", version=1, tasks=tasks)
            kind = "replay-list"
        if not isinstance(doc, dict):
            raise Invalid(f"{kind} object {digest} is not a document")
        doc = cast(dict[str, Any], doc)
        if kind == "checkpoint":
            form_check(records.CHECKPOINT, doc, f"checkpoint {digest}")
            self.export.docs[digest] = doc
            live = {
                k
                for k, row in doc["cut"]["components"].items()
                if row["status"] in ("initializing", "live")
            }
            captures = doc["components"]
            if live != captures.keys() or any(
                (row["capture"] == "author") != (row["snapshot"] is not None)
                for row in captures.values()
            ):
                self.export.fail(
                    "records", f"object {digest}: incomplete snapshot coverage"
                )
            self.fields(doc, CHECKPOINT, depth)
        elif kind == "framework-state":
            form_check(records.FRAMEWORK_STATE, doc, f"framework state {digest}")
            self.export.docs[digest] = doc
            for holder in state_messages(doc):
                self.pointers("checkpoint", holder)
        elif kind == "snapshot":
            for ref in snapshot_objects(doc, digest):
                self.add("component_snapshot", ref, direct=True)
        elif kind == "replay-list":
            for body in replay_bodies(doc, digest):
                self.add("replay_list", body, direct=True)
