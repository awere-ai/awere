"""Reading a component package or a development directory: its files, its content and its
digest (spec S2 2.3, S5 5.2.1 item 3).

Both forms of a component have the same package digest, which is over content, not over
the bytes of any tar (`awere.package.content`). This module reads it from a directory of
either form.
"""

from __future__ import annotations

import contextlib
import os
import stat
from pathlib import Path
from typing import BinaryIO

from awere.base.canonical import JsonValue, parse_json_bytes
from awere.base.experiment_layout import is_component_pool
from awere.base.limits import EXPORT_STRUCTURAL_LIMIT
from awere.base.lock.manifest import (
    MANIFEST_FORMAT,
    MANIFEST_FORMAT_VERSION,
    read_image,
)
from awere.base.lock.netpackage import is_network_package, read_network_package_header
from awere.base.lock.reading import read_format
from awere.base.schema_package import (
    SCHEMAS_DIRECTORY,
    is_schema_document,
    may_be_schema_document,
)
from awere.base.tar import BundleError, open_regular
from awere.package.content import (
    Content,
    Opener,
    PackedContent,
    content_digest,
    read_manifest_bytes,
)
from awere.package.development import development_content
from awere.package.layout import (
    BUNDLE_PART,
    DATA_DIRECTORY,
    Layout,
    check_data,
    check_names,
    declared_data,
    is_development_directory,
)

PACK_FIX = "pack it: `awere component pack DIR -o OUT`"
"""How a development directory becomes a package."""


PackageError = BundleError
"""The directory is not a component in either form, or its content is not. Its `code`
is `package_invalid`, `package_entry_unknown`, `bundle_entry_invalid`,
`bundle_unreadable`, `data_part_missing`, `data_part_undeclared`, `data_part_empty`,
`digest_mismatch`, or, for a development directory's scenario, the scenario's code
(with its `fix`)."""


def _listing(root: Path, *, ignore_dots: bool) -> list[str]:
    """Every entry of the package directory `root` by its path in the package: the
    files at its root, and the files of its `data/` directory.

    Raises:
        PackageError: an entry is a link, a special file, or a directory other than
            `data/` (`package_invalid`).
    """
    names: list[str] = []
    for name in sorted(os.listdir(root)):
        if ignore_dots and name.startswith("."):
            continue
        path = root / name
        mode = path.lstat().st_mode
        if name == DATA_DIRECTORY and stat.S_ISDIR(mode):
            for part in sorted(os.listdir(path)):
                if ignore_dots and part.startswith("."):
                    continue
                if not stat.S_ISREG((path / part).lstat().st_mode):
                    raise PackageError(
                        "package_invalid",
                        f"{path / part} is not a regular file (a link or a directory)",
                    )
                names.append(f"{DATA_DIRECTORY}/{part}")
            continue
        if stat.S_ISDIR(mode):
            names.append(name)  # an unknown entry: `check_names` names it
            continue
        if not stat.S_ISREG(mode):
            raise PackageError(
                "package_invalid",
                f"{path} is not a regular file (a link or a special file)",
            )
        names.append(name)
    return names


def package_files(root: Path, *, ignore_dots: bool = False) -> Layout:
    """The files of the package directory `root`, checked (`check_names`), each a
    regular file, and its data parts against the manifest's data entries.

    Raises:
        PackageError: `root` is not a package directory.
    """
    if root.is_symlink() or not root.is_dir():
        raise PackageError("package_invalid", f"{root} is not a package directory")
    names = _listing(root, ignore_dots=ignore_dots)
    if not names:
        raise PackageError(
            "package_invalid",
            f"{root} is empty: it is neither a component package nor a development"
            " directory",
        )
    layout = check_names(str(root), names)
    declared = declared_data(read_manifest_bytes(root / "manifest.json"))
    if declared is not None:
        check_data(str(root), layout.data_names, declared)
    return layout


def directory_opener(root: Path) -> Opener:
    """Opens the files of the package directory `root`, never through a link."""

    def opener(name: str) -> contextlib.AbstractContextManager[BinaryIO]:
        return open_regular(root / name)

    return opener


def is_development(root: Path) -> bool:
    """Whether `root` is a development directory (else it is read as a package)."""
    return is_development_directory(root)


def read_package_header(raw: bytes) -> dict[str, JsonValue]:
    """Decode a manifest and enforce the supported component or network header."""
    document = parse_json_bytes(raw)
    if is_network_package(document):
        header = read_network_package_header(document)
        read_image(header.get("image"), "/image")
    else:
        header = read_format(document, "", MANIFEST_FORMAT, MANIFEST_FORMAT_VERSION)
        if "image" in header:
            read_image(header["image"], "/image")
    return header


def component_content(
    root: Path, *, ignore_dots: bool = False, spool_directory: Path | None = None
) -> Content:
    """The content of the component at `root`, in either form.

    Raises:
        PackageError: `root` is neither a package nor a development directory, or
            its files are not those of one.
        OSError: a file cannot be read.
    """
    if is_development_directory(root):
        return development_content(root)
    return PackedContent(
        package_files(root, ignore_dots=ignore_dots),
        directory_opener(root),
        spool_directory=spool_directory if spool_directory is not None else root.parent,
    )


def package_digest(
    root: Path, *, ignore_dots: bool = False, spool_directory: Path | None = None
) -> str:
    """`sha256:` and the hex digest of the component at `root`, in either form.

    Raises:
        PackageError: `root` is not a component.
        OSError: a file cannot be read.
    """
    return content_digest(
        component_content(
            root, ignore_dots=ignore_dots, spool_directory=spool_directory
        )
    )


def bundle_schema_content(
    root: Path, *, ignore_dots: bool = False, spool_directory: Path | None = None
) -> str | None:
    """What makes the bundle of the component `root` carry a schema: its `schemas/`
    directory, or the first file that is a schema document, found by content whatever
    its name. None when it carries none. Files are streamed: only a file that may be a
    schema document is read whole.

    Raises:
        PackageError: `root` is not a component.
    """
    content = component_content(
        root, ignore_dots=ignore_dots, spool_directory=spool_directory
    )
    if isinstance(content, PackedContent):
        with content.reuse_bundle():
            return carried_schema_content(content)
    return carried_schema_content(content)


def carried_schema_content(content: Content) -> str | None:
    """Find a schema in the bundle of verified package content."""
    candidates: list[str] = []
    with content.part(BUNDLE_PART) as files:
        for info, chunks in files:
            if info.path.split("/")[0] == SCHEMAS_DIRECTORY:
                return f"{SCHEMAS_DIRECTORY}/"
            if info.size <= EXPORT_STRUCTURAL_LIMIT and may_be_schema_document(chunks):
                candidates.append(info.path)
    if not candidates:
        return None
    wanted = set(candidates)
    with content.part(BUNDLE_PART) as files:
        for info, chunks in files:
            if info.path not in wanted or info.size > EXPORT_STRUCTURAL_LIMIT:
                continue
            data = bytearray()
            for chunk in chunks:
                if len(data) + len(chunk) > EXPORT_STRUCTURAL_LIMIT:
                    break
                data.extend(chunk)
            else:
                if is_schema_document(bytes(data)):
                    return info.path
    return None


POOL_PREFIX = "sha256-"
"""A pool package's directory is this prefix and the hex of its package digest."""


INSTALL_FIX = "awere install PACKAGE -e DIR"
"""How a package enters an experiment's component pool."""


def pool_digest(name: str) -> str | None:
    """The package digest a pool directory name stands for, or None."""
    if not name.startswith(POOL_PREFIX):
        return None
    hexdigest = name[len(POOL_PREFIX) :]
    if len(hexdigest) != 64 or any(c not in "0123456789abcdef" for c in hexdigest):
        return None
    return "sha256:" + hexdigest


def is_pool_package(directory: Path) -> bool:
    """Whether `directory` is a package directory of a component pool."""
    return (
        is_component_pool(directory.parent) and pool_digest(directory.name) is not None
    )
