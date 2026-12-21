"""A strict reader of tar archives that are hostile input (S9 9.4.9).

The reader parses headers only: ustar, pax (`x`) and GNU long names (`L`, `K`). It makes
no file, link or directory itself; the caller decides what to do with each `Entry`.
Names are bytes, so no text decoding can differ between what is checked and what is used.
Everything a header can make large (pax and long-name records) is bounded, and sparse,
multi-volume and unknown entry types are refused, so that nothing in an archive can
make the reader allocate more than `HEADER_LIMIT` bytes or follow a pointer.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import Protocol

from awere.image.errors import fail

BLOCK = 512
HEADER_LIMIT = 1 << 20
"""The most bytes of one pax or long-name record that the reader will hold."""

FILE, HARDLINK, SYMLINK, CHAR, BLOCKDEV, DIRECTORY, FIFO = (
    b"0",
    b"1",
    b"2",
    b"3",
    b"4",
    b"5",
    b"6",
)
_REGULAR = {b"0", b"\0", b"7"}
_SKIPPED_HEADERS = {b"g"}


class Source(Protocol):
    """What the reader needs of a byte stream."""

    def read(self, size: int, /) -> bytes: ...


@dataclass(slots=True)
class Entry:
    """One archive member: its header, and its data until the reader moves on."""

    name: bytes
    kind: bytes
    """`FILE` (also for the old `\\0` and contiguous kinds), `HARDLINK`, `SYMLINK`,
    `CHAR`, `BLOCKDEV`, `DIRECTORY` or `FIFO`."""
    size: int
    mode: int
    mtime: int
    linkname: bytes
    _remaining: int = 0
    _source: Source | None = None

    def read(self, size: int) -> bytes:
        """Up to `size` bytes of the member's data; empty at its end."""
        size = min(size, self._remaining)
        if size <= 0 or self._source is None:
            return b""
        data = _exact(self._source, size)
        self._remaining -= len(data)
        return data


def _exact(source: Source, size: int) -> bytes:
    parts: list[bytes] = []
    need = size
    while need:
        part = source.read(need)
        if not part:
            fail(
                "image_layer_malformed",
                "reading a layer",
                "the archive ends inside a member",
                "use a complete image",
            )
        parts.append(part)
        need -= len(part)
    return parts[0] if len(parts) == 1 else b"".join(parts)


def _skip(source: Source, size: int) -> None:
    jump = getattr(source, "skip", None)
    if jump is not None:
        jump(size)
        return
    while size:
        chunk = _exact(source, min(size, 1 << 20))
        size -= len(chunk)


def _number(field: bytes, what: str) -> int:
    if field and field[0] & 0x80:
        if field[0] == 0xFF:
            fail(
                "image_layer_malformed",
                "reading a layer",
                f"a negative {what} in a header",
                "use a well-formed archive",
            )
        value = field[0] & 0x7F
        for byte in field[1:]:
            value = (value << 8) | byte
        return value
    text = field.split(b"\0", 1)[0].strip(b" ")
    if not text:
        return 0
    if not text.isdigit() or any(c > 0x37 for c in text):
        fail(
            "image_layer_malformed",
            "reading a layer",
            f"the {what} {text[:20]!r} in a header is not an octal number",
            "use a well-formed archive",
        )
    return int(text, 8)


def _text(field: bytes) -> bytes:
    return field.split(b"\0", 1)[0]


def _pax(data: bytes) -> dict[bytes, bytes]:
    """The records `LEN KEY=VALUE\\n` of a pax header; the last of a key wins."""
    records: dict[bytes, bytes] = {}
    position = 0
    while position < len(data):
        space = data.find(b" ", position)
        if space < 0 or not data[position:space].isdigit():
            fail(
                "image_layer_malformed",
                "reading a layer",
                "a pax record has no length",
                "use a well-formed archive",
            )
        length = int(data[position:space])
        end = position + length
        if length <= space - position + 1 or end > len(data) or data[end - 1] != 10:
            fail(
                "image_layer_malformed",
                "reading a layer",
                "a pax record has a wrong length",
                "use a well-formed archive",
            )
        key, equals, value = data[space + 1 : end - 1].partition(b"=")
        if not equals:
            fail(
                "image_layer_malformed",
                "reading a layer",
                "a pax record has no `=`",
                "use a well-formed archive",
            )
        records[key] = value
        position = end
    return records


def _header_data(source: Source, size: int) -> bytes:
    if size > HEADER_LIMIT:
        fail(
            "image_layer_malformed",
            "reading a layer",
            f"an extended header of {size} bytes exceeds the limit of {HEADER_LIMIT}",
            "use a well-formed archive",
        )
    data = _exact(source, size)
    _skip(source, -size % BLOCK)
    return data


def entries(source: Source) -> Iterator[Entry]:
    """The members of the archive in `source`, in order. The data of a member is read
    through `Entry.read`; whatever the caller leaves unread is skipped. The generator
    reads to the end of the archive, so a decompressor behind `source` sees all of it."""
    previous: Entry | None = None
    longname: bytes | None = None
    longlink: bytes | None = None
    pax: dict[bytes, bytes] = {}
    zero_blocks = 0
    while True:
        if previous is not None:
            _skip(source, previous._remaining + (-previous.size % BLOCK))
            previous = None
        block = source.read(BLOCK)
        if not block:
            return
        if len(block) < BLOCK:
            block += _exact(source, BLOCK - len(block))
        if block == bytes(BLOCK):
            zero_blocks += 1
            if zero_blocks == 2:
                while source.read(1 << 20):
                    pass
                return
            continue
        zero_blocks = 0
        stored = _number(block[148:156], "checksum")
        unsigned = sum(block[:148]) + 32 * 8 + sum(block[156:])
        signed = (
            sum(b - 256 if b > 127 else b for b in block[:148])
            + 32 * 8
            + sum(b - 256 if b > 127 else b for b in block[156:])
        )
        if stored not in (unsigned, signed):
            fail(
                "image_layer_malformed",
                "reading a layer",
                "a header checksum is wrong",
                "use a well-formed archive",
            )
        kind = block[156:157]
        size = _number(block[124:136], "size")
        if kind in (b"x", b"L", b"K"):
            data = _header_data(source, size)
            if kind == b"L":
                longname = _text(data)
            elif kind == b"K":
                longlink = _text(data)
            else:
                pax = _pax(data)
            continue
        if kind in _SKIPPED_HEADERS:
            _header_data(source, size)
            continue
        name = _text(block[0:100])
        # The prefix field belongs to POSIX ustar only; the GNU format uses its bytes
        # for other things, and reading them as a path would differ from GNU tar.
        if block[257:265] == b"ustar\x0000" and block[345:500].strip(b"\0"):
            name = _text(block[345:500]) + b"/" + name
        linkname = _text(block[157:257])
        mtime = _number(block[136:148], "mtime")
        if longname is not None:
            name = longname
        if longlink is not None:
            linkname = longlink
        if b"path" in pax:
            name = pax[b"path"]
        if b"linkpath" in pax:
            linkname = pax[b"linkpath"]
        if b"size" in pax:
            if not pax[b"size"].isdigit():
                fail(
                    "image_layer_malformed",
                    "reading a layer",
                    "a pax size is not a number",
                    "use a well-formed archive",
                )
            size = int(pax[b"size"])
        if b"mtime" in pax:
            whole = pax[b"mtime"].split(b".", 1)[0]
            mtime = int(whole) if whole.isdigit() else 0
        if any(key.startswith(b"GNU.sparse") for key in pax):
            fail(
                "image_layer_malformed",
                "reading a layer",
                f"the entry {name[:100]!r} is a sparse file, which is not supported",
                "use an image whose layers hold plain files, directories and links",
            )
        longname = longlink = None
        pax = {}
        if kind == b"\0" or kind == b"7":
            kind = FILE
        if kind not in (FILE, HARDLINK, SYMLINK, CHAR, BLOCKDEV, DIRECTORY, FIFO):
            fail(
                "image_layer_malformed",
                "reading a layer",
                f"the entry type {kind!r} of {name[:100]!r} is not supported "
                "(sparse files and multi-volume archives are refused)",
                "use an image whose layers hold plain files, directories and links",
            )
        if kind != FILE and size:
            fail(
                "image_layer_malformed",
                "reading a layer",
                f"the entry {name[:100]!r} is not a file but has a size in its header",
                "use a well-formed archive",
            )
        entry = Entry(
            name, kind, size, _number(block[100:108], "mode"), mtime, linkname
        )
        entry._remaining = size
        entry._source = source
        previous = entry
        yield entry
