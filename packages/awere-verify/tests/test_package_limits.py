"""One bounded pass through the package parts of an experiment."""

import gzip
import hashlib
import io
import random
import tarfile
from pathlib import Path

import pytest

from awere_verify.experiment_archive import Archive
from awere_verify.experiment_packages import _tar
from awere_verify.experiment_tar import TarBudget
from awere_verify.wire import Invalid, TooLarge


class Counted(io.BytesIO):
    received = 0

    def read(self, size=-1):
        block = super().read(size)
        self.received += len(block)
        return block


class PartArchive(Archive):
    def __init__(self, stream):
        self.stream = stream
        self.directory = Path(".")

    def open(self, path):
        return self.stream


def part(raw, budget, *, compressed=True):
    stream = Counted(gzip.compress(raw) if compressed else raw)
    length = len(stream.getvalue())
    archive = PartArchive(stream)
    digest = hashlib.sha256()
    path = "bundle.tar.gz" if compressed else "bundle.tar"
    _tar(digest, archive, path, "", budget)
    assert stream.received == length
    return digest.digest()


def test_gzip_tar_is_decoded_once_and_hashed_in_path_order():
    rng = random.Random(1)
    files = {f"{i:02}": rng.randbytes(8192) for i in range(40)}

    def packed(names):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as tar:
            for name in names:
                info = tarfile.TarInfo(name)
                info.size = len(files[name])
                tar.addfile(info, io.BytesIO(files[name]))
        return stream.getvalue()

    digest = part(packed(files), TarBudget(), compressed=False)
    assert part(packed(reversed(files)), TarBudget()) == digest


def test_seekable_evidence_keeps_its_bytes():
    raw = gzip.compress(b"evidence")
    with PartArchive(Counted(raw)).seekable("source.gz") as (stream, length):
        assert stream.read() == raw
        assert length == len(raw)


FILE = tarfile.TarInfo("dir/item").tobuf() + bytes(8192)
PAX = tarfile.TarInfo.create_pax_global_header({"comment": "abc"})


@pytest.mark.parametrize(
    "budget,match",
    [
        (TarBudget(remaining=2 * len(PAX + FILE) - 1), "decoded"),
        (TarBudget(entries=3), "member count"),
        (TarBudget(metadata=40), "metadata"),
    ],
)
def test_tar_limits_span_parts_including_hidden_metadata_and_padding(budget, match):
    part(PAX + FILE, budget, compressed=False)
    with pytest.raises(TooLarge, match=match):
        part(PAX + FILE, budget)


@pytest.mark.parametrize(
    "budget,data,match",
    [
        (TarBudget(depth=1), FILE, "depth"),
        (TarBudget(extension_size=1), PAX + FILE, "extension"),
        (TarBudget(), PAX * 17 + FILE, "extension"),
    ],
)
def test_tar_structural_limits(budget, data, match):
    with pytest.raises(TooLarge, match=match):
        part(data, budget)


def test_refuse_sparse_body_before_tarfile_reads_its_map():
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as tar:
        info = tarfile.TarInfo("item")
        info.pax_headers = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}
        info.size = 2
        tar.addfile(info, io.BytesIO(b"0\n"))
    with pytest.raises(Invalid, match="sparse"):
        part(stream.getvalue(), TarBudget())


def test_every_header_passes_the_limits_or_the_reader_stops():
    # The limits hook tarfile's header parser, whose entry point differs between
    # Python builds. A member that skipped it is never accepted.
    budget = TarBudget(entries=2)
    part(FILE, budget, compressed=False)
    assert budget.entries == 1
    with pytest.raises(RuntimeError, match="bypassed"):
        TarBudget().member(tarfile.TarInfo("item"), 0)
