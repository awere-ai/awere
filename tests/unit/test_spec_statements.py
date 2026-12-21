"""Spec and architecture statements that name current implementation values.

The format table is generated from the registry. Version references written by hand
must also match the versions in use.
"""

from __future__ import annotations

from pathlib import Path

from awere.attempt.checkpoints import CHECKPOINT_FORMAT_VERSION
from awere.base.protocol.constants import MAJOR
from awere.export.checkpoint_file import CHECKPOINT_FILE_VERSION
from awere.lock.lock import LOCK_FORMAT_VERSION
from awere.storage.objects.store import ROW_BYTES

_ROOT = Path(__file__).parents[2]
_SPEC = _ROOT / "spec"


def _text(name: str) -> str:
    return " ".join((_SPEC / name).read_text(encoding="utf-8").split())


def test_annexes_name_the_current_persistence_format_versions() -> None:
    assert f"`awere.lock` version {LOCK_FORMAT_VERSION}" in _text("S6B-lock-format.md")
    assert f'| `"awere.checkpoint"`, {CHECKPOINT_FORMAT_VERSION} |' in _text(
        "S7B-record-formats.md"
    )
    assert f"(`awere.checkpoint-file` {CHECKPOINT_FILE_VERSION})" in _text(
        "S7A-export-formats.md"
    )


def test_s2_names_the_current_protocol() -> None:
    assert f"implement protocol {MAJOR} directly" in _text("S2-component-model.md")


def test_architecture_names_the_largest_object_kept_as_a_row() -> None:
    architecture = (_ROOT / "notes" / "ARCHITECTURE.md").read_text(encoding="utf-8")
    persistence = architecture.split("## 9. Reference persistence implementation", 1)[
        1
    ].split("## 10.", 1)[0]
    assert ROW_BYTES == 1024 * 1024
    assert f"objects of up to {ROW_BYTES // (1024 * 1024)} MiB" in persistence
