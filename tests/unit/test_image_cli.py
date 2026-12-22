"""Images through the command line: documents (checked against the S11 types),
exit statuses, and the environment that locates the store."""

from __future__ import annotations

import gzip
import json
import tarfile
from pathlib import Path

import pytest

from awere.cli import main
from tests.support.cli_documents import check as check_document
from tests.support.image_fixtures import (
    build_image,
    file,
    registry,
    tar_bytes,
    write_layout,
)


@pytest.fixture(autouse=True)
def store_location(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.delenv("AWERE_IMAGE_STORE", raising=False)
    monkeypatch.setenv("XDG_CACHE_HOME", str(tmp_path / "cache"))
    return tmp_path / "cache" / "awere" / "images"


def run(capsys: pytest.CaptureFixture[str], *argv: str) -> tuple[int, str, str]:
    status = main(list(argv))
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def test_import_list_remove_documents(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store_location: Path
) -> None:
    image = build_image([tar_bytes([file("bin/x", b"1", 0o755)])])
    layout = write_layout(tmp_path / "layout", [image])
    status, out, _ = run(capsys, "install", str(layout), "--json")
    assert status == 0
    document = json.loads(out)
    check_document(document)
    assert (document["format"], document["version"]) == ("awere.cli.image", 1)
    assert (document["action"], document["added"]) == ("imported", True)
    entry = document["images"][0]
    assert entry["digest"] == image.manifest_digest and "reference" not in entry
    assert entry["source"] == "oci-layout" and entry["layers"] == 1
    assert (
        store_location / ("rootfs-sha256-" + entry["digest"][7:]) / "rootfs/bin/x"
    ).exists()

    status, out, _ = run(capsys, "install", str(layout), "--json")
    assert json.loads(out)["added"] is False

    status, out, _ = run(capsys, "list", "images", "--json")
    listed = json.loads(out)
    check_document(listed)
    assert listed["action"] == "listed" and "added" not in listed
    assert [i["digest"] for i in listed["images"]] == [image.manifest_digest]
    status, out, _ = run(capsys, "list", "images")
    assert out.splitlines()[1].split() == [
        "DIGEST",
        "PLATFORM",
        "LAYERS",
        "BYTES",
        "REFERENCE",
    ]
    assert out.splitlines()[2].split()[0] == image.manifest_digest

    status, out, _ = run(capsys, "remove", "image", image.manifest_digest, "--json")
    removed = json.loads(out)
    check_document(removed)
    assert removed["deleted"] is True and removed["kind"] == "image"
    assert removed["items"][0]["digest"] == image.manifest_digest
    status, out, _ = run(capsys, "list", "images", "--json")
    assert json.loads(out)["images"] == []


def test_image_store_environment_variable_wins(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "elsewhere"))
    image = build_image([tar_bytes([file("a")])])
    run(capsys, "install", str(write_layout(tmp_path / "l", [image])))
    assert (
        tmp_path / "elsewhere" / ("rootfs-sha256-" + image.manifest_digest[7:])
    ).is_dir()


def test_pull_document_and_refusals(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = build_image([tar_bytes([file("a")])])
    with registry([image]) as server:
        status, out, _ = run(
            capsys, "install", server.reference(image.manifest_digest), "--json"
        )
        assert status == 0
        document = json.loads(out)
        check_document(document)
        assert document["action"] == "pulled" and document["added"] is True
        assert document["images"][0]["reference"] == server.reference(
            image.manifest_digest
        )
        assert document["images"][0]["source"] == "registry"
        status, out, _ = run(
            capsys, "install", server.reference("sha256:" + "0" * 64), "--json"
        )
    assert status == 2
    refusal = json.loads(out)
    check_document(refusal)
    assert refusal["refusals"][0]["code"] == "image_unavailable"
    assert "awere install" in refusal["refusals"][0]["fix"]


def test_refusals_in_text_and_usage_errors(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    status, _, err = run(capsys, "install", "python@sha256:bad")
    assert status == 2 and "image_digest_invalid" in err
    status, _, err = run(capsys, "remove", "image", "sha256:" + "1" * 64)
    assert status == 2 and "image_not_found" in err
    bogus = tmp_path / "not-an-image"
    bogus.write_bytes(b"\x1f\x8b" + b"not a gzip archive")
    status, _, err = run(capsys, "install", str(bogus))
    assert status == 2 and "image_layer_malformed" in err
    assert main(["image"]) == 64
    assert main(["list", "images", "-e", str(tmp_path)]) == 64
    assert main(["list", "-e", str(tmp_path), "images"]) == 64
    assert main(["install", "x@sha256:" + "a" * 64, "--max-size", "lots"]) == 64


def test_install_prefers_an_existing_image_path_and_refuses_mixed_markers(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    image = build_image([tar_bytes([file("bin/x")])])
    monkeypatch.chdir(tmp_path)
    name = f"local@{image.manifest_digest}"
    layout = write_layout(Path(name), [image])
    assert run(capsys, "install", name)[0] == 0
    assert (
        run(capsys, "install", f"example.invalid/study@{image.manifest_digest}")[0] == 0
    )
    (layout / "awere-release.json").write_text("{}")
    status, _, error = run(capsys, "install", name)
    assert status == 64 and "both package and image markers" in error


@pytest.mark.parametrize("compressed", [False, True])
def test_install_recognises_oci_tar_by_content(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], compressed: bool
) -> None:
    image = build_image([tar_bytes([file("bin/x")])])
    layout = write_layout(tmp_path / "layout", [image])
    archive = tmp_path / "no-image-extension"
    with tarfile.open(archive, "w") as tar:
        for member in sorted(layout.iterdir()):
            tar.add(member, arcname=member.name)
    if compressed:
        archive.write_bytes(gzip.compress(archive.read_bytes()))
    status, stdout, stderr = run(capsys, "install", str(archive), "--json")
    assert status == 0, stderr
    assert json.loads(stdout)["images"][0]["digest"] == image.manifest_digest
    status, _, stderr = run(
        capsys, "install", str(archive), "-e", str(tmp_path), "--max-size", "1"
    )
    assert status == 64 and "images use the shared store" in stderr


def test_image_batch_checks_all_digests_before_removing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    image = build_image([tar_bytes([file("bin/x")])])
    layout = write_layout(tmp_path / "layout", [image])
    assert run(capsys, "install", str(layout))[0] == 0
    status, _, _ = run(
        capsys, "remove", "image", image.manifest_digest, "sha256:" + "1" * 64
    )
    assert status == 2
    _, output, _ = run(capsys, "list", "images", "--json")
    assert [entry["digest"] for entry in json.loads(output)["images"]] == [
        image.manifest_digest
    ]


def test_remove_damaged_image_by_digest(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], store_location: Path
) -> None:
    image = build_image([tar_bytes([file("bin/x")])])
    layout = write_layout(tmp_path / "layout", [image])
    assert run(capsys, "install", str(layout))[0] == 0
    root = store_location / ("rootfs-" + image.manifest_digest.replace(":", "-"))
    (root / "manifest.json").write_text("{}")
    (root / "unpacked.json").unlink()
    assert run(capsys, "remove", "image", image.manifest_digest)[0] == 0
    assert not root.exists()
    assert run(capsys, "install", str(layout))[0] == 0
