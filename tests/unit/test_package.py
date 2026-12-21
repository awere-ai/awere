"""Package bootstrap tests."""

import subprocess
import sys
import tomllib
from pathlib import Path

import pytest

import awere
import awere.base.canonical as canonical
from awere.base.canonical import canonical_json_bytes

RUNTIME_MODULES = (
    "awere.attempt",
    "awere.launch",
    "awere.localrun",
    "awere.runs",
    "awere.storage",
)


def test_package_exposes_version() -> None:
    """The source package exposes the version of its pyproject (`tools/bump_version.py` sets both)."""
    project = tomllib.loads((Path(__file__).parents[2] / "pyproject.toml").read_text())
    assert awere.__version__ == project["project"]["version"]
    assert awere.__file__ is not None
    assert "/src/awere/" in awere.__file__.replace("\\", "/")


def test_the_top_level_exports_only_the_version() -> None:
    """The package declares only its version for export. Run commands live in the CLI (S11)."""
    assert awere.__all__ == ["__version__"]
    for name in ("plan", "run", "start", "restore", "derive", "open_run", "Agent"):
        with pytest.raises(AttributeError):
            getattr(awere, name)


def test_a_fresh_import_shows_only_the_version_among_the_public_names() -> None:
    """A fresh import exposes only the version alongside private and special names."""
    completed = subprocess.run(
        (
            sys.executable,
            "-c",
            "import awere; print([n for n in dir(awere) if not n.startswith('_')])",
        ),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "[]"


def _assert_import_does_not_load_runtime(module: str) -> None:
    check = """
import importlib
import sys

importlib.import_module(sys.argv[1])
loaded = sorted(
    name for name in sys.modules
    if any(name == root or name.startswith(root + ".") for root in sys.argv[2:])
)
assert not loaded, loaded
"""
    completed = subprocess.run(
        (sys.executable, "-c", check, module, *RUNTIME_MODULES),
        check=False,
        capture_output=True,
        text=True,
    )
    assert completed.returncode == 0, completed.stderr


def test_importing_the_top_level_does_not_start_the_runtime() -> None:
    _assert_import_does_not_load_runtime("awere")


def test_canonical_serialization_has_one_deliberate_public_export() -> None:
    assert canonical.__all__ == ["JsonValue", "canonical_json_bytes"]
    assert canonical_json_bytes({"b": 2, "a": 1}) == b'{"a":1,"b":2}'


def test_contract_import_does_not_initialize_runtime_or_storage() -> None:
    _assert_import_does_not_load_runtime("awere.values")


@pytest.mark.parametrize("name", ["awere.sdk", "awere.schema", "awere.canonical"])
def test_the_runtime_moved_to_awere_sdk_without_shims(name: str) -> None:
    """`awere.sdk` and `awere.schema` are `awere_sdk` and `awere.base.schema` (no aliases)."""
    import importlib

    with pytest.raises(ModuleNotFoundError):
        importlib.import_module(name)
