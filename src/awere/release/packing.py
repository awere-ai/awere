"""Stage and publish packed releases."""

from __future__ import annotations

import errno
import fcntl
import filecmp
import logging
import os
import shutil
import stat
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast

from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.base.schema_package import (
    SCHEMAS_DIRECTORY,
    VECTORS_DIRECTORY,
)
from awere.base.tar import open_regular
from awere.package.inspection import is_development
from awere.package.pack import pack as pack_component
from awere.release.manifest import (
    COMPONENTS,
    FILE,
    read_manifest,
)
from awere.release.reader import (
    Component,
    Release,
    checks_for_schemas,
    component_paths,
    require_valid_schemas,
    schema_index,
    verify,
    verify_component,
)
from awere.schemas.package import (
    PackageCheck,
    check_release_schemas,
)

_STAGE_PREFIX = ".awere-release-"
_STAGE_MARKER = ".awere-stage"
_STAGE_OWNER = b"awere release staging\n"


@contextmanager
def _directory_lock(directory: Path, operation: int = fcntl.LOCK_EX) -> Iterator[int]:
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        fcntl.flock(descriptor, operation)
        yield descriptor
    finally:
        os.close(descriptor)


def _remove_stage(stage: Path) -> None:
    # Keep the ownership marker until the release is gone so a later pack can retry.
    release = stage / "release"
    if os.path.lexists(release):
        shutil.rmtree(release)
    (stage / _STAGE_MARKER).unlink(missing_ok=True)
    stage.rmdir()


def _remove_stale_stages(source: Path, target: Path) -> None:
    for stage in target.parent.glob(f"{_STAGE_PREFIX}*"):
        if stage == target or stage == source or stage in source.parents:
            continue
        try:
            with _directory_lock(stage, fcntl.LOCK_EX | fcntl.LOCK_NB) as directory:
                entries = set(os.listdir(directory))
                if _STAGE_MARKER not in entries or entries - {_STAGE_MARKER, "release"}:
                    continue
                marker = os.open(
                    _STAGE_MARKER,
                    os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                    dir_fd=directory,
                )
                try:
                    owned = (
                        stat.S_ISREG(os.fstat(marker).st_mode)
                        and os.read(marker, len(_STAGE_OWNER) + 1) == _STAGE_OWNER
                    )
                finally:
                    os.close(marker)
                if owned and os.path.samestat(stage.lstat(), os.fstat(directory)):
                    _remove_stage(stage)
        except OSError as error:
            if error.errno not in {
                errno.ENOENT,
                errno.ENOTDIR,
                errno.ELOOP,
                errno.EAGAIN,
            }:
                logging.getLogger(__name__).warning(
                    "could not remove stale stage %s: %s", stage, error
                )


@contextmanager
def _staging(source: Path, target: Path) -> Iterator[Path]:
    """Hold the stage lock from creation through cleanup."""
    parent = target.parent
    parent.mkdir(parents=True, exist_ok=True)
    _remove_stale_stages(source, target)
    while True:
        stage = Path(tempfile.mkdtemp(prefix=_STAGE_PREFIX, dir=parent))
        with ExitStack() as lock:
            # A concurrent cleanup can win the lock just after mkdir.
            try:
                descriptor = lock.enter_context(_directory_lock(stage))
            except FileNotFoundError:
                continue
            if os.fstat(descriptor).st_nlink == 0:
                continue
            try:
                with (stage / _STAGE_MARKER).open("xb") as marker:
                    marker.write(_STAGE_OWNER)
                yield stage
            finally:
                _remove_stage(stage)
            return


def _publish(source: Path, out: Path, write: Callable[[Path], Release]) -> Release:
    stopped = f"writing a release to {out}"
    if out.is_symlink() or (out.exists() and (not out.is_dir() or any(out.iterdir()))):
        refuse(
            "destination_not_empty",
            stopped,
            f"{out} is occupied",
            "name a new or empty directory",
        )
    # Check before creating a stage, including when a destination parent is a link.
    target = out.resolve()
    original = source.resolve()
    if target == original or original in target.parents or target in original.parents:
        refuse(
            "release_invalid",
            stopped,
            "the output overlaps the input",
            "name a separate output directory",
        )
    try:
        with _staging(original, target) as temp:
            stage = temp / "release"
            written = write(stage)
            stage.rename(target)
        return Release(
            out,
            written.manifest,
            {
                name: Component(
                    out / item.path.relative_to(stage),
                    item.digest,
                    item.manifest,
                    item.layout,
                )
                for name, item in written.components.items()
            },
            # Callers of pack use the same paths as the reader.
            _relocate_schemas(written.schemas, out),
        )
    except OSError as error:
        refuse(
            "release_invalid",
            stopped,
            str(error),
            "repair the input or name a writable output directory",
        )


def _relocate_schemas(checked: PackageCheck, out: Path) -> PackageCheck:
    return replace(
        checked,
        directory=out,
        documents=tuple(
            replace(doc, path=out / doc.path.relative_to(checked.directory))
            for doc in checked.documents
        ),
    )


def _copy(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with open_regular(source) as stream, destination.open("wb") as output:
        shutil.copyfileobj(stream, output)


def _copy_component(source: Component, destination: Path) -> None:
    for relative in source.layout.names:
        _copy(source.path / relative, destination / relative)


def _link_bundles(components: dict[str, Component]) -> None:
    candidates: dict[int, list[Path]] = {}
    for item in components.values():
        bundle = item.path / item.layout.bundle
        bundle.chmod(0o444)
        peers = candidates.setdefault(bundle.stat().st_size, [])
        match = next(
            (peer for peer in peers if filecmp.cmp(peer, bundle, shallow=False)), None
        )
        if match is None:
            peers.append(bundle)
            continue
        link = bundle.with_name(".bundle-link")
        try:
            os.link(match, link)
        except OSError as error:
            if error.errno not in {
                errno.EXDEV,
                errno.EPERM,
                errno.EACCES,
                errno.EMLINK,
                errno.ENOTSUP,
            }:
                raise
            continue
        link.replace(bundle)


def _write_index(stage: Path, manifest: dict[str, JsonValue]) -> Release:
    stopped = f"packing the release {stage}"
    # Check the published copies, including the bytes of previously packed inputs.
    (stage / FILE).write_bytes(canonical_bytes(manifest))
    components = {
        name: verify_component(path, stopped)
        for name, path in component_paths(stage).items()
    }
    required = set().union(*(item.required_schemas for item in components.values()))
    checked = check_release_schemas(stage, cast(str, manifest["name"]), required)
    require_valid_schemas(checked)
    index = {name: {"digest": item.digest} for name, item in components.items()}
    document: dict[str, JsonValue] = {
        **manifest,
        "components": index,
        "schemas": schema_index(checked),
    }
    (stage / FILE).write_bytes(canonical_bytes(document))
    _link_bundles(components)
    return Release(stage, document, components, checked)


def _copy_release_schemas(checked: PackageCheck, stage: Path) -> None:
    for item in checked.documents:
        path = item.path.relative_to(checked.directory)
        _copy(item.path, stage / path)
        vectors = (
            checked.directory / VECTORS_DIRECTORY / path.relative_to(SCHEMAS_DIRECTORY)
        )
        if vectors.is_file():
            _copy(
                vectors, stage / VECTORS_DIRECTORY / path.relative_to(SCHEMAS_DIRECTORY)
            )


def pack(directory: Path, out: Path, *, compress: bool = False) -> Release:
    """Pack the source release, preserving existing packages and schema bytes."""
    manifest = read_manifest(directory)
    stopped = f"packing the release {directory}"
    try:
        original = verify(directory) if "components" in manifest else None
        if original is None:
            paths = component_paths(directory)
            checked = checks_for_schemas(directory)
            require_valid_schemas(checked)
        else:
            paths = {
                name: component.path for name, component in original.components.items()
            }
            checked = original.schemas
    except OSError as error:
        refuse("release_invalid", stopped, str(error), "repair the release directory")
    source = {
        key: value
        for key, value in manifest.items()
        if key not in {"components", "schemas"}
    }

    def write(stage: Path) -> Release:
        stage.mkdir()
        for name, path in paths.items():
            destination = stage / COMPONENTS / name
            destination.parent.mkdir(exist_ok=True)
            if original is not None:
                _copy_component(original.components[name], destination)
            elif is_development(path):
                pack_component(path, destination, compress=compress)
            else:
                _copy_component(verify_component(path, stopped), destination)
        _copy_release_schemas(checked, stage)
        written = _write_index(stage, source)
        if "components" in manifest and written.manifest != manifest:
            refuse(
                "release_index_mismatch",
                stopped,
                "the release changed while it was copied",
                "leave the input unchanged during pack",
                RefusalClass.VALIDITY,
            )
        return written

    return _publish(directory, out, write)
