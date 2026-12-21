"""`awere.__version__` is the literal in the source and equals the project's version."""

import tomllib
from pathlib import Path

import pytest

import awere
from awere import version as _version

PYPROJECT = Path(__file__).resolve().parents[2] / "pyproject.toml"


def test_the_version_in_the_source_is_the_project_version() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert project["version"] == _version.__version__ == awere.__version__


def test_the_version_is_not_read_from_installed_metadata() -> None:
    assert "importlib" not in Path(_version.__file__).read_text(encoding="utf-8")


def test_awere_depends_on_no_sdk() -> None:
    """`awere` has no dependency on `awere-sdk`; the SDK is a
    development dependency of the framework's tests only."""
    from importlib.metadata import requires

    assert not any(item.startswith("awere-sdk") for item in requires("awere") or [])


@pytest.mark.parametrize("package", ["awere-sdk", "awere-verify"])
@pytest.mark.parametrize("name", ["LICENSE", "NOTICE"])
def test_package_licence_files_match_the_root(package: str, name: str) -> None:
    root = PYPROJECT.parent
    assert (root / "packages" / package / name).read_bytes() == (
        root / name
    ).read_bytes()
