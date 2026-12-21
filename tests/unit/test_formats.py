"""The generated format table matches the format registry and the code constants."""

from __future__ import annotations

import ast
import importlib.util
import re
from dataclasses import replace
from pathlib import Path

import pytest

from awere import formats as _formats

_ROOT = Path(__file__).parents[2]
_SOURCES = (_ROOT / "src",)
"""The framework's code: the registry lists the formats that `awere` writes or reads
(the Python SDK's own formats are the SDK's)."""
_TABLE = _ROOT / "spec" / "formats.md"
_ARCHITECTURE = _ROOT / "notes" / "ARCHITECTURE.md"
_PRIVATE_VERSION_CONSTANTS = {"awere.workspace:_MARKER_VERSION"}


def _version_constants() -> set[str]:
    found: set[str] = set()
    for source in _SOURCES:
        for path in sorted(source.rglob("*.py")):
            parts = path.relative_to(source).with_suffix("").parts
            module = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
            for statement in ast.parse(path.read_text()).body:
                targets = (
                    statement.targets
                    if isinstance(statement, ast.Assign)
                    else [statement.target]
                    if isinstance(statement, ast.AnnAssign)
                    else []
                )
                found.update(
                    f"{module}:{target.id}"
                    for target in targets
                    if isinstance(target, ast.Name) and target.id.endswith("VERSION")
                )
    return found


def test_format_table_is_generated_from_the_registry() -> None:
    assert _TABLE.read_text(encoding="utf-8") == _formats.render(), (
        "spec/formats.md is out of date; run `python -m awere.formats spec/formats.md`"
    )


def test_cli_documents_start_at_one() -> None:
    cli = next(
        value for value in _formats.FORMATS if value.title == "Command-line documents"
    )
    assert cli.version_cell() == "1"
    assert cli.reads_cell() == "1 (client)"


def test_architecture_lists_the_current_format_modules() -> None:
    document = _ARCHITECTURE.read_text(encoding="utf-8")
    assert document == _formats.update_modules(document), (
        "the format-to-module table in notes/ARCHITECTURE.md is out of date; run "
        "`python -m awere.formats --modules notes/ARCHITECTURE.md`"
    )


def test_the_specification_cites_no_internal_modules() -> None:
    """Internal module paths belong to `notes/ARCHITECTURE.md`, not to the spec."""
    identifiers = {value.identifier_text() for value in _formats.FORMATS}
    dotted = re.compile(r"(?<!vnd\.)\bawere(?:\.[a-z][a-z_-]*)+")
    sdk = re.compile(r"\bawere_sdk\._")

    def internal(token: str) -> bool:
        # A format identifier such as `awere.run-export` and the CLI schema family
        # `awere.cli` are not module paths.
        if token in identifiers or token == "awere.cli":
            return False
        try:
            return importlib.util.find_spec(token) is not None
        except ImportError:  # an attribute or a word, not a module
            return False

    found = [
        f"{path.relative_to(_ROOT)}:{number}"
        for path in sorted((_ROOT / "spec").rglob("*"))
        if path.suffix in {".md", ".json"}
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1)
        if sdk.search(line) or any(internal(m.group()) for m in dotted.finditer(line))
    ]
    assert found == []


def test_every_version_constant_is_registered() -> None:
    referenced = {
        constant.path for value in _formats.FORMATS for constant in value.constants()
    }
    assert _version_constants() - referenced == _PRIVATE_VERSION_CONSTANTS


def test_registry_entries_resolve_and_are_well_formed() -> None:
    titles = [value.title for value in _formats.FORMATS]
    assert len(titles) == len(set(titles))
    for value in _formats.FORMATS:
        for constant in value.constants():
            constant.value()
        assert value.identifier_text()
        assert value.version_cell()
        assert value.reads_cell()
        assert value.encoding
        assert bool(value.versions) != bool(value.version_text)
        read = {item for item in value.reads if isinstance(item, _formats.Constant)}
        if read:
            assert set(value.versions) <= read, value.title


def test_registry_adds_no_load_time_awere_import() -> None:
    tree = ast.parse(Path(_formats.__file__).read_text())
    for statement in tree.body:
        if isinstance(statement, ast.Import):
            assert all(not a.name.startswith("awere") for a in statement.names)
        elif isinstance(statement, ast.ImportFrom):
            assert not (statement.module or "").startswith("awere")


def test_formats_without_a_released_baseline_start_at_one() -> None:
    for value in _formats.FORMATS:
        if value.released_cell() == "none":
            versions = (
                [constant.plain() for constant in value.versions]
                if value.versions
                else [value.version_cell()]
            )
            assert all(version in ("1", "1.0") for version in versions), value.title


def test_a_format_version_moves_one_step_from_the_last_release() -> None:
    """Check current versions against the baseline recorded for the last release."""
    for value in _formats.FORMATS:
        if not value.released:
            continue
        for gap, released, constant in zip(
            value.release_gaps(), value.released, value.versions, strict=True
        ):
            assert gap <= 1, (
                f"{value.title}: {constant.path} is {constant.plain()} but was "
                f"{released} at the last release. A new format starts at "
                f"{value.new_start} and a published format moves at most one step."
            )


@pytest.mark.parametrize(
    ("released", "current", "expected_gap"),
    [
        pytest.param("1", 1, 0, id="unchanged"),
        pytest.param("1", 2, 1, id="one-step"),
        pytest.param("1", 3, 2, id="skipped-version"),
        pytest.param(_formats.NEW, 1, 0, id="new-at-one"),
        pytest.param(_formats.NEW, 2, None, id="new-above-one"),
    ],
)
def test_release_gaps_for_recorded_and_new_versions(
    released: str,
    current: int,
    expected_gap: int | None,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(_formats, "example_version", current, raising=False)
    format_version = _formats.Format(
        title="Example",
        identifier="example",
        versions=(_formats.Constant("awere.formats", "example_version"),),
        format_class=_formats.FormatClass.OPERATIONAL,
        encoding="JSON",
        reads=(),
        owner="",
        group=_formats.Group.FORMAT,
        released=(released,),
    )
    (gap,) = format_version.release_gaps()
    if expected_gap is None:
        assert gap > 1
    else:
        assert gap == expected_gap


def test_release_gaps_count_integer_and_protocol_steps() -> None:
    assert _formats._steps("13", "14") == 1
    assert _formats._steps("13", "15") == 2
    assert _formats._steps("10.11", "10.12") == 1
    assert _formats._steps("10.11", "10.13") == 2
    assert _formats._steps("2.4", "3.0") == 1
    assert _formats._steps("2.4", "3.1") > 1
    assert _formats._steps("1", "1.0") > 1


def test_release_summary_lists_changed_and_new_formats_only() -> None:
    # A synthetic baseline, so the test does not depend on the last release tag.
    by_title = {value.title: value for value in _formats.FORMATS}
    formats = (
        replace(by_title["Run spec (contract 1.0)"], released=("0",)),
        replace(
            by_title["Sealed export (envelope encryption)"], released=(_formats.NEW,)
        ),
        by_title["Verification report"],
        replace(by_title["Run export"], released=("1",)),
    )
    summary = _formats.render_release_summary(formats)
    assert "| Run spec (contract 1.0) | 0 | 1 |" in summary
    assert "| Sealed export (envelope encryption) | new | 1 |" in summary
    assert "| Verification report | none | 1 |" in summary
    assert "Run export" not in summary


def test_registry_reads_match_the_shared_version_refusals() -> None:
    from awere.base.versions import READS

    by_id = {value.identifier_text(): value for value in _formats.FORMATS}
    for identifier, description in READS.items():
        if " to " in description:
            first, last = description.split(" to ")
            prefix, _, low = first.rpartition(".")
            high = last.removeprefix(prefix + ".") if prefix else last
            versions = [
                f"{prefix}.{version}" if prefix else str(version)
                for version in range(int(low), int(high) + 1)
            ]
        else:
            versions = description.split(" and ")
        assert by_id[identifier].reads_cell().replace("`", "").split("; ") == versions


def test_recording_selection_is_in_the_format_registry() -> None:
    assert any(
        item.identifier_text() == "awere.run.recording-selected"
        and item.group is _formats.Group.RECORD
        for item in _formats.FORMATS
    )
    assert "`run.recording_selected`" in _TABLE.read_text(encoding="utf-8")
