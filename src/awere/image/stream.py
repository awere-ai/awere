"""Digests, size budgets and decompression of untrusted bytes (S9 9.4.9)."""

from __future__ import annotations

import hashlib
import zlib
from typing import BinaryIO

from awere.image.errors import fail

CHUNK = 1 << 20

MEDIA_LAYER_TAR = {
    "application/vnd.oci.image.layer.v1.tar": "tar",
    "application/vnd.docker.image.rootfs.diff.tar": "tar",
    "application/vnd.oci.image.layer.v1.tar+gzip": "gzip",
    "application/vnd.docker.image.rootfs.diff.tar.gzip": "gzip",
    "application/vnd.oci.image.layer.v1.tar+zstd": "zstd",
}
"""The layer media types that are read, and their compression."""


class Budget:
    """The bytes and entries that one unpacking may still use."""

    def __init__(self, max_bytes: int, max_entries: int) -> None:
        self.max_bytes = max_bytes
        self.max_entries = max_entries
        self.bytes = 0
        self.entries = 0

    def take_bytes(self, count: int) -> None:
        """Account for `count` unpacked bytes; refuse when the limit is passed."""
        self.bytes += count
        if self.bytes > self.max_bytes:
            fail(
                "image_too_large",
                "unpacking an image",
                f"the layers hold more than {self.max_bytes} bytes once decompressed",
                "raise the limit with `--max-size BYTES` if the image is trusted",
            )

    def take_entry(self) -> None:
        """Account for one archive entry."""
        self.entries += 1
        if self.entries > self.max_entries:
            fail(
                "image_too_large",
                "unpacking an image",
                f"the layers hold more than {self.max_entries} entries",
                "use a smaller image",
            )


class Decompressed:
    """The decompressed bytes of a blob, counted against a `Budget` and hashed.

    `kind` is `tar`, `gzip` or `zstd`. Output is produced a bounded amount at a time, so
    a compression bomb costs time up to the budget and no more memory than a chunk."""

    def __init__(self, source: BinaryIO, kind: str, budget: Budget) -> None:
        self._source = source
        self._kind = kind
        self._budget = budget
        self._hash = hashlib.sha256()
        self._decoder = self._new() if kind != "tar" else None
        self._pending = b""
        self._done = False

    def _new(self):  # noqa: ANN202
        if self._kind == "gzip":
            return zlib.decompressobj(31)
        try:
            from compression import zstd  # ty: ignore[unresolved-import]
        except ImportError:
            fail(
                "image_unsupported",
                "reading a layer",
                "the layer is compressed with zstd, which needs Python 3.14",
                "use an image with gzip layers",
            )
        return zstd.ZstdDecompressor()

    @property
    def diff_id(self) -> str:
        """The digest of the decompressed bytes read so far."""
        return "sha256:" + self._hash.hexdigest()

    def read(self, size: int = CHUNK) -> bytes:
        """Up to `size` decompressed bytes; empty at the end."""
        out = self._produce(size)
        self._hash.update(out)
        self._budget.take_bytes(len(out))
        return out

    def _produce(self, size: int) -> bytes:
        if self._decoder is None:
            return self._source.read(size)
        decoder = self._decoder
        while not self._done:
            try:
                if decoder.eof:
                    # Never append input to an unread tail. A sequence of tiny
                    # members would otherwise accumulate the entire blob.
                    rest = decoder.unused_data.lstrip(b"\0")
                    while not rest:
                        more = self._source.read(CHUNK)
                        if not more:
                            self._done = True
                            return b""
                        rest = more.lstrip(b"\0")
                    decoder = self._decoder = self._new()
                    out = decoder.decompress(rest, size)
                elif self._kind == "gzip":
                    pending = decoder.unconsumed_tail
                    if not pending:
                        pending = self._source.read(CHUNK)
                        if not pending:
                            fail(
                                "image_layer_malformed",
                                "reading a layer",
                                "the compressed stream ends early",
                                "use a complete image",
                            )
                    out = decoder.decompress(pending, size)
                else:
                    if decoder.needs_input:
                        data = self._source.read(CHUNK)
                        if not data:
                            fail(
                                "image_layer_malformed",
                                "reading a layer",
                                "the compressed stream ends early",
                                "use a complete image",
                            )
                    else:
                        data = b""
                    out = decoder.decompress(data, size)
            except (zlib.error, ValueError, OSError) as error:
                fail(
                    "image_layer_malformed",
                    "reading a layer",
                    f"the layer does not decompress: {error}",
                    "use a complete image",
                )
            except Exception as error:  # zstd.ZstdError
                if type(error).__name__ == "ZstdError":
                    fail(
                        "image_layer_malformed",
                        "reading a layer",
                        f"the layer does not decompress: {error}",
                        "use a complete image",
                    )
                raise
            if out:
                return out
        return b""
