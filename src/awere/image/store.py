"""The image store (S9 9.4.9): verified, unpacked images shared read-only.

    <store>/rootfs-sha256-<hex>/manifest.json   the manifest, byte for byte
                         config.json     the configuration, byte for byte
                         rootfs/         the unpacked image with the mount points
                         unpacked.json   what the unpacking counted, and where it came from

The store is `$XDG_CACHE_HOME/awere/images` (`~/.cache/awere/images` without it), or
`$AWERE_IMAGE_STORE`. An image appears under its name with one rename of a complete
directory, so a reader never sees half an image, and two writers of the same image both
succeed.
"""

from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import secrets
from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, NoReturn, Protocol

from awere.base.canonical import parse_json_bytes
from awere.base.digest import sha256_text, stream_digest
from awere.image.errors import fail
from awere.image.oci import (
    JSON_LIMIT,
    Config,
    Descriptor,
    Manifest,
    check_digest,
    parse_config,
    parse_manifest,
)
from awere.image.stream import MEDIA_LAYER_TAR, Budget
from awere.image.unpack import Unpacker, check_child, remove_tree

DEFAULT_MAX_BYTES = 8 << 30
DEFAULT_MAX_ENTRIES = 2_000_000
# Separate roots made with lower-layer whiteouts from older cached results.
_PREFIX = "rootfs-sha256-"
_ENTRY = re.compile(_PREFIX + r"[0-9a-f]{64}")
_TEMPORARY = re.compile(r"\.tmp-(\d+)-[0-9a-f]+")


class Blobs(Protocol):
    """Where the blobs of one image are read from."""

    def open(self, descriptor: Descriptor) -> BinaryIO:
        """The blob, at its start. A refusal (`image_unavailable`) when it is absent."""
        ...


@dataclass(frozen=True, slots=True)
class ImageInfo:
    """One image of the store."""

    digest: str
    path: Path
    reference: str | None
    os: str
    architecture: str
    layers: int
    bytes: int
    entries: int
    created: str | None
    source: str


@dataclass(frozen=True)
class ImageRemoval:
    digest: str
    entries: int
    bytes: int


def store_path(environ: dict[str, str] | None = None) -> Path:
    """The store directory named by the environment."""
    env = os.environ if environ is None else environ
    if env.get("AWERE_IMAGE_STORE"):
        return Path(os.path.abspath(env["AWERE_IMAGE_STORE"]))
    cache = env.get("XDG_CACHE_HOME", "")
    if not cache or not os.path.isabs(cache):
        cache = os.path.join(os.path.expanduser("~"), ".cache")
    return Path(cache) / "awere" / "images"


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class Store:
    """The image store at `root`; it is made on first use."""

    def __init__(self, root: Path | None = None) -> None:
        self.root = store_path() if root is None else root

    def path_of(self, digest: str) -> Path:
        """The directory of the image `digest`, present or not."""
        return self.root / (_PREFIX + check_digest(digest)[len("sha256:") :])

    def has(self, digest: str) -> bool:
        """Whether the image `digest` is complete in the store."""
        return (self.path_of(digest) / "unpacked.json").is_file()

    def rootfs(self, digest: str) -> Path:
        """The unpacked root of a present image."""
        if not self.has(digest):
            self._not_found(digest)
        return self.path_of(digest) / "rootfs"

    def _not_found(self, digest: str) -> NoReturn:
        fail(
            "image_not_found",
            "finding an image",
            f"{digest} is not in the image store {self.root}",
            "run `awere install` with a digest-pinned reference or an image file",
        )

    # -- reading ----------------------------------------------------------------------

    def images(self) -> list[ImageInfo]:
        """The complete images, by digest."""
        found: list[ImageInfo] = []
        try:
            names = sorted(os.listdir(self.root))
        except FileNotFoundError:
            return []
        for name in names:
            if _ENTRY.fullmatch(name) is None:
                continue
            try:
                found.append(self._info(self.root / name))
            except (OSError, ValueError, KeyError, TypeError):
                continue
        return found

    def _info(self, directory: Path) -> ImageInfo:
        counted = parse_json_bytes((directory / "unpacked.json").read_bytes())
        if not isinstance(counted, dict):
            raise ValueError("unpacked.json is not an object")
        raw = (directory / "manifest.json").read_bytes()
        manifest = parse_manifest(raw, "sha256:" + directory.name[len(_PREFIX) :])
        config = parse_config(
            (directory / "config.json").read_bytes(), len(manifest.layers)
        )
        return ImageInfo(
            manifest.digest,
            directory,
            counted.get("reference"),
            config.os,
            config.architecture,
            len(manifest.layers),
            int(counted["bytes"]),
            int(counted["entries"]),
            config.created,
            str(counted.get("source", "")),
        )

    def info(self, digest: str) -> ImageInfo:
        """The record of a present image."""
        self.rootfs(digest)
        return self._info(self.path_of(digest))

    # -- removal ----------------------------------------------------------------------

    def remove(self, digest: str) -> ImageInfo:
        """Delete one complete image."""
        info = self.info(digest)
        self.remove_many((digest,))
        return info

    def remove_many(self, digests: Sequence[str]) -> list[ImageRemoval]:
        """Check the batch before durably hiding and deleting its images."""
        if not digests:
            return []
        try:
            try:
                fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
            except FileNotFoundError:
                self._not_found(check_digest(digests[0]))
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                paths = {
                    self.path_of(digest): digest for digest in dict.fromkeys(digests)
                }
                removed = []
                for path, digest in paths.items():
                    if path.is_symlink() or not path.is_dir():
                        self._not_found(digest)
                    removed.append(self._removal_size(path, digest))
                self._sweep()
                for path in paths:
                    doomed = (
                        self.root / f".removing-{os.getpid()}-{secrets.token_hex(4)}"
                    )
                    os.rename(path, doomed)
                    os.fsync(fd)
                    self._delete(doomed)
                return removed
            finally:
                os.close(fd)
        except OSError as error:
            self._unwritable(error)

    def _removal_size(self, path: Path, digest: str) -> ImageRemoval:
        # Removing a damaged image is how the caller makes room to reinstall it.
        try:
            counted = parse_json_bytes((path / "unpacked.json").read_bytes())
            if isinstance(counted, dict):
                entries, size = counted.get("entries"), counted.get("bytes")
                if (
                    type(entries) is int
                    and entries >= 0
                    and type(size) is int
                    and size >= 0
                ):
                    return ImageRemoval(digest, entries, size)
        except (OSError, ValueError, RecursionError):
            pass

        files = total = 0
        for directory, _, names in path.walk():
            for name in names:
                files += 1
                total += (directory / name).lstat().st_size
        return ImageRemoval(digest, files, total)

    # -- writing ----------------------------------------------------------------------

    @contextlib.contextmanager
    def workspace(self) -> Iterator[Path]:
        """A new scratch directory in the store (so that a rename into place is atomic),
        removed afterwards. Scratch left by a dead process is removed first."""
        path = self.root / f".tmp-{os.getpid()}-{secrets.token_hex(4)}"
        try:
            self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
            self._sweep()
            path.mkdir(mode=0o700)
        except OSError as error:
            self._unwritable(error)
        try:
            yield path
        finally:
            self._delete(path)

    def _unwritable(self, error: OSError) -> NoReturn:
        fail(
            "image_store_unwritable",
            f"writing the image store {self.root}",
            f"{error.strerror or error}"
            + (f" ({error.filename})" if error.filename else ""),
            "set AWERE_IMAGE_STORE to a directory you can write, with room for the image",
        )

    def _delete(self, path: Path) -> None:
        name = os.fsencode(path.name)
        check_child(name)
        if path.parent != self.root:
            fail(
                "image_layer_unsafe",
                "cleaning the image store",
                "the path is outside the store",
                "check the image store path",
            )
        fd = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC)
        try:
            remove_tree(name, fd)
        finally:
            os.close(fd)

    def _sweep(self) -> None:
        for name in os.listdir(self.root):
            match = _TEMPORARY.fullmatch(name)
            if match is not None and not _alive(int(match.group(1))):
                with contextlib.suppress(OSError):
                    self._delete(self.root / name)
            elif (
                removing := re.fullmatch(r"\.removing-([0-9]+)-[0-9a-f]{8}", name)
            ) and not _alive(int(removing[1])):
                with contextlib.suppress(OSError):
                    self._delete(self.root / name)

    def install(
        self,
        manifest: Manifest,
        blobs: Blobs,
        *,
        reference: str | None,
        source: str,
        max_bytes: int = DEFAULT_MAX_BYTES,
        max_entries: int = DEFAULT_MAX_ENTRIES,
    ) -> tuple[ImageInfo, bool]:
        """Verify and unpack the image into the store. Returns the image and whether it
        was added (False: it was there). Every blob is checked against its digest and
        size before the first layer is unpacked."""
        if self.has(manifest.digest):
            return self.info(manifest.digest), False
        declared = sum(layer.size for layer in manifest.layers)
        if declared > max_bytes:
            fail(
                "image_too_large",
                "reading the manifest",
                f"the layers are {declared} bytes compressed; the limit is {max_bytes}",
                "raise the limit with `--max-size BYTES` if the image is trusted",
            )
        config_raw = _read_verified(blobs, manifest.config, limit=JSON_LIMIT)
        config = parse_config(config_raw, len(manifest.layers))
        for layer in manifest.layers:
            with blobs.open(layer) as stream:
                _verify(stream, layer)
        with self.workspace() as work:
            counted = self._unpack(
                work, manifest, config, blobs, max_bytes, max_entries
            )
            (work / "manifest.json").write_bytes(manifest.raw)
            (work / "config.json").write_bytes(config_raw)
            record = {**counted, "reference": reference, "source": source}
            (work / "unpacked.json").write_text(
                json.dumps(record, sort_keys=True, separators=(",", ":")), "utf-8"
            )
            target = self.path_of(manifest.digest)
            try:
                os.rename(work, target)
            except OSError as error:
                if error.errno not in (errno.ENOTEMPTY, errno.EEXIST):
                    raise
                # A concurrent writer finished first: both wrote the same image.
                return self.info(manifest.digest), False
        return self.info(manifest.digest), True

    def _unpack(
        self,
        work: Path,
        manifest: Manifest,
        config: Config,
        blobs: Blobs,
        max_bytes: int,
        max_entries: int,
    ) -> dict[str, int]:
        root = work / "rootfs"
        root.mkdir(mode=0o755)
        budget = Budget(max_bytes, max_entries)
        with Unpacker(os.fsencode(root), budget) as unpacker:
            for layer, diff_id in zip(manifest.layers, config.diff_ids, strict=True):
                with blobs.open(layer) as stream:
                    found = unpacker.apply_layer(
                        stream, MEDIA_LAYER_TAR[layer.media_type]
                    )
                if found != diff_id:
                    fail(
                        "image_digest_mismatch",
                        "unpacking a layer",
                        f"the layer {layer.digest} decompresses to {found}, but the"
                        f" configuration names {diff_id}",
                        "fetch the image again, or do not use it",
                    )
            unpacker.add_mount_points()
            stats = unpacker.stats
        return {
            "bytes": budget.bytes,
            "entries": stats.entries,
            "skipped_devices": stats.skipped_devices,
            "dropped_privilege_bits": stats.dropped_privilege_bits,
            "whiteouts": stats.whiteouts,
        }


def _verify(stream: BinaryIO, descriptor: Descriptor) -> None:
    found, size = stream_digest(stream)
    if found != descriptor.digest or size != descriptor.size:
        fail(
            "image_digest_mismatch",
            "checking a blob",
            f"the blob {descriptor.digest} has {size} bytes hashing to {found}"
            f" (the manifest says {descriptor.size} bytes)",
            "fetch the image again, or do not use it",
        )


def _read_verified(blobs: Blobs, descriptor: Descriptor, *, limit: int) -> bytes:
    if descriptor.size > limit:
        fail(
            "image_manifest_invalid",
            "reading the configuration",
            f"it is {descriptor.size} bytes; the limit is {limit}",
            "use a well-formed image",
        )
    with blobs.open(descriptor) as stream:
        data = stream.read(limit + 1)
    if sha256_text(data) != descriptor.digest or len(data) != descriptor.size:
        fail(
            "image_digest_mismatch",
            "checking the configuration",
            f"the configuration does not match {descriptor.digest}",
            "fetch the image again, or do not use it",
        )
    return data
