"""Reader acceptance and refusals for members introduced in the 0.6 formats."""

from __future__ import annotations

from typing import Any

import pytest

from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.lock.runspec import RunSpec
from tests.support.lock_fixtures import manifest, run_spec

NEW_MEMBERS: dict[str, Any] = {
    "image": {"digest": "sha256:" + "ab" * 32, "reference": "docker.io/x/y:1"},
    "min_isolation": "L3",
    "views": [{"format": "x.view", "version": 1}],
    "snapshot_directories": ["workspace"],
}


def test_manifest_holds_optional_members() -> None:
    document = manifest(version=1, snapshot=True, **NEW_MEMBERS)
    read = Manifest.from_document(document)
    assert (
        read.image is not None and read.image.digest == NEW_MEMBERS["image"]["digest"]
    )
    assert read.snapshot_directories == ("workspace",)
    assert Manifest.from_document(read.to_document()) == read


def test_options_isolation_has_no_default() -> None:
    document: Any = run_spec({})
    del document["options"]["isolation"]
    with pytest.raises(DeclarationError, match="isolation"):
        RunSpec.from_document(document)


def test_the_byte_limit_of_a_capture_is_an_option_with_a_default() -> None:
    document: Any = run_spec({})
    assert RunSpec.from_document(document).options.snapshot_directory_bytes == 16 << 30
    document["options"]["snapshot_directory_bytes"] = 1 << 20
    assert RunSpec.from_document(document).options.snapshot_directory_bytes == 1 << 20
    document["options"]["snapshot_directory_bytes"] = 0
    with pytest.raises(DeclarationError, match="snapshot_directory_bytes"):
        RunSpec.from_document(document)
