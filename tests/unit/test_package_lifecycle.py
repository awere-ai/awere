"""The component lifecycle (S2 2.3 and S11 11.3). A development directory and its
package share a digest. `component pack` writes the package and refuses what neither form holds; the manifest's data entries; `install`
and `import` split; the `component init` template passes `component check` as it is.
"""

from __future__ import annotations

import json
import os
import shutil
import tarfile
from pathlib import Path
from typing import Any

import pytest

from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.base.schema_package import may_be_schema_document
from awere.base.tar import BundleError
from awere.cli import main
from awere.package.inspection import package_digest, package_files
from awere.release.packing import pack as pack_release
from tests.support.cli_documents import check as check_document
from tests.support.releases import legacy_schema_package


def documents(capsys: pytest.CaptureFixture[str]) -> list[dict[str, Any]]:
    return [json.loads(line) for line in capsys.readouterr().out.splitlines() if line]


@pytest.fixture
def template(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> Path:
    """A development directory written by `awere component init`."""
    directory = tmp_path / "pilot"
    assert main(["component", "init", str(directory), "--json"]) == 0
    (document,) = documents(capsys)
    check_document(document)
    assert document["format"] == "awere.cli.component-init"
    return directory


def pack(
    capsys: pytest.CaptureFixture[str], directory: Path, out: Path, *extra: str
) -> dict[str, Any]:
    status = main(
        ["component", "pack", str(directory), "-o", str(out), *extra, "--json"]
    )
    (document,) = documents(capsys)
    check_document(document)
    assert status == (0 if document["format"] != "awere.cli.refusal" else 2)
    return document


def refused_code(capsys: pytest.CaptureFixture[str], directory: Path, out: Path) -> str:
    document = pack(capsys, directory, out)
    assert document["format"] == "awere.cli.refusal", document
    assert not out.exists()
    return str(document["refusals"][0]["code"])


def test_the_template_is_a_development_directory(template: Path) -> None:
    assert sorted(
        path.relative_to(template).as_posix()
        for path in template.rglob("*")
        if path.is_file()
    ) == [
        "bundle/host",
        "conformance.json",
        "data/example/README.md",
        "manifest.json",
    ]
    manifest = json.loads((template / "manifest.json").read_text())
    assert manifest["host"] == {"command": ["host"]}
    assert manifest["data"] == {"example": {"mount": "data/example"}}
    assert os.access(template / "bundle" / "host", os.X_OK)
    text = (template / "bundle" / "host").read_text()
    assert "awere_sdk" not in text
    assert text.startswith("#!/usr/bin/env python3\n")


def test_the_template_passes_component_check_without_edits(
    template: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    schemas = ["--schemas", str(tmp_path / "pilot-schemas")]
    assert main(["component", "check", str(template), *schemas, "--json"]) == 0
    (report,) = documents(capsys)
    check_document(report)
    assert report["ok"] is True
    assert report["package_digest"] == package_digest(template)
    grades = report["report"]["grades"]
    assert set(grades) == {"subject"}
    assert (grades["subject"]["number"], grades["subject"]["name"]) == (1, "Recorded")
    assert '"snapshot": true' in grades["subject"]["next_step"]
    out = tmp_path / "packed"
    assert pack(capsys, template, out)["data"] == ["data/example.tar"]
    assert main(["component", "check", str(out), *schemas, "--json"]) == 0
    (report,) = documents(capsys)
    check_document(report)
    assert report["ok"] is True and report["package_digest"] == package_digest(out)
    assert report["report"]["grades"] == grades


def test_both_forms_have_one_digest(
    template: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Entries whose names start with `.` are ignored, at every level.
    (template / ".git").mkdir()
    (template / ".git" / "HEAD").write_text("ref")
    (template / "bundle" / ".gitignore").write_text("*.pyc\n")
    (template / "data" / "example" / ".cache").mkdir()
    (template / "data" / "example" / ".cache" / "x").write_text("x")
    (template / "data" / "more").mkdir()
    (template / "data" / "more" / "table.csv").write_text("a,b\n")
    manifest = json.loads((template / "manifest.json").read_text())
    manifest["data"]["more"] = {"mount": "tables"}
    (template / "manifest.json").write_text(json.dumps(manifest))
    plain = pack(capsys, template, tmp_path / "plain")
    assert plain["bundle"] == "bundle.tar"
    assert plain["data"] == ["data/example.tar", "data/more.tar"]
    compressed = pack(capsys, template, tmp_path / "gz", "--gzip")
    assert compressed["data"] == ["data/example.tar.gz", "data/more.tar.gz"]
    digest = package_digest(template)
    assert package_digest(tmp_path / "plain") == digest
    assert package_digest(tmp_path / "gz") == digest
    assert package_files(tmp_path / "gz").names == (
        "bundle.tar.gz",
        "conformance.json",
        "data/example.tar.gz",
        "data/more.tar.gz",
        "manifest.json",
    )
    # The data parts are part of the digest.
    (template / "data" / "more" / "table.csv").write_text("a,b,c\n")
    assert package_digest(template) != digest


def test_pack_refuses_what_neither_form_holds(
    template: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    manifest_path = template / "manifest.json"
    manifest = json.loads(manifest_path.read_text())
    example = template / "data" / "example"

    # A data entry without its directory, a directory without an entry, an empty part.
    shutil.move(example, tmp_path / "saved")
    assert refused_code(capsys, template, out) == "data_part_missing"
    shutil.move(tmp_path / "saved", example)
    (template / "data" / "stray").mkdir()
    (template / "data" / "stray" / "f").write_text("f")
    assert refused_code(capsys, template, out) == "data_part_undeclared"
    shutil.rmtree(template / "data" / "stray")
    readme = (example / "README.md").read_bytes()
    (example / "README.md").unlink()
    assert refused_code(capsys, template, out) == "data_part_empty"
    (example / "README.md").write_bytes(readme)
    # An unknown entry, and one of the wrong kind.
    (template / "notes.txt").write_text("x")
    assert refused_code(capsys, template, out) == "package_entry_unknown"
    (template / "notes.txt").unlink()
    (template / "data" / "bad name").mkdir()
    assert refused_code(capsys, template, out) == "package_entry_unknown"
    (template / "data" / "bad name").rmdir()
    # The host program.
    host = template / "bundle" / "host"
    host.chmod(0o644)
    assert refused_code(capsys, template, out) == "host_program_not_executable"
    host.chmod(0o755)
    manifest_path.write_text(json.dumps({**manifest, "host": {"command": ["none"]}}))
    assert refused_code(capsys, template, out) == "host_program_missing"
    manifest_path.write_text("not json")
    assert refused_code(capsys, template, out) == "manifest_invalid"
    manifest_path.write_text(json.dumps(manifest))
    # Links, special files and schemas.
    (template / "bundle" / "link").symlink_to(host)
    assert refused_code(capsys, template, out) == "source_link_present"
    (template / "bundle" / "link").unlink()
    os.mkfifo(example / "pipe")
    assert refused_code(capsys, template, out) == "source_link_present"
    (example / "pipe").unlink()
    (template / "bundle" / "schema.json").write_text(
        json.dumps({"format": "awere.schema", "format_version": 1, "id": "x"})
    )
    assert refused_code(capsys, template, out) == "component_schema_present"
    (template / "bundle" / "schema.json").unlink()
    # A package is not packed again, and the destination must be free.
    assert pack(capsys, template, out)["format"] == "awere.cli.component-pack"
    assert refused_code(capsys, out, tmp_path / "again") == "package_invalid"
    assert pack(capsys, template, out)["refusals"][0]["code"] == "destination_not_empty"


@pytest.mark.parametrize(
    ("data", "match"),
    [
        ({"Example": {"mount": "x"}}, "name"),
        ({"a": {"mount": "../x"}}, "segment"),
        ({"a": {"mount": "x/./y"}}, "segment"),
        ({"a": {"mount": ""}}, "empty"),
        ({"a": {"mount": "x", "mode": "append"}}, "mode"),
        ({"a": {"mount": "x"}, "b": {"mount": "x"}}, "overlaps"),
        ({"a": {"mount": "x"}, "b": {"mount": "x/y"}}, "overlaps"),
        ({"a": {"mount": "/srv/x"}, "b": {"mount": "/srv"}}, "overlaps"),
        ({"a": "x"}, "object"),
    ],
)
def test_data_entries_are_read_strictly(data: object, match: str) -> None:
    document = {
        "format": "awere.manifest",
        "version": 1,
        "entry": "e",
        "host": {"command": ["host"]},
        "ports": [],
        "config_schema": {"id": "c", "version": "1.0"},
        "protocol": {"versions": {"1": {"minor_min": 0, "minor_max": 0}}},
    }
    with pytest.raises(DeclarationError, match=match):
        Manifest.from_document({**document, "data": data})
    good = {"a": {"mount": "x"}, "b": {"mount": "/srv/x"}, "c": {"mount": "xy"}}
    manifest = Manifest.from_document({**document, "data": good})
    assert [(d.name, d.mount, d.absolute) for d in manifest.data] == [
        ("a", "x", False),
        ("b", "/srv/x", True),
        ("c", "xy", False),
    ]
    assert manifest.to_document()["data"] == good


def test_a_package_has_a_part_for_each_entry_and_an_entry_for_each_part(
    template: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    out = tmp_path / "out"
    pack(capsys, template, out)
    (out / "data" / "example.tar").rename(tmp_path / "part")
    with pytest.raises(BundleError) as caught:
        package_digest(out)
    assert caught.value.code == "data_part_missing"
    (tmp_path / "part").rename(out / "data" / "other.tar")
    with pytest.raises(BundleError) as caught:
        package_digest(out)
    assert caught.value.code == "data_part_missing"
    shutil.copyfile(out / "data" / "other.tar", out / "data" / "example.tar")
    with pytest.raises(BundleError) as caught:
        package_digest(out)
    assert caught.value.code == "data_part_undeclared"


def test_install_and_import_are_split(
    template: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = tmp_path / "study"
    assert main(["init", str(experiment)]) == 0
    capsys.readouterr()
    out = tmp_path / "packed"
    pack(capsys, template, out)
    capsys.readouterr()

    def run(*arguments: str) -> dict[str, Any]:
        main([*arguments, "-e", str(experiment), "--json"])
        (document,) = documents(capsys)
        check_document(document)
        return document

    installed = run("install", str(out))
    assert installed["format"] == "awere.cli.install"
    assert (installed["kind"], installed["added"]) == ("component", True)
    assert installed["digest"] == package_digest(template)
    assert run("install", str(out))["added"] is False
    fixture = legacy_schema_package(
        tmp_path / "legacy-schemas", tmp_path / "pilot-schemas"
    )
    refusal = run("install", str(fixture))
    assert refusal["refusals"][0]["code"] == "package_not_installable"
    packed = tmp_path / "packed-release"
    pack_release(tmp_path / "pilot-schemas", packed)
    schemas = run("install", str(packed))
    assert schemas["kind"] == "release" and len(schemas["schemas"]) == 2
    # The pool holds packages only; `import` takes files only.
    refusal = run("install", str(template))
    assert refusal["refusals"][0]["code"] == "package_not_installable"
    assert "awere component pack" in refusal["refusals"][0]["fix"]
    refusal = run("import", str(out))
    assert refusal["refusals"][0]["code"] == "source_not_importable"
    assert "awere install" in refusal["refusals"][0]["fix"]
    refusal = run("install", str(template / "manifest.json"))
    assert refusal["refusals"][0]["code"] == "package_not_installable"


@pytest.mark.parametrize("with_digest", [False, True])
def test_install_refuses_links_verbatim(
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    with_digest: bool,
) -> None:
    from awere.image import operations

    def unexpected_pull(*args: object, **kwargs: object) -> None:
        pytest.fail("install attempted a registry pull for a link")

    monkeypatch.setattr(operations, "pull", unexpected_pull)
    link = "https://example.com/meeting.tar.gz"
    if with_digest:
        link += "@sha256:" + "a" * 64
    assert main(["install", link, "--json"]) == 2
    (document,) = documents(capsys)
    check_document(document)
    (refusal,) = document["refusals"]
    assert refusal["code"] == "package_not_installable"
    assert link in refusal["stopped"]
    assert "cannot be installed from a link" in refusal["why"]
    for step in ("download", "unpack", "awere release check DIR", "install"):
        assert step in refusal["fix"]


def test_install_prefers_an_existing_link_shaped_path(
    template: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    parent = Path("https:/example.com")
    parent.mkdir(parents=True)
    pack(capsys, template, parent / "packed")
    assert main(["init", "study"]) == 0
    capsys.readouterr()
    assert main(["install", "https://example.com/packed", "-e", "study", "--json"]) == 0
    (document,) = documents(capsys)
    assert document["kind"] == "component"


@pytest.mark.parametrize("kind", ["release", "component"])
@pytest.mark.parametrize("wrapper", [False, True])
@pytest.mark.parametrize("compressed", [False, True])
def test_install_refuses_package_archives(
    template: Path,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    wrapper: bool,
    compressed: bool,
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    experiment = tmp_path / "study"
    assert main(["init", str(experiment)]) == 0
    capsys.readouterr()
    packed = tmp_path / "build"
    if kind == "release":
        pack_release(tmp_path / "pilot-schemas", packed)
    else:
        pack(capsys, template, packed)
    path = tmp_path / ("package.tar.gz" if compressed else "package.tar")
    archive = tarfile.open(path, "w:gz") if compressed else tarfile.open(path, "w")
    with archive:
        archive.add(packed, arcname="build" if wrapper else ".")
    for flags in ([], ["-e", str(experiment)]):
        assert main(["install", str(path), *flags, "--json"]) == 2
        (document,) = documents(capsys)
        check_document(document)
        (refusal,) = document["refusals"]
        assert refusal["code"] == "package_not_installable"
        assert kind in refusal["why"]
        assert "unpack" in refusal["fix"]
        assert "`awere install DIR`" in refusal["fix"]
        if kind == "release":
            assert "awere release check DIR" in refusal["fix"]


def test_schema_detection_streams_a_file() -> None:
    """A file that is not JSON costs one chunk, and a marker
    split between two chunks is found."""
    read: list[int] = []

    def chunks(*parts: bytes) -> Any:
        for index, part in enumerate(parts):
            read.append(index)
            yield part

    assert not may_be_schema_document(chunks(b"ELF" * 1000, b"{" * 10))
    assert read == [0]
    assert may_be_schema_document(chunks(b'  {"format": "awere.sch', b'ema"}'))
    assert may_be_schema_document(chunks(b"\n", b'{"format":"awere.schema"}'))
    assert not may_be_schema_document(chunks(b"\n", b'{"format":"awere-schema-2"}'))
    assert not may_be_schema_document(chunks(b'{"format": "other"}', b"{}"))


def test_the_search_for_a_carried_schema_walks_as_the_bundle_does(
    tmp_path: Path,
) -> None:
    """`carried_schema` finds a schema document at any depth and by content, leaves
    dot entries out, and walks the bundle through no link: a link that would lead to a
    schema document outside the bundle is refused (`source_link_present`), never
    followed."""
    from awere.base.schema_package import carried_schema

    document = json.dumps({"format": "awere.schema", "format_version": 1, "id": "x"})
    bundle = tmp_path / "bundle"
    (bundle / "deep" / "er").mkdir(parents=True)
    (bundle / "deep" / "er" / "notes.txt").write_text("plain text")
    (bundle / ".hidden").mkdir()
    (bundle / ".hidden" / "schema.json").write_text(document)
    assert carried_schema(bundle) is None
    (bundle / "deep" / "er" / "data.bin").write_text(document)
    assert carried_schema(bundle) == "deep/er/data.bin"
    (bundle / "deep" / "er" / "data.bin").unlink()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "schema.json").write_text(document)
    (bundle / "linked").symlink_to(outside, target_is_directory=True)
    with pytest.raises(BundleError) as refused:
        carried_schema(bundle)
    assert refused.value.code == "source_link_present"
