"""Cache releases and generate Python bindings for their schema documents."""

from __future__ import annotations

import fcntl
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from awere_sdk._authoring.framework import Awere
from awere_sdk._authoring.generate import generate_module
from awere_sdk._authoring.project import (
    Cached,
    Project,
    cached_documents,
    check_file,
    refusal,
    release_documents,
    write_edits,
)
from awere_sdk._refusal import Refusal, RefusalClass, Refused
from awere_sdk.canonical import JsonValue, parse_json_bytes

_HEADER = re.compile(
    r"^# awere-sdk: id=(?P<id>\S+) version=(?P<version>\S+) digest=(?P<digest>sha256:[0-9a-f]{64})$",
    re.MULTILINE,
)
_SCHEMA_ID = re.compile(r"(?P<id>[A-Za-z0-9][A-Za-z0-9_.:/-]*)@(?P<version>\d+\.\d+)")


@dataclass(frozen=True)
class Synced:
    changed: tuple[Path, ...]
    """Files written (or, with `check`, that would be written)."""
    cached: tuple[str, ...]


def module_name(schema_id: str, version: str) -> str:
    major, minor = version.split(".")
    stem = re.sub(r"[^A-Za-z0-9_]", "_", schema_id)
    if stem[0].isdigit():
        return _escaped_module_name(schema_id, version)
    return f"{stem}_v{major}_{minor}"


def _escaped_module_name(schema_id: str, version: str) -> str:
    escapes = {".": "_d", "-": "_h", "_": "_u", ":": "_c", "/": "_s"}
    identity = "".join(escapes.get(char, char) for char in schema_id)
    return f"_schema_{identity}_v{version.replace('.', '_')}"


def module_header(cached: Cached) -> str:
    return (
        f"# awere-sdk: id={cached.id} version={cached.version} digest={cached.digest}"
    )


def generated_text(cached: Cached) -> str:
    document = parse_json_bytes(cached.path.read_bytes())
    text = generate_module(
        [cast(JsonValue, document)], title=f"{cached.id} {cached.version}"
    )
    first, rest = text.split("\n", 1)
    return f"{first}\n{module_header(cached)}\n{rest}"


def _check_conflicts(
    stopped: str, incoming: list[Cached], held: dict[tuple[str, str], Cached]
) -> list[str]:
    conflicts: list[Refusal] = []
    added: list[str] = []
    for item in incoming:
        key = (item.id, item.version)
        before = held.get(key)
        if before is not None and before.digest != item.digest:
            conflicts.append(
                Refusal(
                    "schema_conflict",
                    stopped,
                    f"{item.id} {item.version} is cached with the digest {before.digest}, and"
                    f" the incoming release has {item.digest}",
                    "ask the publisher for a new version, or remove the cached release"
                    f" {before.release} if it was wrong",
                    RefusalClass.VALIDITY,
                )
            )
        elif before is None:
            held[key] = item
            added.append(f"{item.id}@{item.version}")
    if conflicts:
        raise Refused(*conflicts)
    return added


def _store_release(stage: Path, target: Path) -> None:
    if target.exists():
        return
    with tempfile.TemporaryDirectory(prefix=".cache-stage-", dir=target.parent) as temp:
        packed = Path(temp) / "release"
        shutil.copytree(stage, packed)
        packed.rename(target)


def _cache_sources(
    awere: Awere, sources: list[Path], cache: Path, stage: Path, *, check: bool
) -> tuple[list[Cached], list[str], list[Path]]:
    if not sources:
        return cached_documents(cache), [], []
    releases = []
    for index, source in enumerate(sources):
        stopped = f"putting the release {source} into the cache"
        packed = stage / str(index)
        _, document = awere.run(
            "release", "pack", source, "-o", packed, stopped=stopped
        )
        digest = document["digest"]
        if not isinstance(digest, str) or not re.fullmatch(
            "sha256:[0-9a-f]{64}", digest
        ):
            raise refusal(
                "awere_document_unsupported",
                stopped,
                "awere returned an invalid release digest",
                "use the matching awere release",
            )
        releases.append((source, packed, cache / digest.replace(":", "-", 1)))

    def place() -> tuple[list[Cached], list[str], list[Path]]:
        held = {(doc.id, doc.version): doc for doc in cached_documents(cache)}
        added: list[str] = []
        changed: list[Path] = []
        for source, packed, target in releases:
            added += _check_conflicts(
                f"putting the release {source} into the cache",
                release_documents(packed),
                held,
            )
            if not target.exists():
                changed.append(target)
        if not check:
            for _, packed, target in releases:
                _store_release(packed, target)
        return list(held.values()), added, changed

    if check:
        return place()
    cache.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(cache, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        return place()
    finally:
        os.close(descriptor)


def sync(
    project: Project,
    awere: Awere,
    cache: Path,
    *,
    wanted: list[str],
    sources: list[Path],
    check: bool,
) -> Synced:
    # Check project paths before writing even to a caller-selected cache.
    stopped = "syncing the project's schemas"
    check_file(project.root, project.external / "__init__.py", stopped)
    modules = sorted(project.external.glob("*.py"))
    for path in modules:
        check_file(project.root, path, stopped)
    if sources:
        with tempfile.TemporaryDirectory(prefix="awere-sdk-sync-") as temp:
            documents, added, changed = _cache_sources(
                awere, sources, cache, Path(temp), check=check
            )
            generated = _sync_bindings(project, modules, documents, wanted, check=check)
        return Synced(tuple([*(changed if check else []), *generated]), tuple(added))
    return Synced(
        tuple(
            _sync_bindings(
                project, modules, cached_documents(cache), wanted, check=check
            )
        ),
        (),
    )


def _sync_bindings(
    project: Project,
    modules: list[Path],
    documents: list[Cached],
    wanted: list[str],
    *,
    check: bool,
) -> list[Path]:
    stopped = "syncing the project's schemas"
    changed: list[Path] = []
    by_key = {(c.id, c.version): c for c in documents}
    requested: dict[tuple[str, str], str | None] = {}
    for text in wanted:
        match = _SCHEMA_ID.fullmatch(text)
        if match is None:
            raise refusal(
                "schema_not_cached",
                stopped,
                f"{text!r} is not ID@MAJOR.MINOR",
                "name a schema as id@version, for example bob.chess.move@1.0",
            )
        requested[(match["id"], match["version"])] = None
    external = project.external
    init = external / "__init__.py"
    edits: dict[Path, str] = {}
    existing: dict[tuple[str, str], Path] = {}
    occupied: set[Path] = set()
    for path in modules:
        occupied.add(path)
        header = _HEADER.search(path.read_text(encoding="utf-8"))
        if header is not None:
            key = (header["id"], header["version"])
            existing[key] = path
            requested[key] = header["digest"]
    for (schema_id, version), recorded in sorted(requested.items()):
        key = (schema_id, version)
        path = existing.get(key)
        if path is None:
            path = external / f"{module_name(schema_id, version)}.py"
            if path in occupied:
                path = external / f"{_escaped_module_name(schema_id, version)}.py"
            if path in occupied:
                raise refusal(
                    "destination_not_empty",
                    stopped,
                    f"{path} is occupied by a different module",
                    "move the module aside and run schema sync again",
                )
            occupied.add(path)
        found = by_key.get(key)
        if found is None:
            raise refusal(
                "schema_not_cached",
                stopped,
                f"the cache does not hold {schema_id} {version}",
                "put its release into the cache: awere-sdk schema sync --from"
                " RELEASE_DIR",
            )
        if recorded is not None and recorded != found.digest:
            raise Refused(
                Refusal(
                    "schema_conflict",
                    stopped,
                    f"src/{project.package}/external/{path.name}"
                    f" was generated from {schema_id} {version} with the digest"
                    f" {recorded}; the cache holds {found.digest}. A published"
                    " (id, version) never changes",
                    "ask the publisher for a new version, or delete the module if the"
                    " old document was wrong",
                    RefusalClass.VALIDITY,
                )
            )
        text = generated_text(found)
        current = path.read_text(encoding="utf-8") if path.exists() else None
        if current != text:
            changed.append(path)
            edits[path] = text
    if edits and not check:
        if not init.exists():
            edits[init] = (
                '"""Generated modules of others\' schemas (`awere-sdk schema sync`). Do not edit."""\n'
            )
        write_edits(project.root, edits, stopped)
    return changed
