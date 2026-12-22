"""Image files for `awere install`: a SIF image, an OCI image layout (a directory,
or a tar of one, as `skopeo copy oci-archive:` and current `docker save` write it) or an
older `docker save` archive (S9 9.4.9).

The file is the user's own, but it is read as untrusted all the same: a tar is indexed
by header, members are found by exact name and never extracted, and every blob is
verified against its digest by the store before anything is unpacked.
"""

from __future__ import annotations

import json
import os
import stat
import tarfile
import tempfile
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, Literal, NoReturn, Protocol

from awere.base.canonical import parse_json_bytes
from awere.base.digest import sha256_text, stream_digest
from awere.image import sif, tar
from awere.image.errors import ImageUsageError, fail
from awere.image.oci import (
    INDEX_TYPES,
    JSON_LIMIT,
    MANIFEST_TYPES,
    Descriptor,
    Manifest,
    check_digest,
    parse_manifest,
)
from awere.image.stream import Budget, Decompressed
from awere.image.unpack import normalise

MAX_NESTING = 3
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


class Archive(Protocol):
    """A set of named files."""

    def exists(self, name: str) -> bool: ...

    def open_file(self, name: str) -> BinaryIO:
        """The regular file `name`, at its start."""
        ...


def _invalid(why: str) -> NoReturn:
    fail(
        "image_source_invalid",
        "reading the image file",
        why,
        "give a SIF image, OCI image layout (a directory or a tar) or a `docker save` archive",
    )


def read_small(archive: Archive, name: str) -> bytes:
    """The whole of a small member."""
    with archive.open_file(name) as stream:
        data = stream.read(JSON_LIMIT + 1)
    if len(data) > JSON_LIMIT:
        _invalid(f"{name} is larger than {JSON_LIMIT} bytes")
    return data


def read_json(archive: Archive, name: str) -> dict[str, object]:
    """A member that must be a JSON object."""
    try:
        value = parse_json_bytes(read_small(archive, name))
    except (ValueError, RecursionError):
        value = None
    if not isinstance(value, dict):
        _invalid(f"{name} is not a JSON object")
    return value


class DirectoryArchive:
    """A directory; names are relative to it."""

    def __init__(self, root: Path) -> None:
        self.root = root

    def _open(self, name: str) -> BinaryIO:
        """Walk below the supplied directory without following a member link."""
        parts = normalise(name.encode())
        if not parts:
            _invalid("a member names the layout root")
        flags = os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        parent = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            for part in parts[:-1]:
                child = os.open(part, flags | os.O_DIRECTORY, dir_fd=parent)
                os.close(parent)
                parent = child
            fd = os.open(parts[-1], flags | os.O_NONBLOCK, dir_fd=parent)
        finally:
            os.close(parent)
        try:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                _invalid(f"{name} is not a regular file")
            return os.fdopen(fd, "rb")
        except BaseException:
            os.close(fd)
            raise

    def exists(self, name: str) -> bool:
        try:
            with self._open(name):
                return True
        except OSError:
            return False

    def open_file(self, name: str) -> BinaryIO:
        try:
            return self._open(name)
        except OSError:
            _invalid(f"{name} is missing or not a regular member")


class Slice:
    """Part of a file, as a stream of its own."""

    def __init__(self, path: Path, offset: int, size: int) -> None:
        self._file = path.open("rb")
        self._offset = offset
        self._size = size
        self.seek(0)

    def seek(self, offset: int) -> int:
        """Seek within the archive member, relative to its start."""
        if not 0 <= offset <= self._size:
            raise ValueError("outside the tar member")
        self._file.seek(self._offset + offset)
        self._left = self._size - offset
        return offset

    def read(self, size: int = -1) -> bytes:
        """Up to `size` bytes of the part."""
        if size < 0 or size > self._left:
            size = self._left
        data = self._file.read(size)
        self._left -= len(data)
        return data

    def close(self) -> None:
        self._file.close()

    def __enter__(self) -> Slice:
        return self

    def __exit__(self, *_: object) -> None:
        self.close()


class _Indexing:
    """Reads a file for `tar.entries` and tells where each member's data starts."""

    def __init__(self, stream: BinaryIO) -> None:
        self._stream = stream

    def read(self, size: int, /) -> bytes:
        return self._stream.read(size)

    def skip(self, size: int) -> None:
        self._stream.seek(size, os.SEEK_CUR)

    @property
    def position(self) -> int:
        return self._stream.tell()


class TarArchive:
    """A tar file, indexed by member name (regular files, and symbolic links between
    them). The members are read in place."""

    def __init__(self, path: Path, budget: Budget) -> None:
        self.path = path
        self._files: dict[str, tuple[int, int]] = {}
        self._links: dict[str, str] = {}
        with path.open("rb") as stream:
            indexing = _Indexing(stream)
            for entry in tar.entries(indexing):
                budget.take_entry()
                parts = normalise(entry.name)
                name = os.fsdecode(b"/".join(parts))
                if entry.kind == tar.FILE and parts:
                    self._files[name] = (indexing.position, entry.size)
                    self._links.pop(name, None)
                elif entry.kind == tar.SYMLINK and parts:
                    directory = parts[:-1]
                    try:
                        target = normalise(b"/".join((*directory, entry.linkname)))
                    except Exception:
                        continue
                    self._links[name] = os.fsdecode(b"/".join(target))
                    self._files.pop(name, None)

    def _resolve(self, name: str) -> tuple[int, int] | None:
        for _ in range(5):
            if name in self._files:
                return self._files[name]
            if name not in self._links:
                return None
            name = self._links[name]
        return None

    def regular_names(self) -> Iterator[str]:
        """Names of regular members, without following links."""
        return iter(self._files)

    def exists(self, name: str) -> bool:
        return (
            self._resolve(os.fsdecode(b"/".join(normalise(os.fsencode(name)))))
            is not None
        )

    def open_file(self, name: str) -> BinaryIO:
        found = self._resolve(os.fsdecode(b"/".join(normalise(os.fsencode(name)))))
        if found is None:
            _invalid(f"{name} is not in the archive")
        return Slice(self.path, *found)  # ty: ignore[invalid-return-type]


@dataclass(frozen=True, slots=True)
class Blobs:
    """The blobs of an imported image: names in the archive by digest."""

    archive: Archive
    names: dict[str, str]

    def open(self, descriptor: Descriptor) -> BinaryIO:
        """The blob of the descriptor."""
        name = self.names.get(descriptor.digest)
        if name is None or not self.archive.exists(name):
            fail(
                "image_source_invalid",
                "reading the image file",
                f"the blob {descriptor.digest} is not in the file",
                "give a complete image layout",
            )
        return self.archive.open_file(name)


@dataclass(frozen=True, slots=True)
class Found:
    """What an image file holds."""

    manifest: Manifest
    blobs: Blobs
    kind: str


def _blob_name(digest: str) -> str:
    return "blobs/sha256/" + digest[len("sha256:") :]


def _is_attestation(item: dict[str, object]) -> bool:
    annotations = item.get("annotations")
    if (
        isinstance(annotations, dict)
        and annotations.get("vnd.docker.reference.type") == "attestation-manifest"
    ):
        return True
    platform = item.get("platform")
    return isinstance(platform, dict) and platform.get("os") == "unknown"


def _candidates(archive: Archive, index: dict[str, object], depth: int) -> list[str]:
    found: list[str] = []
    manifests = index.get("manifests")
    if not isinstance(manifests, list):
        _invalid("index.json has no `manifests` list")
    for item in manifests:
        if not isinstance(item, dict):
            _invalid("index.json holds a descriptor that is not an object")
        digest = item.get("digest")
        media = item.get("mediaType")
        if not isinstance(digest, str) or _is_attestation(item):
            continue
        check_digest(digest)
        if media in MANIFEST_TYPES:
            found.append(digest)
        elif media in INDEX_TYPES:
            if depth >= MAX_NESTING:
                _invalid("image indexes are nested too deeply")
            name = _blob_name(digest)
            if archive.exists(name):
                found += _candidates(archive, read_json(archive, name), depth + 1)
    return list(dict.fromkeys(found))


def _from_layout(archive: Archive, digest: str | None) -> Found:
    index = read_json(archive, "index.json")
    candidates = _candidates(archive, index, 0)
    if digest is not None:
        check_digest(digest)
        if digest not in candidates:
            _invalid(f"the file holds no image manifest {digest}")
        chosen = digest
    elif len(candidates) == 1:
        chosen = candidates[0]
    elif not candidates:
        _invalid("the file holds no image manifest")
    else:
        fail(
            "image_index_digest",
            "choosing an image in the file",
            "the file holds several images (platforms): " + ", ".join(candidates),
            "pick one with `--digest sha256:<hex>`",
        )
    raw = read_small(archive, _blob_name(chosen))
    manifest = parse_manifest(raw, chosen)
    names = {
        d.digest: _blob_name(d.digest) for d in (manifest.config, *manifest.layers)
    }
    return Found(manifest, Blobs(archive, names), "oci-layout")


def _from_docker_save(archive: Archive) -> Found:
    listing: object
    try:
        listing = parse_json_bytes(read_small(archive, "manifest.json"))
    except (ValueError, RecursionError):
        listing = None
    if not isinstance(listing, list) or not listing:
        _invalid("manifest.json is not a list of images")
    if len(listing) != 1:
        _invalid(f"the archive holds {len(listing)} images; save one image per file")
    item = listing[0]
    layers = item.get("Layers") if isinstance(item, dict) else None
    config_name = item.get("Config") if isinstance(item, dict) else None
    if (
        not isinstance(config_name, str)
        or not isinstance(layers, list)
        or not layers
        or not all(isinstance(layer, str) for layer in layers)
    ):
        _invalid("manifest.json lacks `Config` or `Layers`")
    names: dict[str, str] = {}
    config_raw = read_small(archive, config_name)
    config = Descriptor(OCI_CONFIG, sha256_text(config_raw), len(config_raw))
    names[config.digest] = config_name
    described: list[Descriptor] = []
    for layer in layers:
        with archive.open_file(layer) as stream:
            head = stream.read(4)
        with archive.open_file(layer) as stream:
            digest, size = stream_digest(stream)
        media = (
            "application/vnd.oci.image.layer.v1.tar+gzip"
            if head[:2] == b"\x1f\x8b"
            else "application/vnd.oci.image.layer.v1.tar+zstd"
            if head == b"\x28\xb5\x2f\xfd"
            else "application/vnd.oci.image.layer.v1.tar"
        )
        described.append(Descriptor(media, digest, size))
        names[digest] = layer
    # An archive of this kind has no registry manifest: the one made here is fixed by
    # the content, so the same archive always has the same digest.
    document = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "config": _descriptor_document(config),
        "layers": [_descriptor_document(d) for d in described],
    }
    raw = json.dumps(document, sort_keys=True, separators=(",", ":")).encode()
    manifest = parse_manifest(raw, sha256_text(raw))
    return Found(manifest, Blobs(archive, names), "docker-save")


def _descriptor_document(descriptor: Descriptor) -> dict[str, object]:
    return {
        "mediaType": descriptor.media_type,
        "digest": descriptor.digest,
        "size": descriptor.size,
    }


def _is_sif(header: bytes) -> bool:
    return header[32 : 32 + len(sif.MAGIC)] == sif.MAGIC


def image_file_kind(path: Path) -> Literal["file", "archive"] | None:
    """Recognise the file formats install can hand to the image reader."""
    try:
        with path.open("rb") as stream:
            header = stream.read(tar.BLOCK)
    except OSError as error:
        _invalid(f"{path} cannot be read: {error.strerror}")
    if _is_sif(header):
        return "file"
    if (
        header.startswith(b"\x1f\x8b")
        or header[257:262] == b"ustar"
        or header == bytes(tar.BLOCK)
    ):
        return "archive"
    # Older tar formats lack a magic marker. A validated first header identifies
    # their framing. The image reader validates every member before using it.
    try:
        tarfile.TarInfo.frombuf(header, encoding="utf-8", errors="surrogateescape")
    except tarfile.HeaderError:
        return None
    return "archive"


@contextmanager
def open_image_file(
    path: Path,
    scratch: Path,
    *,
    digest: str | None,
    max_bytes: int,
    environment: tuple[str, ...] = (),
    no_image_environment: bool = False,
    max_entries: int = 2_000_000,
    inspect_tar: Callable[[TarArchive], None] | None = None,
) -> Iterator[Found]:
    """Keep an image source open through import, including a SIF conversion's private
    layout beside the store. `scratch` holds expanded gzip archives; `digest` selects
    an OCI manifest when the source has several. `inspect_tar` can refuse an indexed
    archive before any image metadata is interpreted."""
    is_sif = False
    if path.is_file():
        try:
            with path.open("rb") as stream:
                is_sif = _is_sif(stream.read(32 + len(sif.MAGIC)))
        except OSError as error:
            _invalid(f"{path} cannot be read: {error.strerror}")
    # Conversion is beside the store, not in it or in a system temporary directory.
    if is_sif:
        if digest is not None:
            raise ImageUsageError("--digest does not apply to a SIF image")
        if no_image_environment and not environment:
            raise ImageUsageError("--no-image-environment requires --env KEY=VALUE")
        with tempfile.TemporaryDirectory(
            prefix=".sif-", dir=scratch.parent.parent
        ) as directory:
            layout = sif.convert(
                path,
                Path(directory),
                environment=environment,
                no_image_environment=no_image_environment,
                max_bytes=max_bytes,
                max_entries=max_entries,
            )
            found = _from_layout(DirectoryArchive(layout), None)
            yield Found(found.manifest, found.blobs, "sif")
        return
    if environment or no_image_environment:
        raise ImageUsageError(
            "--env and --no-image-environment apply only to SIF images"
        )
    if digest is not None:
        check_digest(digest)
    if path.is_dir():
        archive: Archive = DirectoryArchive(path)
    else:
        try:
            with path.open("rb") as stream:
                head = stream.read(2)
                stream.seek(0)
                target = path
                if head == b"\x1f\x8b":
                    target = scratch / "image.tar"
                    budget = Budget(max_bytes, 1)
                    reader = Decompressed(stream, "gzip", budget)
                    with target.open("wb") as out:
                        while chunk := reader.read():
                            out.write(chunk)
        except OSError as error:
            _invalid(f"{path} cannot be read: {error.strerror}")
        indexed = TarArchive(target, Budget(max_bytes, max_entries))
        if inspect_tar is not None:
            inspect_tar(indexed)
        archive = indexed
    if archive.exists("index.json"):
        yield _from_layout(archive, digest)
        return
    if archive.exists("manifest.json"):
        if digest is not None:
            _invalid(
                "`--digest` picks a manifest of an OCI layout; this archive has none"
            )
        yield _from_docker_save(archive)
        return
    _invalid(
        "the file has neither index.json (OCI layout) nor manifest.json (docker save)"
    )
