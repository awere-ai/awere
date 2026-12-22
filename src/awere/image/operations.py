"""The operations behind `awere install IMAGE`: pull, import, list and remove."""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

from awere.base.progress import Progress, progress_line
from awere.image.errors import fail
from awere.image.oci import JSON_LIMIT
from awere.image.registry import Client, DownloadedBlobs, Reference, parse_reference
from awere.image.source import TarArchive, open_image_file
from awere.image.store import (
    DEFAULT_MAX_BYTES,
    DEFAULT_MAX_ENTRIES,
    ImageInfo,
    Store,
)


def pull(
    store: Store,
    text: str,
    *,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_entries: int = DEFAULT_MAX_ENTRIES,
) -> tuple[ImageInfo, bool]:
    """Fetch `REFERENCE@sha256:...` into the store unless it is there already (the digest
    is the identity, so a present image needs no network). Returns the image and
    whether it was added."""
    reference = parse_reference(text)
    if store.has(reference.digest):
        return store.info(reference.digest), False
    with progress_line() as progress:
        return _pull(store, reference, max_bytes, max_entries, progress)


def _pull(
    store: Store,
    reference: Reference,
    max_bytes: int,
    max_entries: int,
    progress: Progress | None,
) -> tuple[ImageInfo, bool]:
    name = f"{reference.host}/{reference.repository}"
    if progress is not None:
        progress.show(f"pulling {name}")
    client = Client(reference)
    manifest = client.manifest()
    if manifest.config.size > JSON_LIMIT:
        fail(
            "image_too_large",
            f"pulling {reference}",
            f"the image configuration exceeds {JSON_LIMIT} bytes",
            "choose an image with a smaller configuration",
        )
    declared = manifest.config.size + sum(layer.size for layer in manifest.layers)
    if declared > max_bytes:
        fail(
            "image_too_large",
            f"pulling {reference}",
            f"the configuration and layers total {declared} bytes; the limit is {max_bytes}",
            "raise the limit with `--max-size BYTES` if the image is trusted",
        )
    with store.workspace() as work:
        blobs = DownloadedBlobs(work, client, manifest)
        done = 0

        def update(size: int) -> None:
            nonlocal done
            done += size
            assert progress is not None
            if declared >= 1_000_000:
                count = f"{done / 1e6:.0f} / {declared / 1e6:.0f} MB"
            else:
                count = f"{done} / {declared} bytes"
            progress.show(f"pulling {name}", count=f"  {count}")

        blobs.fetch_all(update if progress is not None else None)
        if progress is not None:
            progress.clear()
            progress.show(f"unpacking {name}")
        return store.install(
            manifest,
            blobs,
            reference=str(reference),
            source="registry",
            max_bytes=max_bytes,
            max_entries=max_entries,
        )


def import_file(
    store: Store,
    path: Path,
    *,
    digest: str | None = None,
    max_bytes: int = DEFAULT_MAX_BYTES,
    max_entries: int = DEFAULT_MAX_ENTRIES,
    environment: tuple[str, ...] = (),
    no_image_environment: bool = False,
    inspect_tar: Callable[[TarArchive], None] | None = None,
) -> tuple[ImageInfo, bool]:
    """Unpack the image in `path` (SIF, OCI layout or `docker save` archive) into the
    store. Returns the image and whether it was added."""
    with store.workspace() as work:
        with open_image_file(
            path,
            work,
            digest=digest,
            max_bytes=max_bytes,
            max_entries=max_entries,
            environment=environment,
            no_image_environment=no_image_environment,
            inspect_tar=inspect_tar,
        ) as found:
            return store.install(
                found.manifest,
                found.blobs,
                reference=None,
                source=found.kind,
                max_bytes=max_bytes,
                max_entries=max_entries,
            )
