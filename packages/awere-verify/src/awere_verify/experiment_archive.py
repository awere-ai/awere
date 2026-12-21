"""Read and verify listed ZIP members without extracting files (S7A 7A.1)."""

import gzip
import zipfile
from contextlib import contextmanager, nullcontext
from pathlib import Path
from tempfile import SpooledTemporaryFile

from . import canonical
from .container import ZIP_ERRORS, Unreadable, hash_prefix, member_problems
from .wire import Invalid, TooLarge, decode, require

MAX_DOCUMENT = 64 * 2**20
MAX_NESTED_MEMBER = 256 * 2**20
MAX_MEMBERS = 1_000_000
BUFFER_SIZE = 2**20


def open_archive(file):
    """Open a ZIP file or report an unreadable input."""
    try:
        return zipfile.ZipFile(file)
    except ZIP_ERRORS as error:
        raise Unreadable(f"cannot open ZIP container: {error}") from None


class Archive:
    """A ZIP file whose reader checks the exact inventory."""

    def __init__(self, archive, *, nested=False, directory=None):
        self.zip = archive
        self.directory = directory or (
            Path(archive.filename).parent if archive.filename else Path(".")
        )
        self.entries = archive.infolist()
        if len(self.entries) > MAX_MEMBERS:
            raise TooLarge(f"export_too_large: ZIP member count exceeds {MAX_MEMBERS}")
        if nested and any(info.file_size > MAX_NESTED_MEMBER for info in self.entries):
            raise TooLarge(
                f"export_too_large: nested member size exceeds {MAX_NESTED_MEMBER} bytes"
            )
        self.problems = [
            problem
            for info in self.entries
            for problem in member_problems(archive, info)
        ]
        self.infos = {info.orig_filename: info for info in self.entries}
        self.sealed = None
        self.key_id = None

    def structure(self, *, stored=False):
        """Check the ZIP metadata of every member."""
        if self.problems:
            raise Invalid(self.problems[0])
        require(len(self.infos) == len(self.entries), "ZIP member names repeat")
        if stored:
            for info in self.entries:
                require(
                    info.compress_type == zipfile.ZIP_STORED,
                    f"member {info.filename!r} is not stored",
                )

    def fail(self, _check, detail):
        """Report a sealed-layer check as an invalid member."""
        raise Invalid(detail)

    def open_sealed(self, key, format_):
        """Open the sealed layer for the selected nested format."""
        if "envelope.json" in self.infos:
            from .sealed import Sealed

            self.sealed = Sealed(self, key, format_)

    def stored(self, path):
        """The on-wire name of a logical member."""
        return self.sealed.stored(path) if self.sealed else path

    def exact(self, paths):
        """Require the paths in the inventory to name exactly the ZIP members."""
        actual = set(self.infos)
        expected = {self.stored(path) for path in paths}
        if self.sealed:
            expected.add("envelope.json")
        missing, extra = sorted(expected - actual), sorted(actual - expected)
        require(
            not missing and not extra,
            f"member inventory differs: missing {missing[:3]}, unlisted {extra[:3]}",
        )

    @contextmanager
    def open(self, path):
        """Open the bytes of one member, naming it on any ZIP failure."""
        try:
            member = self.zip.open(self.stored(path))
        except ZIP_ERRORS as error:
            raise Invalid(f"{path}: {error}") from None
        with member:
            yield member

    def read(self, path):
        """Read a bounded ZIP member for document or sealed-content decoding."""
        info = self.infos.get(self.stored(path))
        if info is None:
            raise Invalid(f"missing member {path}")
        if info.file_size > MAX_DOCUMENT:
            raise TooLarge(f"export_too_large: {path} exceeds {MAX_DOCUMENT} bytes")
        try:
            data = self.zip.read(info)
            return self.sealed.open(path, data) if self.sealed else data
        except ZIP_ERRORS as error:
            raise Invalid(f"{path}: {error}") from None

    def document(self, path, *, strictly=True):
        """Read an awere-json-1 document."""
        return decode(self.read(path), path, strictly=strictly)

    def verify(self, path, row):
        """Check a listed member's plaintext size and digest."""
        if self.sealed:
            data = self.read(path)
            size, digest = len(data), canonical.digest_bytes(data)
        else:
            try:
                with self.open(path) as member:
                    size, digest, _ = hash_prefix(member, row["size"] + 1)
            except ZIP_ERRORS as error:
                raise Invalid(f"{path}: {error}") from None
        require(
            (size, digest) == (row["size"], row["digest"]),
            f"{path}: size or digest differs from its row",
        )

    @contextmanager
    def seekable(self, path, budget=None):
        """Spool a ZIP member with a bounded in-memory buffer."""
        with (
            SpooledTemporaryFile(
                max_size=8 * BUFFER_SIZE, dir=str(self.directory)
            ) as target,
            self.open(path) as member,
            (
                gzip.GzipFile(fileobj=member)
                if budget is not None and path.endswith(".gz")
                else nullcontext(member)
            ) as stream,
        ):
            try:
                size = BUFFER_SIZE
                while chunk := stream.read(
                    size if budget is None else min(size, budget.remaining + 1)
                ):
                    if budget is not None:
                        budget.charge(
                            len(chunk), "decoded tar bytes and other expanded bytes"
                        )
                    target.write(chunk)
            except ZIP_ERRORS as error:
                raise Invalid(f"{path}: {error}") from None
            length = target.tell()
            target.seek(0)
            yield target, length
