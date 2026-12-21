"""Small, offline checks of input boundaries."""

import io
import json
import sqlite3
import struct
import zipfile
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest

from awere.base.limits import DEFAULT_MAX_BYTES
from awere.base.refusal import Refused
from awere.cli import main
from awere.experiment.directory import Experiment
from awere.image import sif
from awere.image.registry import Client, Reference
from awere.image.stream import Budget
from awere.launch.unpack import unpack
from awere.package.inspection import PackageError, read_package_header
from awere.storage.retention import owned_digests
from awere.values.errors import StorageConflictError
from tests.support.lock_fixtures import instance, run_spec
from tests.unit.test_package_bundle import pack


@pytest.mark.parametrize("part", ["bundle.tar", "manifest.json"])
def test_install_and_launch_package_over_default(
    part: str, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path / "experiment")
    package = pack(tmp_path, "package")
    with (package / part).open("r+b") as file:
        file.truncate(DEFAULT_MAX_BYTES + 1)
    assert main(["install", str(package), "-e", str(experiment.path), "--json"]) == 2
    result = json.loads(capsys.readouterr().out.splitlines()[-1])
    assert result["refusals"][0]["code"] == "package_too_large"
    assert "--max-size BYTES" in result["refusals"][0]["fix"]
    assert experiment.pool.packages() == []

    spec = tmp_path / "run.json"
    spec.write_text(
        json.dumps(run_spec({"host": instance()}, components={"c": "package"}))
    )
    assert main(["run", str(spec), "-e", str(experiment.path), "--json"]) == 2
    result = json.loads(capsys.readouterr().out)
    assert result["refusals"][0]["code"] == "package_too_large"
    assert "--max-size BYTES" in result["refusals"][0]["fix"]

    with pytest.raises(PackageError, match="decoded .*bytes exceed") as error:
        unpack(package, tmp_path / "code", "unused")
    assert error.value.code == "package_too_large"
    assert not (tmp_path / "code").exists()


def test_install_size_override_and_destination_spool(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from awere.base import tar

    experiment = Experiment.create(tmp_path / "experiment")
    package = pack(tmp_path, "package", "--gzip")
    paths = []
    spool = tar.SpooledTemporaryFile

    def track(*args: Any, **kwargs: Any) -> Any:
        paths.append(Path(kwargs["dir"]))
        return spool(*args, **kwargs)

    monkeypatch.setattr(tar, "SpooledTemporaryFile", track)
    command = ["install", str(package), "-e", str(experiment.path), "--max-size"]
    assert main([*command, "1000", "--json"]) == 2
    refusal = json.loads(capsys.readouterr().out.splitlines()[-1])["refusals"][0]
    assert refusal["code"] == "package_too_large"
    assert main([*command, "20000", "--json"]) == 0
    assert paths and all(path.is_relative_to(experiment.root) for path in paths)


@pytest.mark.parametrize("root", ["run-export.json", "experiment-export.json"])
def test_load_and_verify_zip_member_over_default(
    root: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from awere_verify.cli import main as verify

    source = tmp_path / "archive.zip"
    with monkeypatch.context() as writer:
        writer.setattr(zipfile, "ZIP64_LIMIT", 0)
        with zipfile.ZipFile(source, "w") as archive:
            info = zipfile.ZipInfo(root)
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            archive.writestr(info, b"{}")
    data = bytearray(source.read_bytes())
    central = data.index(b"PK\x01\x02")
    extra = central + 46 + len(root)
    assert data[extra : extra + 2] == b"\x01\x00"
    struct.pack_into("<Q", data, extra + 4, DEFAULT_MAX_BYTES + 1)
    source.write_bytes(data)

    target = tmp_path / "experiment"
    if root == "run-export.json":
        Experiment.create(target)
        command = ["import", str(source), "-e", str(target)]
    else:
        command = ["init", str(target), "--from", str(source)]
    assert main([*command, "--json"]) == 2
    refusal = json.loads(capsys.readouterr().out)["refusals"][0]
    assert refusal["code"] == "export_too_large"
    assert "--max-size BYTES" in refusal["fix"]
    assert str(DEFAULT_MAX_BYTES) in refusal["why"]

    assert verify([str(source)]) == 2
    assert str(DEFAULT_MAX_BYTES) in capsys.readouterr().err
    assert verify([str(source), "--max-size", str(DEFAULT_MAX_BYTES + 1)]) == 2
    assert "decoded" not in capsys.readouterr().err


def test_sqlite_prefix_is_literal() -> None:
    connection = sqlite3.connect(":memory:")
    storage: Any = SimpleNamespace(sqlite_connection=connection, objects=None)
    try:
        connection.execute("ANALYZE")
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE name='sqlite_stat1'"
        ).fetchone()
        assert not owned_digests(storage)
        connection.execute("CREATE TABLE sqliteAux(ref TEXT)")
        with pytest.raises(StorageConflictError):
            owned_digests(storage)
    finally:
        connection.close()


def test_sif_counts_hard_link_copies() -> None:
    data = b"file R 0 644 0 0 3 0 0\ncopy L file\n#\n# START OF DATA - DO NOT MODIFY\n#\nabc"
    with pytest.raises(Refused, match="image_too_large"):
        sif._listing(io.BytesIO(data), Budget(3, 10))


@pytest.mark.parametrize("redirect", [False, True])
def test_loopback_exception_checked_per_destination(
    redirect: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = Client(Reference("localhost", "repo", "x"))
    fake = Mock()
    fake.getresponse.return_value.status = 302
    fake.getresponse.return_value.getheader.return_value = "http://example.org/token"
    connect = Mock(
        side_effect=[fake, AssertionError("remote connection")]
        if redirect
        else [AssertionError("token connection")]
    )
    monkeypatch.setattr(client, "_connect", connect)
    with pytest.raises(Refused, match="https"):
        client._get(
            "http://localhost/" if redirect else "http://example.org/token",
            {},
            registry=redirect,
        )


@pytest.mark.parametrize(
    "raw",
    [
        b'{"format":"awere.manifest","version":1,"image":null}',
        b'{"format":"awere.network-package","version":1}',
        b'{"format":"awere.manifest","version":1,"image":{"digest":"bad"}}',
    ],
)
def test_package_header_checks_image(raw: bytes) -> None:
    with pytest.raises(ValueError, match="image"):
        read_package_header(raw)


@pytest.mark.parametrize("kind", ["depth", "entries", "bytes"])
def test_cumulative_tar_limits(kind: str) -> None:
    import tarfile

    from awere.base import tar

    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as writer:
        info = tarfile.TarInfo("dir/item")
        info.size = 3
        writer.addfile(info, io.BytesIO(b"abc"))
    budget = tar.TarBudget(
        max_depth=1 if kind == "depth" else 10,
        max_entries=1 if kind == "entries" else 10,
        max_bytes=5 if kind == "bytes" else 100,
    )
    if kind != "depth":
        stream.seek(0)
        with tar.TarReader(stream, compressed=True, budget=budget) as reader:
            assert reader.read(reader.members[0]) == b"abc"
    stream.seek(0)
    with pytest.raises(tar.BundleError, match=kind) as error:
        tar.TarReader(stream, compressed=True, budget=budget)
    assert error.value.code == "package_too_large"


def test_tar_headers_are_bounded_before_tarfile_can_hide_them() -> None:
    import tarfile

    from awere.base.tar import BundleError, TarBudget, TarReader

    header = tarfile.TarInfo.create_pax_global_header({"comment": "abc"})
    file = tarfile.TarInfo("ok").tobuf() + bytes(1024)
    for count, budget, match in (
        (1, TarBudget(max_entries=1), "entries"),
        (1, TarBudget(max_bytes=2), "bytes"),
        (17, TarBudget(), "consecutive"),
    ):
        with pytest.raises(BundleError, match=match) as error:
            TarReader(
                io.BytesIO(header * count + file), compressed=False, budget=budget
            )
        assert error.value.code == "package_too_large"


def test_tar_sparse_map_cannot_bypass_the_scan() -> None:
    import tarfile

    from awere.base.tar import BundleError, TarReader

    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w") as archive:
        info = tarfile.TarInfo("item")
        info.pax_headers = {"GNU.sparse.major": "1", "GNU.sparse.minor": "0"}
        info.size = 2
        archive.addfile(info, io.BytesIO(b"0\n"))
    stream.seek(0)
    with pytest.raises(BundleError, match="sparse"):
        TarReader(stream, compressed=False)


def test_tar_never_accepts_a_member_that_bypassed_the_header_checks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import tarfile

    from awere.base import tar

    stream = io.BytesIO(tarfile.TarInfo("item").tobuf() + bytes(1024))
    monkeypatch.setattr(tar, "_bounded_info", lambda *_: tarfile.TarInfo)
    with pytest.raises(tar.BundleError, match="bypassed the header limits"):
        tar.TarReader(stream, compressed=False)


def test_reordered_gzip_tar_is_decoded_once() -> None:
    import random
    import tarfile

    from awere.base.tar import TarReader

    class Counted(io.BytesIO):
        received = 0

        def read(self, size: int | None = -1, /) -> bytes:
            data = super().read(size)
            self.received += len(data)
            return data

    rng = random.Random(1)
    files = {f"{i:02}": rng.randbytes(8192) for i in range(40)}
    stream = Counted()
    with tarfile.open(fileobj=stream, mode="w:gz") as writer:
        for name, data in reversed(files.items()):
            info = tarfile.TarInfo(name)
            info.size = len(data)
            writer.addfile(info, io.BytesIO(data))
    stream.seek(0)
    with TarReader(stream, compressed=True) as reader:
        assert [(m.path, reader.read(m)) for m in reader.members] == list(files.items())
    assert stream.received == len(stream.getvalue())


@pytest.mark.parametrize("kind", ["tar_bytes", "metadata"])
def test_padding_and_metadata_share_package_limits(kind: str) -> None:
    import gzip
    import tarfile

    from awere.base.tar import BundleError, TarBudget, TarReader

    header = tarfile.TarInfo.create_pax_global_header({"comment": "abc"})
    raw = header + tarfile.TarInfo("ok").tobuf() + bytes(8192)
    budget = TarBudget()
    with TarReader(io.BytesIO(raw), compressed=False, budget=budget):
        pass
    assert budget.tar_bytes == len(raw)
    assert budget.metadata > len("ok")
    if kind == "tar_bytes":
        budget.max_tar_bytes = 2 * len(raw) - 1
    else:
        budget.max_metadata = 2 * budget.metadata - 1
    with pytest.raises(BundleError, match="bytes|metadata") as caught:
        TarReader(io.BytesIO(gzip.compress(raw)), compressed=True, budget=budget)
    assert caught.value.code == "package_too_large"
