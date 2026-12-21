"""The SDK's growth for 0.6 environments: `sdk.Image`, `snapshot_directories`, data
`mode`, and the version 1 manifest that pack writes."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from engine_support import Base, Holds, fields, make

import awere_sdk as sdk
from awere_sdk._manifest import manifest_document
from awere_sdk._protocol.filestore import FileObjectBackend

DIGEST = "sha256:" + "ab" * 32


def manifest(cls: type) -> dict[str, Any]:
    return dict(manifest_document(cls, "m:C"))  # type: ignore[arg-type]


def test_the_current_manifest_declares_its_duration_source() -> None:
    document = manifest(Base)
    assert document["version"] == 1
    assert document["duration_source"] == "declared"
    for absent in ("image", "snapshot_directories", "min_isolation", "network"):
        assert absent not in document


def test_an_image_is_written_into_the_manifest() -> None:
    class Imaged(Base):
        image = sdk.Image(DIGEST, reference="docker.io/library/python:3.12-slim")

    assert manifest(Imaged)["image"] == {
        "digest": DIGEST,
        "reference": "docker.io/library/python:3.12-slim",
    }

    class Bare(Base):
        image = sdk.Image(DIGEST)

    assert manifest(Bare)["image"] == {"digest": DIGEST}


@pytest.mark.parametrize(
    "digest", ["", "sha256:abc", "sha256:" + "AB" * 32, "md5:" + "a" * 32, "x" * 71]
)
def test_an_image_digest_is_a_sha256_in_lowercase_hex(digest: str) -> None:
    with pytest.raises(sdk.AuthorError, match="sha256"):
        sdk.Image(digest)


@pytest.mark.parametrize("reference", ["", "has space", "line\nbreak"])
def test_an_image_reference_is_a_text_without_spaces(reference: str) -> None:
    with pytest.raises(sdk.AuthorError, match="reference"):
        sdk.Image(DIGEST, reference=reference)


def test_the_reference_is_by_keyword_and_the_image_is_a_value() -> None:
    assert sdk.Image(DIGEST) == sdk.Image(DIGEST, reference=None)
    with pytest.raises(TypeError):
        sdk.Image(DIGEST, "docker.io/library/python:3.12")  # type: ignore[misc]


def test_an_image_that_is_no_image_is_refused_but_a_port_named_image_is_not() -> None:
    with pytest.raises(sdk.AuthorError, match="sdk.Image"):

        class Typo(Base):
            image = "docker.io/library/python:3.12-slim"

    class Port(Base):
        image = sdk.In(sdk.alias("t.img", "1.0", sdk.JsonValue))

        @image.handler
        def on_image(self, ctx: sdk.Context, input: sdk.Input[Any]) -> None:
            pass

    assert "image" not in manifest(Port)
    assert any(p["name"] == "image" for p in manifest(Port)["ports"])


def test_snapshot_directories_are_relative_or_below_an_rw_absolute_mount() -> None:
    class Kept(Base):
        data = sdk.Data(mount="/data/store")
        snapshot_directories = ("workspace", "agent/home", "/data/store/cache")

    assert manifest(Kept)["snapshot_directories"] == [
        "workspace",
        "agent/home",
        "/data/store/cache",
    ]


@pytest.mark.parametrize(
    "directories, message",
    [
        (("/elsewhere",), "absolute"),
        (("../up",), "segment"),
        (("a", "a"), "twice"),
        ("workspace", "tuple"),
        ((1,), "no text"),
        (("",), "empty"),
    ],
)
def test_snapshot_directories_are_checked_at_class_creation(
    directories: Any, message: str
) -> None:
    with pytest.raises(sdk.AuthorError, match=message):
        type("Bad", (Base,), {"snapshot_directories": directories})


def test_an_absolute_directory_needs_a_writable_mount() -> None:
    with pytest.raises(sdk.AuthorError, match="absolute"):

        class Read(Base):
            data = sdk.Data(mount="/data/store", mode="ro")
            snapshot_directories = ("/data/store/cache",)


def test_data_mode_is_written_only_when_it_is_not_the_default() -> None:
    class Modes(Base):
        shared = sdk.Data(mount="/data/shared", mode="ro")
        own = sdk.Data(mount="data/own")

    assert manifest(Modes)["data"] == {
        "own": {"mount": "data/own"},
        "shared": {"mount": "/data/shared", "mode": "ro"},
    }
    with pytest.raises(sdk.AuthorError, match="mode"):
        sdk.Data(mount="data/x", mode="rx")  # type: ignore[arg-type]


def test_the_uses_that_manifest_2_dropped_are_refused_when_the_manifest_is_made() -> (
    None
):
    class Header(Base):
        key = sdk.Credential(use="http_header", scope="api.example.org")

    with pytest.raises(sdk.AuthorError, match="sdk.Need"):
        manifest(Header)


def test_a_file_state_inside_a_snapshot_directory_is_refused(tmp_path: Path) -> None:
    class Kept(Holds):
        snapshot_directories = ("workspace",)

    scratch = tmp_path / "work"
    (scratch / "workspace").mkdir(parents=True)
    (scratch / "other").mkdir()
    (scratch / "workspace" / "a.txt").write_text("x")
    (scratch / "other" / "b.txt").write_text("y")

    def engine(state: object) -> Any:
        return make(
            Kept(state), scratch=scratch, objects=FileObjectBackend(tmp_path / "o")
        )

    engine(fields(file=sdk.FileState(scratch / "other" / "b.txt"))).capture()
    with pytest.raises(sdk.AuthorError, match="snapshot directory"):
        engine(fields(file=sdk.FileState(scratch / "workspace" / "a.txt"))).capture()
    with pytest.raises(sdk.AuthorError, match="snapshot directory"):
        engine(fields(tree=sdk.DirectoryState(scratch / "workspace"))).capture()


def test_output_directories_are_declared_by_the_rules_of_snapshot_directories() -> None:
    class Kept(Base):
        data = sdk.Data(mount="/data/store")
        snapshot_directories = ("workspace",)
        output_directories = ("results", "/data/store/results")

    document = manifest(Kept)
    assert document["output_directories"] == ["results", "/data/store/results"]
    assert "output_directories" not in manifest(Base)


@pytest.mark.parametrize(
    "directories, message",
    [
        (("/elsewhere",), "absolute"),
        (("../up",), "segment"),
        (("a", "a"), "twice"),
        (("a", "a/b"), "inside"),
        ("results", "tuple"),
        (("workspace",), "both a snapshot directory and an output directory"),
        (("workspace/out",), "one inside the other"),
    ],
)
def test_output_directories_are_checked_at_class_creation(
    directories: Any, message: str
) -> None:
    with pytest.raises(sdk.AuthorError, match=message):
        type(
            "Bad",
            (Base,),
            {
                "snapshot_directories": ("workspace",),
                "output_directories": directories,
            },
        )
