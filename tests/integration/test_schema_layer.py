"""The schema layer through the command line, over real hosts (S6 6.2 and S7 7.4).

- Planning resolves schemas from the built-ins and the experiment's schema pool; a
  missing one is `schema_unresolved` with the fix to install its release.
- A run directory and its run export carry the schemas the lock names (not the
  built-ins), checked against the lock's digests when written and when read.
- An experiment export carries the schema pool and `init --from` restores it.
- A component package that carries a schema is refused at import.
- `component check --schemas DIR` uses the given releases, and inside an experiment its
  pool as well; both init routes give a component and a release source that pass it.
- The CLI gaps: `awere --version`, `--expect-root DIGEST`, and the completeness,
  warnings and counts of a run export in `read summary`.
"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import pytest

from awere.cli import main
from awere.version import __version__
from examples.__main__ import packed_example
from tests.support.cli_documents import check as check_document
from tests.support.releases import pool_from_releases

pytestmark = pytest.mark.integration


def example() -> Path:
    return packed_example("turn-based")


def package_path(name: str) -> Path:
    return example() / "build" / "components" / f"turn-based-{name}"


WRONG_ROOT = "sha256:" + "0" * 64


class Called:
    def __init__(self, status: int, out: str, err: str) -> None:
        self.status = status
        self.out = out
        self.err = err

    @property
    def document(self) -> dict[str, Any]:
        (line,) = self.out.splitlines()
        document = json.loads(line)
        check_document(document)  # every document conforms to S11 11.4
        return document


def call(*argv: str | Path) -> Called:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = main([str(a) for a in argv])
    return Called(status, out.getvalue(), err.getvalue())


def refused(called: Called) -> str:
    assert called.status == 2, called.out + called.err
    if not called.out:  # without --json, the refusal is text on standard error
        return called.err.splitlines()[0].rsplit(" ", 1)[1]
    return str(called.document["refusals"][0]["code"])


def experiment(path: Path, *, schemas: bool = True) -> Path:
    assert call("init", path).status == 0
    if schemas:
        pool_from_releases(path / ".awere" / "schemas", [example() / "build"])
    return path


class Recorded:
    """One run of the turn-based example and its run export."""

    def __init__(self, root: Path) -> None:
        self.experiment = experiment(root / "study")
        started = call(
            "run", example() / "run-spec.json", "-e", self.experiment, "-n", "base",
            "--json",
        )  # fmt: skip
        assert started.status == 0, started.out + started.err
        self.run = str(started.document["run_id"])
        self.directory = self.experiment / ".awere" / "runs" / self.run
        self.export = root / "base.awere-run"
        exported = call(
            "export", "run", self.run, "-e", self.experiment, "-o", self.export,
            "--json",
        )  # fmt: skip
        assert exported.status == 0, exported.out + exported.err
        self.root = str(exported.document["content_root"])


@pytest.fixture(scope="module")
def recorded(tmp_path_factory: pytest.TempPathFactory) -> Recorded:
    return Recorded(tmp_path_factory.mktemp("schema-layer"))


def _lock_schemas(recorded: Recorded) -> dict[str, str]:
    from awere.localrun.run import store_lock

    return dict(store_lock(recorded.directory).schemas)


def test_planning_without_the_schemas_is_unresolved_with_the_fix(
    tmp_path: Path,
) -> None:
    bare = experiment(tmp_path / "bare", schemas=False)
    planned = call("run", "--plan", example() / "run-spec.json", "-e", bare, "--json")
    assert planned.status == 2
    refusals = planned.document["refusals"]
    assert {r["code"] for r in refusals} == {"schema_unresolved"}
    assert all("install the release" in r["fix"] for r in refusals)
    human = call("run", "--plan", example() / "run-spec.json", "-e", bare)
    assert human.status == 2
    assert human.err.count("schema_unresolved") == 1, human.err
    assert str(example() / "build") in human.err
    pool_from_releases(bare / ".awere" / "schemas", [example() / "build"])
    assert call("run", "--plan", example() / "run-spec.json", "-e", bare).status == 0


def test_the_run_directory_and_its_export_carry_the_locks_schemas(
    recorded: Recorded,
) -> None:
    locked = _lock_schemas(recorded)
    assert locked and all(not key.startswith("awere.") for key in locked)
    carried = {
        f"{path.parent.name}@{path.stem}"
        for path in (recorded.directory / "schemas").glob("*/*.json")
    }
    assert carried == set(locked)
    with zipfile.ZipFile(recorded.export) as archive:
        members = {
            name.removeprefix("schemas/")
            for name in archive.namelist()
            if name.startswith("schemas/")
        }
        root = json.loads(archive.read("run-export.json"))
    assert members == {
        f"{key.rpartition('@')[0]}/{key.rpartition('@')[2]}.json" for key in locked
    }
    entries = root["content"]["schemas"]
    assert {e["path"]: e["digest"] for e in entries} == {
        f"schemas/{key.rpartition('@')[0]}/{key.rpartition('@')[2]}.json": digest
        for key, digest in locked.items()
    }


def test_a_tampered_schema_is_refused_on_write_and_on_read(
    recorded: Recorded, tmp_path: Path
) -> None:
    # On write: the run directory's copy is not the document the lock records.
    copy = tmp_path / "study"
    shutil.copytree(recorded.experiment, copy)
    run = copy / ".awere" / "runs" / recorded.run
    target = next((run / "schemas").glob("*/*.json"))
    target.chmod(0o644)
    document = json.loads(target.read_text())
    document["description"] = "changed after the run"
    target.write_text(json.dumps(document))
    written = call(
        "export", "run", recorded.run, "-e", copy, "-o", tmp_path / "x.awere-run",
        "--json",
    )  # fmt: skip
    assert refused(written) == "export_failed"
    assert "not the document its lock records" in written.document["refusals"][0]["why"]
    # On read: a member that differs from the digest the content lists.
    forged = tmp_path / "forged.awere-run"
    with (
        zipfile.ZipFile(recorded.export) as source,
        zipfile.ZipFile(forged, "w") as sink,
    ):
        for info in source.infolist():
            data = source.read(info)
            if info.filename.startswith("schemas/"):
                data = data.replace(b'"version":"1.0"', b'"version":"1.0" ')
            sink.writestr(info, data)
    read = call("read", "summary", "--path", forged, "--json")
    assert read.status == 2
    assert "schema member" in read.document["refusals"][0]["why"]


def test_an_import_of_the_export_does_not_fill_the_pool_and_reads_its_schemas(
    recorded: Recorded, tmp_path: Path
) -> None:
    other = experiment(tmp_path / "other", schemas=False)
    imported = call("import", recorded.export, "-e", other, "--json")
    assert imported.status == 0 and imported.document["kind"] == "run_export"
    listed = call("list", "schemas", "-e", other, "--json").document
    assert listed["schemas"] == []
    # A rerun plans again and needs the schemas in the pool.
    for component in ("world", "agent"):
        assert call("install", package_path(component), "-e", other).status == 0
    assert refused(call("rerun", recorded.run, "-e", other, "--json")) == (
        "schema_unresolved"
    )


def test_an_experiment_export_carries_the_schema_pool(
    recorded: Recorded, tmp_path: Path
) -> None:
    out = tmp_path / "study.awere-exp"
    exported = call(
        "export", "experiment", "-e", recorded.experiment, "-o", out, "--json"
    )
    assert exported.status == 0, exported.out + exported.err
    pooled = call("list", "schemas", "-e", recorded.experiment, "--json").document
    # One shape of a pool schema in every CLI document: SchemaEntry.
    keys = pooled["schemas"]
    assert keys and exported.document["schemas"] == keys
    root = exported.document["content_root"]
    assert refused(
        call("init", tmp_path / "wrong", "--from", out, "--expect-root", WRONG_ROOT,
             "--json")
    ) == ("export_root_mismatch")  # fmt: skip
    assert not (tmp_path / "wrong").exists()
    loaded = call(
        "init", tmp_path / "copy", "--from", out, "--expect-root", root, "--json"
    )
    assert loaded.status == 0 and loaded.document["schemas"] == keys
    assert loaded.document["kind"] == "loaded"
    again = call("list", "schemas", "-e", tmp_path / "copy", "--json").document
    assert again["schemas"] == pooled["schemas"]
    assert call("gc", "--confirm", "-e", tmp_path / "copy").status == 0
    kept = call("list", "schemas", "-e", tmp_path / "copy", "--json").document
    assert kept["schemas"] == pooled["schemas"]  # gc keeps the pool


def test_a_component_package_that_carries_a_schema_is_refused(tmp_path: Path) -> None:
    study = experiment(tmp_path / "study", schemas=False)
    from tests.support.packing import change_bundle

    package = tmp_path / "agent"
    shutil.copytree(package_path("agent"), package)
    document = next((example() / "build" / "schemas").glob("*/*.json"))
    change_bundle(package, {f"schemas/{document.name}": document.read_bytes()})
    assert refused(call("install", package, "-e", study, "--json")) == (
        "component_schema_present"
    )
    checked = call("component", "check", package, "--json")
    assert refused(checked) == "component_schema_present"


def test_component_check_uses_the_given_packages_and_the_experiments_pool(
    tmp_path: Path,
) -> None:
    scenario = example() / "conformance.json"
    work = iter(range(10))

    def options() -> tuple[str | Path, ...]:
        return (
            "--check",
            "declarations",
            "--work",
            tmp_path / f"w{next(work)}",
            "--json",
        )

    without = call("component", "check", scenario, *options())
    assert without.status == 1 and without.document["ok"] is False
    assert without.document["schema_sources"] == []
    given = call(
        "component", "check", scenario, "--schemas", example() / "build", *options()
    )
    assert given.status == 0, given.out
    assert given.document["schema_sources"] == [
        {"kind": "package", "path": str(example() / "build")}
    ]
    study = experiment(tmp_path / "study")
    pooled = call("component", "check", scenario, "-e", study, *options())
    assert pooled.status == 0, pooled.out
    # The schema sources used are reported, as a member and as text.
    assert pooled.document["schema_sources"] == [
        {"kind": "experiment", "path": str(study)}
    ]
    text = call("component", "check", scenario, "-e", study, *options()[:-1])
    assert f"schema sources: the built-in schemas, the schema pool of {study}" in (
        text.out
    )
    # A schema that both sources provide must be the same document.
    changed = tmp_path / "changed"
    shutil.copytree(example() / "build", changed)
    manifest = changed / "awere-release.json"
    source = json.loads(manifest.read_text())
    del source["schemas"], source["components"]
    manifest.write_text(json.dumps(source))
    target = next((changed / "schemas").glob("*/*.json"))
    document = json.loads(target.read_text())
    document["description"] = "another document under the same version"
    target.write_text(json.dumps(document))
    conflict = call(
        "component", "check", scenario, "-e", study, "--schemas", changed, *options()
    )
    assert refused(conflict) == "schema_conflict"


ECHO = '''"""Records every value that arrives on its port `input` as evidence, like the
component of the host template."""

import awere_sdk as sdk

Value = sdk.alias("host.value", "1.0", str)


class Echo(sdk.Component[sdk.JsonValue, None]):
    config_schema = sdk.alias("host.config", "1.0", sdk.JsonValue)
    deterministic = True

    input = sdk.In(Value)

    def initialize(self, ctx, config):
        return None

    @input.handler
    def on_input(self, ctx, item):
        ctx.evidence({"value": item.value})
'''


def test_both_init_routes_give_a_component_and_a_schema_package_that_check(
    tmp_path: Path,
) -> None:
    # awere component init: a sibling schema package, or the one given.
    created = call("component", "init", tmp_path / "host", "--json")
    assert created.status == 0
    sibling = Path(created.document["schemas"])
    assert sibling == tmp_path / "host-schemas"
    assert call("schema", "check", sibling).status == 0
    manifest = json.loads((tmp_path / "host" / "manifest.json").read_text())
    assert manifest["config_schema"] == {"id": "host.config", "version": "1.0"}
    into = call(
        "component", "init", tmp_path / "second", "--schemas", sibling, "--json"
    )
    assert into.status == 0 and Path(into.document["schemas"]) == sibling
    assert call("schema", "check", sibling).status == 0
    assert refused(
        call("component", "init", tmp_path / "third" / "second", "--schemas", sibling,
             "--json")
    ) == "schema_duplicate"  # fmt: skip
    # awere-sdk init, packed: the framework's whole suite passes on the package and
    # the project's schema package.
    sdk = subprocess.run(
        [sys.executable, "-B", "-m", "awere_sdk._authoring.cli", "init",
         tmp_path / "pilot"],
        capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert sdk.returncode == 0, sdk.stderr
    pack = subprocess.run(
        [sys.executable, "-B", "-m", "awere_sdk._authoring.cli", "pack",
         "--component", "pilot.pilot:Pilot", "-o", tmp_path / "build",
         "--awere", f"{sys.executable} -m awere", "--cache", tmp_path / "cache"],
        cwd=tmp_path / "pilot", capture_output=True, text=True, check=False,
    )  # fmt: skip
    assert pack.returncode == 0, pack.stderr
    schemas = tmp_path / "build"
    assert call("schema", "check", schemas).status == 0
    # The scenario of the project's conformance.py is packed beside the bundle.
    assert (tmp_path / "build" / "components" / "pilot" / "conformance.json").is_file()
    checked = call(
        "component", "check", tmp_path / "build" / "components" / "pilot",
        "--schemas", schemas, "--work", tmp_path / "w2", "--json",
    )  # fmt: skip
    assert checked.status == 0, checked.out
    # The host template, filled in with a host: here the SDK's, serving an SDK
    # component that echoes as the template does, packed with `awere component pack`.
    from tests.support.packing import derived_manifest, sdk_runtime_entries

    host = tmp_path / "host"
    source = host / "bundle"
    (source / "host").unlink()
    # The SDK's echo declares no data entry: the template's example goes.
    shutil.rmtree(host / "data")
    (source / "component.py").write_text(ECHO)
    for entry in sdk_runtime_entries():
        assert isinstance(entry.source, bytes)
        file = source.joinpath(*entry.path.split("/"))
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(entry.source)
        file.chmod(0o755 if entry.executable else 0o644)
    # The SDK host restates what its class declares, so the manifest says the same.
    (host / "manifest.json").write_text(
        json.dumps(derived_manifest(source, "component:Echo"))
    )
    packed = call(
        "component", "pack", host, "-o", tmp_path / "host-build", "--json"
    )  # fmt: skip
    assert packed.status == 0, packed.out
    filled = call(
        "component", "check", tmp_path / "host-build", "--schemas", sibling,
        "--work", tmp_path / "w1", "--json",
    )  # fmt: skip
    assert filled.status == 0, filled.out


def test_awere_version_prints_the_framework_version() -> None:
    text = call("--version")
    assert text.status == 0 and text.out.strip() == f"awere {__version__}"
    # Text only: --json follows a command, never --version.
    assert call("--version", "--json").status == 64
    assert call("--json", "--version").status == 64
    assert call("--json").status == 64
    assert call("--version", "list").status == 64
    assert call().status == 64


def test_expect_root_pins_the_export_that_a_command_reads(
    recorded: Recorded, tmp_path: Path
) -> None:
    good = call(
        "read", "summary", "--path", recorded.export, "--expect-root", recorded.root,
        "--json",
    )  # fmt: skip
    assert good.status == 0
    assert refused(
        call("read", "summary", "--path", recorded.export, "--expect-root", WRONG_ROOT,
             "--json")
    ) == "export_root_mismatch"  # fmt: skip
    assert refused(
        call("read", "trajectory", "--path", recorded.export, "--expect-root",
             WRONG_ROOT)
    ) == "export_root_mismatch"  # fmt: skip
    # A run directory is not an export: it has no content root to pin.
    assert refused(
        call("read", "summary", recorded.run, "-e", recorded.experiment,
             "--expect-root", recorded.root, "--json")
    ) == "export_root_mismatch"  # fmt: skip
    other = experiment(tmp_path / "other", schemas=False)
    assert refused(
        call("import", recorded.export, "-e", other, "--expect-root", WRONG_ROOT,
             "--json")
    ) == "export_root_mismatch"  # fmt: skip
    assert list((other / ".awere" / "sources").iterdir()) == []
    pinned = call(
        "import", recorded.export, "-e", other, "--expect-root", recorded.root
    )
    assert pinned.status == 0
    # A read of the imported source pins its root too.
    assert (
        call(
            "read",
            "summary",
            recorded.run,
            "-e",
            other,
            "--expect-root",
            recorded.root,
        ).status  # fmt: skip
        == 0
    )
    assert call("read", "summary", "--path", recorded.export, "--expect-root",
                "sha256:short").status == 64  # fmt: skip


def test_read_summary_of_a_run_export_shows_completeness_warnings_and_counts(
    recorded: Recorded,
) -> None:
    document = call("read", "summary", "--path", recorded.export, "--json").document
    assert document["completeness"]["classification"]
    assert document["warnings"] == []
    counts = document["counts"]
    assert counts["journal_records"] > 0 and counts["embedded_objects"] >= 1
    text = call("read", "summary", "--path", recorded.export).out
    assert "contains:" in text and "records:" in text and "warnings: none" in text
    local = call(
        "read", "summary", recorded.run, "-e", recorded.experiment, "--json"
    ).document
    assert "completeness" not in local and "counts" not in local


def _changed_release(tmp_path: Path) -> Path:
    """The example's release source with a changed document at the same version."""
    changed = tmp_path / "changed-schemas"
    shutil.copytree(example() / "build", changed)
    manifest = changed / "awere-release.json"
    source = json.loads(manifest.read_text())
    del source["components"], source["schemas"]
    manifest.write_text(json.dumps(source))
    target = changed / "schemas" / "turn-based.config" / "1.0.json"
    document = json.loads(target.read_text())
    document["description"] = "another document under the same version"
    target.write_text(json.dumps(document))
    return changed


def _checkpointed_run(recorded: Recorded, tmp_path: Path) -> tuple[str, Path]:
    """A run of the example with a checkpoint at 1 in the recorded experiment, and
    its run export."""
    spec = json.loads((example() / "run-spec.json").read_text())
    spec["options"]["checkpoints"] = ["1"]
    for component in spec["components"].values():
        component["path"] = str(example() / component["path"])
    (tmp_path / "run-spec.json").write_text(json.dumps(spec))
    started = call(
        "run", tmp_path / "run-spec.json", "-e", recorded.experiment, "-n", "cut",
        "--json",
    )  # fmt: skip
    assert started.status == 0, started.out + started.err
    run = str(started.document["run_id"])
    export = tmp_path / "cut.awere-run"
    exported = call("export", "run", run, "-e", recorded.experiment, "-o", export)
    assert exported.status == 0, exported.out + exported.err
    return run, export


def test_a_checkpoint_file_carries_the_schemas_of_its_lock(
    recorded: Recorded, tmp_path: Path
) -> None:
    """S7 7.4.5: a checkpoint file carries the schemas its lock
    names, but the built-ins, as a run export does, checked when written and read."""
    run, export = _checkpointed_run(recorded, tmp_path)
    locked = _lock_schemas(recorded)
    expected = {
        f"schemas/{key.rpartition('@')[0]}/{key.rpartition('@')[2]}.json": digest
        for key, digest in locked.items()
    }
    other = experiment(tmp_path / "other", schemas=False)
    assert call("import", export, "-e", other).status == 0
    files = {
        "local": (recorded.experiment, tmp_path / "local.awere-ckpt"),
        "source": (other, tmp_path / "source.awere-ckpt"),
    }
    for name, (where, out) in files.items():
        checkpoints = call("read", "checkpoints", run, "-e", where, "--json")
        checkpoint = str(checkpoints.document["checkpoints"][0]["name"])
        written = call(
            "export", "checkpoint", run, checkpoint, "-e", where, "-o", out, "--json"
        )
        assert written.status == 0, (name, written.out + written.err)
        with zipfile.ZipFile(out) as archive:
            root = json.loads(archive.read("checkpoint-file.json"))
            members = {n for n in archive.namelist() if n.startswith("schemas/")}
        entries = root["content"]["schemas"]
        assert {e["path"]: e["digest"] for e in entries} == expected, name
        assert members == set(expected), name
        assert call("read", "checkpoints", "--path", out).status == 0
    # A member that is not the document the lock records is refused on read.
    forged = tmp_path / "forged.awere-ckpt"
    with (
        zipfile.ZipFile(files["local"][1]) as source,
        zipfile.ZipFile(forged, "w") as sink,
    ):
        for info in source.infolist():
            data = source.read(info)
            if info.filename.startswith("schemas/"):
                data = data.replace(b'"version":"1.0"', b'"version":"1.0" ')
            sink.writestr(info, data)
    read = call("read", "checkpoints", "--path", forged, "--json")
    assert read.status == 2
    assert "schema member" in read.document["refusals"][0]["why"]


def test_derive_and_rerun_in_another_experiment_refuse_a_changed_schema(
    recorded: Recorded, tmp_path: Path
) -> None:
    """S6 6.2 item 7: restore, derive and rerun resolve each schema of the lock to the
    document with the lock's digest, also from another experiment's pool."""
    run, export = _checkpointed_run(recorded, tmp_path)
    other = experiment(tmp_path / "other", schemas=False)
    pool_from_releases(other / ".awere" / "schemas", [_changed_release(tmp_path)])
    assert call("import", export, "-e", other).status == 0
    for component in ("world", "agent"):
        assert call("install", package_path(component), "-e", other).status == 0
    checkpoints = call("read", "checkpoints", run, "-e", other, "--json").document[
        "checkpoints"
    ]
    checkpoint = str(checkpoints[0]["name"])
    consent = "--allow-no-sandbox"
    for argv in (
        ("derive", run, checkpoint, "-e", other, consent, "--json"),
        ("rerun", run, "-e", other, consent, "--json"),
    ):
        done = call(*argv)
        assert refused(done) == "schema_conflict", argv
        [refusal] = done.document["refusals"]
        assert refusal["class"] == "validity"
        assert refusal["why"].count("sha256:") == 2
        assert "install the release the run was planned with" in refusal["fix"]
    assert list((other / ".awere" / "runs").iterdir()) == []
    # With the documents the run was planned with, both start.
    same = experiment(tmp_path / "same")
    assert call("import", export, "-e", same).status == 0
    for component in ("world", "agent"):
        assert call("install", package_path(component), "-e", same).status == 0
    assert call("derive", run, checkpoint, "-e", same, consent, "--json").status == 0
    assert call("rerun", run, "-e", same, consent, "--json").status == 0


def test_component_check_work_on_an_experiment_keeps_its_schema_pool(
    tmp_path: Path,
) -> None:
    study = experiment(tmp_path / "study")
    before = call("list", "schemas", "-e", study, "--json").document["schemas"]
    assert before
    checked = call(
        "component", "check", example() / "conformance.json", "--schemas",
        example() / "build", "--check", "declarations", "--work", study, "--json",
    )  # fmt: skip
    assert checked.status == 0, checked.out + checked.err
    after = call("list", "schemas", "-e", study, "--json").document["schemas"]
    assert after == before
    assert not [p for p in study.iterdir() if p.name.startswith(".awere-check")]


def test_expect_root_pins_the_run_of_a_lineage_trajectory(
    recorded: Recorded, tmp_path: Path
) -> None:
    other = experiment(tmp_path / "other", schemas=False)
    assert call("import", recorded.export, "-e", other).status == 0
    assert refused(
        call("read", "trajectory", recorded.run, "-e", other, "--lineage",
             "--expect-root", WRONG_ROOT)
    ) == "export_root_mismatch"  # fmt: skip
    pinned = call(
        "read", "trajectory", recorded.run, "-e", other, "--lineage",
        "--expect-root", recorded.root, "--jsonl",
    )  # fmt: skip
    assert pinned.status == 0 and pinned.out
    # A local run directory has no content root to pin.
    assert refused(
        call("read", "trajectory", recorded.run, "-e", recorded.experiment,
             "--lineage", "--expect-root", recorded.root)
    ) == "export_root_mismatch"  # fmt: skip


@pytest.mark.parametrize("name", ["contract.schema", "contract.JSON", "contract"])
def test_a_schema_document_in_a_component_package_is_found_by_its_content(
    tmp_path: Path, name: str
) -> None:
    study = experiment(tmp_path / "study", schemas=False)
    from tests.support.packing import change_bundle

    package = tmp_path / "agent"
    shutil.copytree(package_path("agent"), package)
    document = example() / "build" / "schemas/turn-based.action/1.0.json"
    change_bundle(package, {f"data/{name}": document.read_bytes()})
    assert refused(call("install", package, "-e", study, "--json")) == (
        "component_schema_present"
    )
    checked = call("component", "check", package, "--json")
    assert refused(checked) == "component_schema_present"
    assert f"data/{name}" in checked.document["refusals"][0]["why"]


def test_list_views_are_subcommands_and_list_alone_lists_runs(
    recorded: Recorded,
) -> None:
    """`list runs` and `list schemas` are subcommands; `list` alone is `list runs`, and
    an option given before the view is kept."""
    where = ("-e", recorded.experiment)
    alone = call("list", *where, "--json").document
    assert alone["format"] == "awere.cli.list"
    assert call("list", "runs", *where, "--json").document == alone
    assert call("list", *where, "runs", "--json").document == alone
    assert call("list", "--json", *where, "runs").document == alone
    schemas = call("list", *where, "schemas", "--json").document
    assert schemas["format"] == "awere.cli.schemas" and schemas["schemas"]
    assert call("list", "schemas", "--help").status == 0
    assert call("list", "pools", *where).status == 64
