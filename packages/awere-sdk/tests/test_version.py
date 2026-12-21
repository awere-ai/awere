"""`awere_sdk.__version__` is the literal in the source and equals the project's version."""

import tomllib
from pathlib import Path

import awere_sdk
from awere_sdk import _version

PYPROJECT = Path(__file__).resolve().parents[1] / "pyproject.toml"


def test_the_version_in_the_source_is_the_project_version() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert project["name"] == "awere-sdk"
    assert project["version"] == _version.__version__


def test_the_version_is_not_read_from_installed_metadata() -> None:
    assert "importlib" not in Path(_version.__file__).read_text(encoding="utf-8")


def test_the_top_level_exports_the_version() -> None:
    project = tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))["project"]
    assert awere_sdk.__version__ == _version.__version__ == project["version"]
    assert "__version__" in awere_sdk.__all__
