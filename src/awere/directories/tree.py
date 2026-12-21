"""The stored tree, the place of a directory, and the rules that both directions share.

An `awere.directory-tree` is one directory: its mode and its entries sorted by name, a
subdirectory named by the digest of its own tree (S7 7.11.1). A tree with no mode is
a directory that did not exist at the cut, so that one that an agent removed does not
come back from the package's data. The code here and in `restore` and `tree_tar` works on
a checked hierarchy. Only reader output flattens it to `/`-joined paths.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol, cast

from awere.base.canonical import JsonValue, canonical_bytes, require_canonical_json
from awere.schemas.documents import (
    DIRECTORY_TREE_FORMAT,
    DIRECTORY_TREE_VERSION,
    TREE_MAX_DEPTH,
    TREE_MAX_ENTRIES,
    TREE_MAX_PATH_BYTES,
    TREE_ROOT,
    name_bytes,
    name_display,
    read_document,
    tree_problem,
)
from awere.values.common import CitedObjectReference
from awere.values.storage import ObjectStore

TREE_MEDIA_TYPE = "application/vnd.awere.directory-tree+json"
"""`DIRECTORY_TREE_MEDIA_TYPE` of the role registry, which this unit does not import."""
FILE_MEDIA_TYPE = "application/octet-stream"
OBJECT_SCHEME = "awere-object"
MAX_LINK_HOPS = 40
CAPTURE_REFUSED = "directory_capture_refused"
CAPTURE_TORN = "capture_torn"
RESTORE_REFUSED = "directory_restore_refused"


type Node = Mapping[str, JsonValue]


class DirectoryRefused(ValueError):
    """A directory or a tree that the rules refuse: `code` says which side."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code


class Publisher(Protocol):
    """What a capture needs of a store: an object may be larger than memory."""

    def put(
        self, data: bytes, *, media_type: str | None = None
    ) -> CitedObjectReference: ...

    def holds(self, cited_object: CitedObjectReference) -> bool: ...

    def writer(self, *, media_type: str | None = None) -> Writer: ...


class Writer(Protocol):
    def write(self, data: bytes) -> None: ...

    def commit(
        self, *, digest: str | None = None, size: int | None = None
    ) -> CitedObjectReference: ...

    def abort(self) -> None: ...


@dataclass(frozen=True, slots=True)
class Place:
    """Where a declared directory is on the host. `anchor` is a directory of the
    framework's, which a sandbox can use but not replace, because it is a mount there or
    its parent; `parts`, which the agent controls, are walked from it, never followed."""

    anchor: Path
    parts: tuple[str, ...]


def place_of(
    declared: str, working: Path, attempt: Path, writable: Mapping[str, str]
) -> Place:
    """The place of a declared snapshot directory: `writable` gives the name below
    `attempt` of each absolute `rw` mount. The manifest puts an absolute directory at or
    below one of them."""
    if not declared.startswith("/"):
        return Place(working, tuple(declared.split("/")))
    for mount, name in writable.items():
        if declared == mount or declared.startswith(mount + "/"):
            below = declared.removeprefix(mount).strip("/")
            return Place(attempt / name, tuple(below.split("/")) if below else ())
    raise DirectoryRefused(
        CAPTURE_REFUSED,
        f"the snapshot directory {declared} lies below no absolute rw data mount",
    )


def reference_document(reference: CitedObjectReference) -> dict[str, JsonValue]:
    return {
        "digest": cast(str, reference.digest),
        "size": cast(int, reference.size),
        "media_type": cast(str, reference.media_type),
    }


def store_directory(
    objects: ObjectStore | Publisher, mode: int | None, entries: Sequence[Node]
) -> CitedObjectReference:
    """Store the tree of one directory: its `mode` (None: it did not exist) and its
    `entries`, which are sorted here by name. A subdirectory's entry holds the reference
    of its own tree, so that an unchanged subdirectory is the same object."""
    document: dict[str, object] = {
        "format": DIRECTORY_TREE_FORMAT,
        "version": DIRECTORY_TREE_VERSION,
        "nodes": sorted(entries, key=lambda entry: cast(str, entry["name"])),
    }
    if mode is not None:
        document["mode"] = mode
    return objects.put(canonical_bytes(document), media_type=TREE_MEDIA_TYPE)


def raw_name(name: str) -> bytes:
    """The bytes of a name or link target that a checked tree holds."""
    raw = name_bytes(name)
    assert raw is not None
    return raw


def _tree_refused(path: str, what: str) -> DirectoryRefused:
    return DirectoryRefused(RESTORE_REFUSED, f"{name_display(path)!r} {what}")


@dataclass(frozen=True, slots=True)
class Directory:
    """A checked directory, sharing unchanged subtrees without retaining full paths."""

    mode: int | None
    entries: Sequence[Node]
    children: Mapping[str, Directory]

    def __bool__(self) -> bool:
        return self.mode is not None

    def nodes(self, path: str = TREE_ROOT) -> Iterator[Node]:
        """Yield flat nodes for readers, retaining only the current path."""
        if self.mode is None:
            return
        yield {"path": path, "kind": "directory", "mode": self.mode}
        for entry in self.entries:
            name = cast(str, entry["name"])
            child = name if path == TREE_ROOT else f"{path}/{name}"
            if entry["kind"] == "directory":
                yield from self.children[name].nodes(child)
            else:
                yield {**{k: v for k, v in entry.items() if k != "name"}, "path": child}


class PathBudget:
    """The UTF-8 bytes of all escaped, root-relative entry paths, including `/`."""

    def __init__(self, code: str) -> None:
        self.code = code
        self.spent = 0

    def spend(self, length: int) -> None:
        self.check(length)
        self.spent += length

    def check(self, length: int) -> None:
        """Refuse an upcoming allocation before retaining its path text."""
        if self.spent + length > TREE_MAX_PATH_BYTES:
            raise DirectoryRefused(
                self.code,
                f"the tree's path text takes more than {TREE_MAX_PATH_BYTES} bytes",
            )


def read_hierarchy(objects: ObjectStore, reference: CitedObjectReference) -> Directory:
    """Check all documents and expanded entry/path limits before exposing a hierarchy.

    Each distinct document is read once, but each occurrence of a shared subtree counts
    toward the limits. The root is excluded from both the entry and path-byte counts.
    No flat paths are built during validation, including for an over-budget tree.
    """
    documents: dict[str, tuple[int, Directory]] = {}
    budget = PathBudget(RESTORE_REFUSED)
    entries = 0

    def directory_of(cited: CitedObjectReference, depth: int) -> Directory:
        if depth > TREE_MAX_DEPTH:
            raise _tree_refused("tree", f"is deeper than {TREE_MAX_DEPTH} levels")
        if cited.media_type != TREE_MEDIA_TYPE:
            raise _tree_refused("tree", "is not a directory tree")
        key = str(cited.digest)
        if key not in documents:
            try:
                raw = objects.get_document(cited)
                document = read_document(
                    DIRECTORY_TREE_FORMAT, require_canonical_json(raw)
                )
            except ValueError as error:
                raise DirectoryRefused(RESTORE_REFUSED, str(error)) from None
            problem = tree_problem(document)
            if problem is not None:
                raise DirectoryRefused(RESTORE_REFUSED, problem)
            # Store the document before descending: a cycle still meets the depth bound.
            documents[key] = (
                len(raw),
                Directory(
                    cast(int | None, document.get("mode")),
                    cast(list[Node], document["nodes"]),
                    {},
                ),
            )
        size, directory = documents[key]
        if cited.size != size:
            raise _tree_refused(
                "tree", "citation size differs from the directory document"
            )
        return directory

    def walk(cited: CitedObjectReference, prefix: int, depth: int) -> Directory:
        nonlocal entries
        directory = directory_of(cited, depth)
        if directory.mode is None and depth > 1:
            raise _tree_refused("tree", "is a subdirectory that did not exist")
        children = cast(dict[str, Directory], directory.children)
        for entry in directory.entries:
            entries += 1
            if entries > TREE_MAX_ENTRIES:
                raise DirectoryRefused(
                    RESTORE_REFUSED,
                    f"the tree holds more than {TREE_MAX_ENTRIES} entries",
                )
            name = cast(str, entry["name"])
            length = prefix + len(name.encode("utf-8"))
            budget.spend(length)
            if entry["kind"] == "directory":
                children[name] = walk(
                    _cited(cast(Mapping[str, object], entry["tree"])),
                    length + 1,
                    depth + 1,
                )
        return directory

    return walk(reference, 0, 1)


def read_tree(objects: ObjectStore, reference: CitedObjectReference) -> list[Node]:
    """The checked flat nodes of a tree for reader output, root first.

    Raises:
        DirectoryRefused: invalid documents, depth, entry or path-byte limits
            (`directory_restore_refused`).
        ObjectIntegrityError, ObjectNotFoundError: the store cannot give it.
    """
    return list(read_hierarchy(objects, reference).nodes())


def display_nodes(nodes: Iterable[Node]) -> list[Node]:
    """The nodes with each escape of a path as people read it (`\\xE9`)."""
    return [
        {
            **node,
            "path": name_display(cast(str, node["path"])),
            **(
                {"target": name_display(cast(str, node["target"]))}
                if node["kind"] == "link"
                else {}
            ),
        }
        for node in nodes
    ]


def _cited(data: Mapping[str, object]) -> CitedObjectReference:
    digest = cast(str, data["digest"])
    return CitedObjectReference(
        OBJECT_SCHEME,
        digest,
        digest=digest,
        media_type=cast(str, data["media_type"]),
        size=cast(int, data["size"]),
    )


def object_of(node: Node) -> CitedObjectReference:
    """The reference that a file node holds."""
    return _cited(cast(Mapping[str, object], node["object"]))


class _Outward(ValueError):
    pass


def _outward(
    lookup: Callable[[Sequence[str]], str | None], path: Sequence[str], target: str
) -> str | None:
    """Why the link at `path` leaves its tree, or None. The target is resolved from the
    link's directory as the kernel would, through the tree's other links; an absolute
    target, a `..` above the root and a chain of more than `MAX_LINK_HOPS` count as
    outward. A target that does not exist stays inside."""
    hops = [0]

    def resolve(parts: list[str], text: str) -> list[str]:
        if text.startswith("/"):
            raise _Outward(f"its target {text!r} is an absolute path")
        current = list(parts)
        for name in text.split("/"):
            if name in ("", "."):
                continue
            if name == "..":
                if not current:
                    raise _Outward(f"{text!r} climbs above the directory")
                current.pop()
                continue
            current.append(name)
            through = lookup(current)
            if through is not None:
                hops[0] += 1
                if hops[0] > MAX_LINK_HOPS:
                    raise _Outward(f"it is a chain of more than {MAX_LINK_HOPS} links")
                current = resolve(current[:-1], through)
        return current

    try:
        resolve(list(path[:-1]), target)
    except _Outward as outward:
        return str(outward)
    return None


def refuse_outward(nodes: Iterable[Node], *, sandboxed: bool, code: str) -> None:
    """Outward links are refused in `debug` and kept at L2: without a
    sandbox, a restored link could redirect the component's writes on the host."""
    if sandboxed:
        return
    links = {
        cast(str, node["path"]): cast(str, node["target"])
        for node in nodes
        if node["kind"] == "link"
    }
    for path in sorted(links):
        problem = _outward(
            lambda parts: links.get("/".join(parts)), path.split("/"), links[path]
        )
        if problem is not None:
            raise DirectoryRefused(
                code,
                f"the link {path!r} leaves the directory: {problem}; without a sandbox"
                " a snapshot keeps only links that stay inside it",
            )


def refuse_outward_hierarchy(
    directory: Directory, *, sandboxed: bool, code: str
) -> None:
    """Check links directly in the hierarchy without collecting their full paths."""
    if sandboxed:
        return
    indices: dict[int, dict[str, str]] = {}

    def lookup(parts: Sequence[str]) -> str | None:
        current = directory
        for part in parts[:-1]:
            child = current.children.get(part)
            if child is None:
                return None
            current = child
        key = id(current)
        if key not in indices:
            indices[key] = {
                cast(str, node["name"]): cast(str, node["target"])
                for node in current.entries
                if node["kind"] == "link"
            }
        return indices[key].get(parts[-1])

    def walk(current: Directory, parts: tuple[str, ...]) -> None:
        for node in current.entries:
            name = cast(str, node["name"])
            child = (*parts, name)
            if node["kind"] == "directory":
                walk(current.children[name], child)
            elif node["kind"] == "link":
                problem = _outward(lookup, child, cast(str, node["target"]))
                if problem is not None:
                    raise DirectoryRefused(
                        code,
                        f"the link {name_display('/'.join(child))!r} leaves the directory: {problem}; without a sandbox"
                        " a snapshot keeps only links that stay inside it",
                    )

    walk(directory, ())


__all__ = [
    "CAPTURE_REFUSED",
    "CAPTURE_TORN",
    "FILE_MEDIA_TYPE",
    "RESTORE_REFUSED",
    "TREE_MEDIA_TYPE",
    "TREE_ROOT",
    "DirectoryRefused",
    "Directory",
    "PathBudget",
    "read_hierarchy",
    "Node",
    "Place",
    "Publisher",
    "object_of",
    "place_of",
    "read_tree",
    "display_nodes",
    "raw_name",
    "reference_document",
    "refuse_outward",
    "refuse_outward_hierarchy",
    "store_directory",
]
