"""Installation and listing of images in the shared store (S9 9.4.9)."""

from __future__ import annotations

import argparse
import re
from pathlib import Path
from typing import Literal

from awere.cli._colour import Colour
from awere.cli.output import EXIT_SUCCESS, Output, UsageError, listing_text
from awere.image.errors import ImageUsageError
from awere.image.store import DEFAULT_MAX_BYTES, ImageInfo, Store
from awere.package.layout import MANIFEST_FILE
from awere.release.manifest import FILE as RELEASE_FILE


def image_doc(info: ImageInfo) -> dict[str, object]:
    """One image of the store, as the command line writes it."""
    return {
        "digest": info.digest,
        "reference": info.reference,
        "os": info.os,
        "architecture": info.architecture,
        "layers": info.layers,
        "bytes": info.bytes,
        "entries": info.entries,
        "created": info.created,
        "source": info.source,
        "path": str(info.path),
    }


def _line(info: ImageInfo, colour: Colour) -> str:
    return (
        f"{colour.dim(info.digest)}  {info.os}/{info.architecture}  {info.layers} layers"
        f"  {info.bytes} bytes" + (f"  {info.reference}" if info.reference else "")
    )


def install_kind(path: Path) -> Literal["reference", "file"] | None:
    """Choose an image source by path contents before considering a registry reference."""
    from awere.image.source import DirectoryArchive, has_image_header

    if path.is_dir():
        package = (path / RELEASE_FILE).exists()
        index = (path / "index.json").exists()
        archive = DirectoryArchive(path)
        manifest = archive.exists(MANIFEST_FILE)
        docker = False
        if manifest:
            with archive.open_file(MANIFEST_FILE) as stream:
                while chunk := stream.read(4096):
                    if head := chunk.lstrip():
                        docker = head.startswith(b"[")
                        break
        if (index or docker) and (package or (manifest and not docker)):
            raise UsageError("the directory has both package and image markers")
        return "file" if index or docker else None
    if path.is_file():
        return "file" if has_image_header(path) else None
    if path.exists() or path.is_symlink():
        raise UsageError("give a regular file or a directory")
    first, slash, rest = str(path).partition("/")
    explicit = (
        slash
        and rest
        and (
            first == "localhost"
            or re.fullmatch(
                r"[a-zA-Z0-9.-]+:[0-9]+|[a-zA-Z0-9-]+(?:\.[a-zA-Z0-9-]+)+"
                r"|\[[0-9a-fA-F:]+\](?::[0-9]+)?",
                first,
            )
        )
    )
    return "reference" if "@sha256:" in str(path) or explicit else None


def install(
    options: argparse.Namespace, out: Output, kind: Literal["reference", "file"]
) -> int:
    from awere.image.operations import import_file, pull

    store = Store()
    limit = DEFAULT_MAX_BYTES if options.max_size is None else options.max_size
    if kind == "reference":
        if options.digest is not None or options.env or options.no_image_environment:
            raise UsageError(
                "--digest, --env and --no-image-environment require an image path"
            )
        info, added = pull(store, str(options.path), max_bytes=limit)
        return _added(out, "pulled", info, added)
    if any(
        re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*=[^\x00]*", item, re.DOTALL) is None
        for item in options.env
    ):
        raise UsageError(
            "--env must be KEY=VALUE with a shell variable name and no NUL"
        )
    try:
        info, added = import_file(
            store,
            options.path,
            digest=options.digest,
            max_bytes=limit,
            environment=tuple(options.env),
            no_image_environment=options.no_image_environment,
        )
    except ImageUsageError as error:
        raise UsageError(str(error)) from error
    return _added(out, "imported", info, added)


def _added(out: Output, action: str, info: ImageInfo, added: bool) -> int:
    out.document(
        "image",
        {
            "action": action,
            "added": added,
            "store": str(info.path.parent),
            "images": [image_doc(info)],
        },
        ("" if added else "already present: ")
        + _line(info, out.stdout)
        + f"\n  in {info.path}",
    )
    return EXIT_SUCCESS


def _list(options: argparse.Namespace, out: Output) -> int:
    """`list images`: the store belongs to the machine, not to an experiment."""
    if options.experiment is not None:
        raise UsageError("list images takes no -e: the image store is this machine's")
    store = Store()
    found = store.images()
    rows = [("DIGEST", "PLATFORM", "LAYERS", "BYTES", "REFERENCE")]
    rows += [
        (
            info.digest,
            f"{info.os}/{info.architecture}",
            str(info.layers),
            str(info.bytes),
            (info.reference or "-").removesuffix("@" + info.digest),
        )
        for info in found
    ]
    out.document(
        "image",
        {
            "action": "listed",
            "store": str(store.root),
            "images": [image_doc(info) for info in found],
        },
        listing_text(f"image store {store.root}", rows, out.stdout),
    )
    return EXIT_SUCCESS
