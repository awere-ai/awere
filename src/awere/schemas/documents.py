"""The documents that a built-in schema describes in full, and the limits and name
escaping of directory trees that their readers and writers share (`TREE_*`,
`name_text`, `name_display`; S7 7.11.1).

Each document is read by `read_document`, which checks its format, version and form.
What each one means, and who writes it, is in the specification; a directory tree and
a replay list are owned by checkpoints (`awere.storage.record_roles`).
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any, cast

from awere.base.canonical import JsonValue
from awere.base.schema import Schema, ValidationError, Version, validate
from awere.base.versions import check_version
from awere.schemas.builtin import builtin_schema

DIRECTORY_TREE_FORMAT = "awere.directory-tree"
DIRECTORY_TREE_VERSION = 1
REPLAY_LIST_FORMAT = "awere.replay-list"
REPLAY_LIST_VERSION = 1
NETWORK_PACKAGE_FORMAT = "awere.network-package"
NETWORK_PACKAGE_VERSION = 1
CONTAINMENT_REPORT_FORMAT = "awere.containment-report"
CONTAINMENT_REPORT_VERSION = 1
TREE_ROOT = "."
"""The path of a tree's own directory in the flat form of `awere.directories.tree`. A
tree with no mode is a directory that did not exist."""
TREE_MAX_DEPTH = 200
"""How deep a captured directory goes: a walk holds a descriptor for each level, and
trees that own trees are followed no deeper."""
TREE_MAX_ENTRIES = 1_000_000
"""How many entries the trees of one captured directory hold together. Trees name their
subtrees by digest, so that a hostile tree could name one subtree many times. The root
is excluded; each occurrence of every child entry counts."""
TREE_MAX_PATH_BYTES = 256 * 1024 * 1024
"""Total UTF-8 bytes of escaped root-relative paths, separators included, root excluded."""
TREE_MAX_NAME = 255
TREE_MAX_TARGET = 4095
TREE_MODE_BITS = 0o777
"""The permission bits of a node. Setuid, setgid and sticky have no place in a tree."""

_VERSIONS: Mapping[str, int] = {
    DIRECTORY_TREE_FORMAT: DIRECTORY_TREE_VERSION,
    REPLAY_LIST_FORMAT: REPLAY_LIST_VERSION,
    NETWORK_PACKAGE_FORMAT: NETWORK_PACKAGE_VERSION,
    CONTAINMENT_REPORT_FORMAT: CONTAINMENT_REPORT_VERSION,
}


def read_document(format_id: str, document: object) -> dict[str, JsonValue]:
    """`document`, checked as a document of `format_id`.

    Raises:
        ValueError: The document is not of this format and version, or not of its form.
    """
    highest = _VERSIONS[format_id]
    check_version(document, format_id, highest=highest)
    schema = cast(Schema, builtin_schema(format_id, Version(highest, 0)))
    try:
        result = cast(dict[str, Any], validate(schema, cast(JsonValue, document)))
        if format_id == REPLAY_LIST_FORMAT:
            for i, task in enumerate(result["tasks"]):
                for j, exchange in enumerate(task["exchanges"]):
                    path = f"/tasks/{i}/exchanges/{j}"
                    # The schema already checks Request. Its body and the
                    # nullable Response are declared as any.
                    _check_body_and_headers(
                        schema, exchange["request"], path + "/request"
                    )
                    if exchange["response"] is not None:
                        check_http_head("response", exchange["response"], path=path)
        return result
    except ValidationError as error:
        raise ValueError(f"{format_id}: {error}") from None


def check_http_head(
    side: str, value: object, *, path: str = "", allow_digest: bool = False
) -> None:
    """Check a non-null network head against the replay list form (S7B 7B.4)."""
    schema = builtin_schema(REPLAY_LIST_FORMAT, Version(REPLAY_LIST_VERSION, 0))
    assert schema is not None
    path += "/" + side
    try:
        head = validate(schema, cast(JsonValue, value), side.capitalize())
    except ValidationError as error:
        raise ValidationError(path + error.pointer, error.reason) from None
    _check_body_and_headers(schema, cast(dict[str, Any], head), path, allow_digest)


def _check_body_and_headers(
    schema: Schema, head: dict[str, Any], path: str, allow_digest: bool = False
) -> None:
    for i, pair in enumerate(head["headers"]):
        for j, text in enumerate(pair):
            if any(ord(c) > 255 for c in text):
                raise ValidationError(
                    f"{path}/headers/{i}/{j}", "expected Latin-1 text"
                )
    body = head["body"]
    if body is None:
        return
    try:
        if allow_digest and isinstance(body, dict) and body.keys() == {"awere.digest"}:
            path += "/body/awere.digest"
            validate(schema, body["awere.digest"], "Digest")
        else:
            path += "/body"
            validate(schema, body, "ObjectRef")
    except ValidationError as error:
        raise ValidationError(path + error.pointer, error.reason) from None


def _encoded(text: str) -> bytes | None:
    try:
        return text.encode("utf-8")
    except UnicodeEncodeError:
        return None


_ESCAPED = re.compile(r"\x00([0-9A-F]{2})")


def name_text(raw: bytes) -> str:
    """The name of a directory entry as a tree holds it: the bytes as UTF-8, and each
    byte that is not part of valid UTF-8 as U+0000 and two uppercase hex digits. Nothing
    else is escaped, because a POSIX name holds no NUL; a name is not normalised."""
    text = raw.decode("utf-8", "surrogateescape")
    if text.isascii():
        return text
    return "".join(
        f"\0{ord(char) - 0xDC00:02X}" if "\udc80" <= char <= "\udcff" else char
        for char in text
    )


def name_bytes(name: str) -> bytes | None:
    """The bytes of a name of `name_text`, or None when `name` is not the one form that
    `name_text` gives (an escape of a byte that valid UTF-8 would take, a lowercase hex
    digit, a lone surrogate)."""
    first, *escaped = name.split("\0")
    raw = bytearray()
    for index, part in enumerate((first, *escaped)):
        if index:
            digits = part[:2]
            if _ESCAPED.fullmatch("\0" + digits) is None:
                return None
            raw.append(int(digits, 16))
            part = part[2:]
        encoded = _encoded(part)
        if encoded is None:
            return None
        raw += encoded
    return bytes(raw) if name_text(bytes(raw)) == name else None


def name_display(name: str) -> str:
    """A name or a path of a tree for people: each escape as `\\xE9`."""
    return _ESCAPED.sub(r"\\x\1", name)


def _name_problem(name: str) -> str | None:
    raw = name_bytes(name)
    if raw is None or name in ("", ".", "..") or b"/" in raw or b"\0" in raw:
        return "is not a name of UTF-8 text and escaped bytes"
    if len(raw) > TREE_MAX_NAME:
        return f"has a name of more than {TREE_MAX_NAME} bytes"
    return None


def _node_problem(node: Mapping[str, JsonValue]) -> str | None:
    problem = _name_problem(cast(str, node["name"]))
    if problem is not None:
        return problem
    if node["kind"] in ("fifo", "file") and cast(int, node["mode"]) > TREE_MODE_BITS:
        return "has a mode beyond the permission bits"
    if node["kind"] == "link":
        target = cast(str, node["target"])
        encoded = name_bytes(target)
        if not encoded or b"\0" in encoded or len(encoded) > TREE_MAX_TARGET:
            return "has a target that is no link text"
    return None


def tree_problem(document: Mapping[str, JsonValue]) -> str | None:
    """Why a document of `read_document`'s form is not a directory that a capture could
    have written, or None. A tree comes from a checkpoint that may have been imported,
    so nothing in it is trusted. The entries are sorted by name, each name once, and
    each name is one normal name. A directory that did not exist has no mode and no
    entries. The subtrees are other documents, which a reader checks in turn
    (`TREE_MAX_DEPTH` levels).
    """
    mode = document.get("mode")
    nodes = cast(list[Mapping[str, JsonValue]], document["nodes"])
    if mode is None and nodes:
        return "a directory that did not exist has entries"
    if mode is not None and cast(int, mode) > TREE_MODE_BITS:
        return "the directory has a mode beyond the permission bits"
    names = [cast(str, node["name"]) for node in nodes]
    if len(set(names)) != len(names) or names != sorted(names):
        return "the entries are not sorted by name, each name once"
    for node, name in zip(nodes, names, strict=True):
        problem = _node_problem(node)
        if problem is not None:
            return f"the entry {name_display(name)!r} {problem}"
    return None
