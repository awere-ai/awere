"""Schema packages and the schema pool (S6 6.2 and S11 11.3).

`awere schema check DIR` checks a package: its descriptor and layout, every document,
the file names against the ids and versions, that every id lies under the package's
name, that no (id, version) repeats, that each minor is a valid minor of the previous
one, and that every vector passes. `awere install DIR` adds a packed release's
documents to the experiment's pool: identical documents are skipped, a different document under a pooled
(id, version) is refused, and a built-in id is refused even with identical content.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from awere.base.schema import Version, read_schema
from awere.cli import main
from awere.release.packing import pack as pack_release
from awere.release.reader import checks_for_schemas
from awere.schemas.builtin import builtin_document, builtin_ids, builtin_schemas
from tests.support.releases import write_release
from tests.support.schema_packages import schema

OBSERVATION = schema(
    "bob.chess.observation",
    {"type": "Observation"},
    types={"Observation": {"type": "struct", "fields": {"fen": {"type": "string"}}}},
)
OBSERVATION_1_1 = {
    **OBSERVATION,
    "version": "1.1",
    "types": {
        "Observation": {
            "type": "struct",
            "fields": {
                "fen": {"type": "string"},
                "turn": {"type": "int", "optional": True, "default": 0},
            },
        }
    },
}


def _package(
    tmp_path: Path, *documents: dict[str, Any], name: str = "bob.chess"
) -> Path:
    return write_release(tmp_path / "chess", name, documents or (OBSERVATION,))


def _cli(capsys: pytest.CaptureFixture[str], *arguments: object) -> tuple[int, Any]:
    code = main([*map(str, arguments), "--json"])
    output = capsys.readouterr().out
    return code, json.loads(output) if output.strip() else None


def _codes(directory: Path) -> list[str]:
    return [problem.code for problem in checks_for_schemas(directory).problems]


def test_a_valid_package_checks_with_its_vectors(tmp_path: Path, capsys) -> None:
    package = _package(tmp_path, OBSERVATION, OBSERVATION_1_1)
    (package / "vectors/bob.chess.observation").mkdir(parents=True)
    (package / "vectors/bob.chess.observation/1.1.json").write_text(
        json.dumps(
            {
                "format": "awere.schema-vectors",
                "version": 1,
                "cases": [
                    {
                        "name": "default",
                        "value": {"fen": "x"},
                        "ok": {"fen": "x", "turn": 0},
                    },
                    {"name": "wrong type", "value": {"fen": 1}, "error": "/fen"},
                    {
                        "name": "by type",
                        "type": "Observation",
                        "value": {"fen": "y"},
                        "ok": {"fen": "y", "turn": 0},
                    },
                ],
            }
        )
    )
    checked = checks_for_schemas(package)
    assert checked.ok and checked.name == "bob.chess"
    assert [str(s.version) for s in checked.schemas()] == ["1.0", "1.1"]
    code, document = _cli(capsys, "schema", "check", package)
    assert code == 0 and document["ok"] is True
    assert [d["id"] for d in document["documents"]] == ["bob.chess.observation"] * 2
    assert "problems" not in document


def test_file_names_must_match_the_id_and_version(tmp_path: Path) -> None:
    package = _package(tmp_path)
    (package / "schemas/bob.chess.observation/1.0.json").rename(
        package / "schemas/bob.chess.observation/2.0.json"
    )
    assert _codes(package) == ["schema_file_name_invalid"]
    (package / "schemas/bob.chess.observation/2.0.json").rename(
        package / "schemas/bob.chess.observation/3.0.json"
    )
    assert _codes(package) == ["schema_file_name_invalid"]


def test_one_document_per_id_and_version(tmp_path: Path) -> None:
    package = _package(tmp_path)
    copy = dict(OBSERVATION, description="the same id and version again")
    (package / "schemas/bob.chess.observation/2.0.json").write_text(json.dumps(copy))
    assert "schema_duplicate" in _codes(package)


def test_a_minor_must_evolve_from_the_previous_one(tmp_path: Path) -> None:
    broken = {
        **OBSERVATION,
        "version": "1.1",
        "types": {
            "Observation": {"type": "struct", "fields": {"fen": {"type": "int"}}}
        },
    }
    assert _codes(_package(tmp_path, OBSERVATION, broken)) == ["schema_minor_invalid"]
    major = {**broken, "version": "2.0"}
    assert _codes(_package(tmp_path / "next", OBSERVATION, major)) == []


def test_every_vector_must_pass(tmp_path: Path, capsys) -> None:
    package = _package(tmp_path)
    (package / "vectors/bob.chess.observation").mkdir(parents=True)
    vectors = package / "vectors/bob.chess.observation/1.0.json"
    vectors.write_text(
        json.dumps(
            {
                "format": "awere.schema-vectors",
                "version": 1,
                "cases": [{"name": "says ok", "value": {"fen": 3}, "ok": {"fen": 3}}],
            }
        )
    )
    assert _codes(package) == ["schema_vector_failed"]
    vectors.rename(package / "vectors/bob.chess.observation/2.0.json")
    assert _codes(package) == ["release_entry_unknown"]


def _experiment(tmp_path: Path, capsys) -> Path:
    directory = tmp_path / "study"
    assert _cli(capsys, "init", directory)[0] == 0
    return directory


def _packed(path: Path, *documents: dict[str, Any], version: str = "0.1.0") -> Path:
    source = write_release(
        path.with_name(path.name + "-source"), "bob.chess", documents
    )
    manifest = source / "awere-release.json"
    values = json.loads(manifest.read_text())
    manifest.write_text(json.dumps({**values, "release_version": version}))
    pack_release(source, path)
    return path


def test_import_adds_skips_identical_and_refuses_a_conflict(
    tmp_path: Path, capsys
) -> None:
    study = _experiment(tmp_path, capsys)
    package = _packed(tmp_path / "release", OBSERVATION)
    code, document = _cli(capsys, "install", package, "-e", study)
    assert code == 0 and document["kind"] == "release" and document["added"]
    [entry] = document["schemas"]
    assert entry["id"] == "bob.chess.observation" and entry["added"] is True
    pooled = study / ".awere" / "schemas" / "bob.chess.observation" / "1.0.json"
    assert pooled.is_file() and not pooled.stat().st_mode & 0o222

    code, document = _cli(capsys, "install", package, "-e", study)
    assert code == 0 and document["added"] is False

    changed = dict(OBSERVATION, description="changed under the same version")
    other = _packed(tmp_path / "other", changed, version="0.1.1")
    code, document = _cli(capsys, "install", other, "-e", study)
    assert code == 2 and document["refusals"][0]["code"] == "schema_conflict"
    assert "sha256:" in document["refusals"][0]["why"]

    code, document = _cli(capsys, "list", "schemas", "-e", study)
    assert code == 0 and document["format"] == "awere.cli.schemas"
    assert [(s["id"], s["version"]) for s in document["schemas"]] == [
        ("bob.chess.observation", "1.0")
    ]


def test_show_reads_one_installed_schema_in_a_protected_experiment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    study = tmp_path / "study"
    assert _cli(capsys, "init", study, "--protect-data")[0] == 0
    schema_id = str(OBSERVATION["id"])
    package = _packed(tmp_path / "release", OBSERVATION)
    code, installed = _cli(capsys, "install", package, "-e", study)
    assert code == 0
    pool = study / ".awere/schemas"
    broken = pool / "unrelated"
    broken.mkdir()
    (broken / "1.0.json").write_text("corrupt")
    selector = f"{schema_id}@1.0"
    assert main(["show", "schema", selector, "-e", str(study)]) == 0
    shown = capsys.readouterr().out
    assert json.loads(shown) == OBSERVATION and '\n  "format": ' in shown
    code, document = _cli(capsys, "show", "schema", schema_id, "-e", study)
    assert code == 0
    assert document == {
        "format": "awere.cli.schema-document",
        "version": 1,
        "digest": installed["schemas"][0]["digest"],
        "document": OBSERVATION,
    }
    package = _packed(tmp_path / "minor", OBSERVATION, OBSERVATION_1_1, version="0.1.1")
    assert _cli(capsys, "install", package, "-e", study)[0] == 0
    for name, refusal in (
        (schema_id, "schema_ambiguous"),
        (f"{schema_id}@2.0", "schema_unknown"),
        ("../experiment", "schema_unknown"),
        (f"{schema_id}@².0", "schema_unknown"),
    ):
        code, result = _cli(capsys, "show", "schema", name, "-e", study)
        assert code == 2 and result["refusals"][0]["code"] == refusal
    code, document = _cli(capsys, "show", "schema", f"{schema_id}@1.1", "-e", study)
    assert code == 0 and document["document"] == OBSERVATION_1_1


def test_a_refused_import_adds_nothing(tmp_path: Path, capsys) -> None:
    study = _experiment(tmp_path, capsys)
    bad = _packed(tmp_path / "bad", OBSERVATION)
    path = bad / "schemas" / "bob.chess.observation" / "1.0.json"
    path.rename(path.with_name("2.0.json"))
    code, document = _cli(capsys, "install", bad, "-e", study)
    assert code == 2 and document["refusals"][0]["code"] == "schema_file_name_invalid"
    assert list((study / ".awere" / "schemas").iterdir()) == []


def test_install_refuses_a_schema_id_containing_a_slash(tmp_path: Path, capsys) -> None:
    study = _experiment(tmp_path, capsys)
    package = _packed(tmp_path / "release", OBSERVATION)
    path = package / "schemas/bob.chess.observation/1.0.json"
    path.chmod(0o644)
    path.write_text(json.dumps({**OBSERVATION, "id": "bob.chess.ob/servation"}))

    code, document = _cli(capsys, "install", package, "-e", study)
    assert code == 2
    [refusal] = document["refusals"]
    assert refusal["code"] == "schema_invalid"
    assert refusal["class"] == "engineering"
    assert "/id" in refusal["why"] or refusal.get("pointer") == "/id"
    assert list((study / ".awere" / "schemas").iterdir()) == []


@pytest.mark.parametrize(
    "schema_id, version",
    [(schema.id, schema.version) for schema in builtin_schemas()],
)
def test_a_builtin_id_is_never_imported(
    tmp_path: Path, capsys, schema_id: str, version: Version
) -> None:
    study = _experiment(tmp_path, capsys)
    document = builtin_document(schema_id, version)
    assert document is not None
    package = _packed(tmp_path / "copy", OBSERVATION)
    path = package / "schemas" / schema_id / f"{version}.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps(document))
    code, refused = _cli(capsys, "install", package, "-e", study)
    assert code == 2 and refused["refusals"][0]["code"] == "schema_id_builtin"
    assert list((study / ".awere" / "schemas").iterdir()) == []


def test_the_builtin_schema_documents_are_valid() -> None:
    """The implementation loads its copy of the normative built-in schemas."""
    from tests.support.builtin_schemas import PACKAGE

    documents = []
    for path in (PACKAGE / "schemas").glob("*.json"):
        document = read_schema(path)
        assert (
            path.name == f"{document.id.removeprefix('awere.')}-{document.version}.json"
        )
        documents.append((document.id, document.version))
    assert len(documents) == len(set(documents))
    assert set(documents) == {(s.id, s.version) for s in builtin_schemas()}


def test_the_implementations_copy_is_generated_and_s11_refers_to_the_package() -> None:
    from tests.support.builtin_schemas import (
        PACKAGE,
        S11,
        copy_files,
        package_files,
        s11_cli_schema,
    )

    regenerate = "regenerate it: python -m tests.support.builtin_schemas"
    assert copy_files() == package_files(), regenerate
    assert s11_cli_schema() == PACKAGE / "schemas" / "cli-1.0.json"
    assert '"format": "awere.schema"' not in S11.read_text(encoding="utf-8")


def test_the_builtin_cli_schema_is_the_document_of_s11() -> None:
    from tests.support.cli_documents import _spec

    assert builtin_document("awere.cli", Version(1, 0)) == _spec()[0].document


def test_builtin_and_repository_schema_ids_follow_the_id_rule() -> None:
    """The id rule is a convention, checked for the built-ins and our own packages."""
    import re

    segment = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")
    for schema_id in builtin_ids():
        parts = schema_id.split(".")
        assert parts[0] == "awere" and all(segment.fullmatch(p) for p in parts), (
            schema_id
        )
    root = Path(__file__).parents[2]
    for descriptor in [
        *root.glob("examples/**/awere-release.json"),
        *root.glob("tests/**/awere-release.json"),
    ]:
        for schema_ in checks_for_schemas(descriptor.parent).schemas():
            assert all(segment.fullmatch(p) for p in schema_.id.split(".")), schema_.id


def test_another_vector_version_is_the_shared_version_refusal(
    tmp_path: Path, capsys
) -> None:
    package = _package(tmp_path)
    (package / "vectors/bob.chess.observation").mkdir(parents=True)
    (package / "vectors/bob.chess.observation/1.0.json").write_text(
        json.dumps({"format": "awere.schema-vectors", "version": 2, "cases": []})
    )
    assert _codes(package) == ["version_unsupported"]
    packed = _packed(tmp_path / "packed", OBSERVATION)
    directory = packed / "vectors" / "bob.chess.observation"
    directory.mkdir(parents=True)
    (directory / "1.0.json").write_bytes(
        (package / "vectors/bob.chess.observation/1.0.json").read_bytes()
    )
    study = _experiment(tmp_path, capsys)
    code, document = _cli(capsys, "install", packed, "-e", study)
    assert code == 2
    [refusal] = document["refusals"]
    assert refusal["code"] == "version_unsupported"
    assert "version 2 of awere.schema-vectors" in refusal["why"]


def test_dot_entries_are_ignored_at_every_level(tmp_path: Path, capsys) -> None:
    package = _package(tmp_path)
    (package / ".git").mkdir()
    (package / ".git" / "HEAD").write_text("ref: refs/heads/main\n")
    (package / ".DS_Store").write_bytes(b"\0\1")
    (package / "schemas" / ".gitkeep").write_text("")
    (package / "vectors/bob.chess.observation").mkdir(parents=True)
    (package / "vectors" / ".gitkeep").write_text("")
    checked = checks_for_schemas(package)
    assert checked.ok, checked.problems
    assert [d.path.name for d in checked.documents] == ["1.0.json"]
    packed = _packed(tmp_path / "packed", OBSERVATION)
    (packed / ".DS_Store").write_bytes(b"\0\1")
    (packed / "schemas" / ".gitkeep").touch()
    study = _experiment(tmp_path, capsys)
    code, document = _cli(capsys, "install", packed, "-e", study)
    assert code == 0 and document["added"] is True
    assert sorted(p.name for p in (study / ".awere" / "schemas").iterdir()) == [
        "bob.chess.observation"
    ]


def test_each_schema_code_has_one_class(tmp_path: Path, capsys) -> None:
    """A different document under a recorded (id, version) is validity; a malformed
    package or document is engineering (S10 §10.1 and docs/reference/refusal-codes.md)."""
    study = _experiment(tmp_path, capsys)
    package = _packed(tmp_path / "release", OBSERVATION)
    assert _cli(capsys, "install", package, "-e", study)[0] == 0
    changed = dict(OBSERVATION, description="changed under the same version")
    other = _packed(tmp_path / "other", changed, version="0.1.1")
    code, document = _cli(capsys, "install", other, "-e", study)
    assert document["refusals"][0]["code"] == "schema_conflict"
    assert document["refusals"][0]["class"] == "validity"
    bad = _packed(tmp_path / "bad", OBSERVATION)
    path = bad / "schemas/bob.chess.observation/1.0.json"
    path.rename(path.with_name("2.0.json"))
    code, document = _cli(capsys, "install", bad, "-e", study)
    assert document["refusals"][0]["code"] == "schema_file_name_invalid"
    assert document["refusals"][0]["class"] == "engineering"
    broken = _packed(tmp_path / "broken", OBSERVATION)
    path = broken / "schemas/bob.chess.observation/1.0.json"
    path.chmod(0o644)
    path.write_text("{")
    code, document = _cli(capsys, "install", broken, "-e", study)
    assert document["refusals"][0]["code"] == "schema_invalid"
    assert document["refusals"][0]["class"] == "engineering"
    pooled = study / ".awere" / "schemas" / "bob.chess.observation" / "1.0.json"
    pooled.chmod(0o644)
    pooled.write_text("{")
    code, document = _cli(capsys, "list", "schemas", "-e", study)
    assert document["refusals"][0]["code"] == "schema_invalid"
    assert document["refusals"][0]["class"] == "engineering"


def test_import_of_a_package_directory_with_a_key_is_a_usage_error(
    tmp_path: Path, capsys
) -> None:
    study = _experiment(tmp_path, capsys)
    package = _package(tmp_path)
    code = main(["install", str(package), "-e", str(study), "--key", "AWERE_TEST_KEY"])
    assert code == 64
    assert "--key" in capsys.readouterr().err
    assert list((study / ".awere" / "schemas").iterdir()) == []


def test_import_of_a_loose_schema_file_names_releases(tmp_path: Path, capsys) -> None:
    study = _experiment(tmp_path, capsys)
    loose = tmp_path / "observation.json"
    loose.write_text(json.dumps(OBSERVATION))
    code, document = _cli(capsys, "import", loose, "-e", study)
    assert code == 2
    [refusal] = document["refusals"]
    assert refusal["code"] == "file_unknown"
    assert "schema document" in refusal["why"] and "packed release" in refusal["why"]
    assert "packed release" in refusal["fix"] and "working store" not in refusal["fix"]


def test_init_of_an_experiment_directory_says_it_is_one(tmp_path: Path, capsys) -> None:
    study = _experiment(tmp_path, capsys)
    code, document = _cli(capsys, "init", study)
    assert code == 2
    [refusal] = document["refusals"]
    assert refusal["code"] == "experiment_exists"
    assert "experiment.json" in refusal["why"] and "not empty" not in refusal["why"]
