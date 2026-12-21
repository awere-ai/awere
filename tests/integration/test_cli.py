"""The command line, AWERE's experimenter interface (S11), over real hosts.

One experiment directory with one example run (the SDK's `simultaneous` project, with
checkpoints) is made once; the commands that change a directory work on copies of it.
Every command goes through `main(argv)`; `--json` documents and `--jsonl` lines carry
their `format` and `version`.
"""

from __future__ import annotations

import asyncio
import contextlib
import errno
import hashlib
import io
import json
import os
import shlex
import shutil
import sys
import threading
import zipfile
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from awere import runs
from awere.attempt import preparation
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.cli import main
from awere.cli.output import short_run
from awere.experiment import operations
from awere.experiment.directory import Experiment
from awere.experiment.ids import is_run_id
from examples.__main__ import packed_example
from tests.support.cli_documents import check as check_document
from tests.support.packing import bundle_files, change_bundle
from tests.support.releases import pool_from_releases
from tests.support.sdk_probe import SDK_HOST, SDK_PROBE
from tests.support.store_rows import replace_row

pytestmark = pytest.mark.integration

SCHEMAS = Path("build")
"""The release of a packed example, relative to it."""
AGENT = Path("build") / "components" / "simultaneous-agent"
WORLD = Path("build") / "components" / "simultaneous-world"
"""The packages of the example's agent and world, relative to it."""
KEY = "5e" * 32


def change_set_text(changes: str) -> str:
    """The change set document (S10 10.8.1) of a JSON list of changes."""
    return '{"format": "awere.change-set", "version": 1, "changes": ' + changes + "}"


class Called:
    def __init__(self, status: int, out: str, err: str) -> None:
        self.status = status
        self.out = out
        self.err = err

    @property
    def lines(self) -> list[dict[str, Any]]:
        found = [json.loads(line) for line in self.out.splitlines()]
        for document in found:
            assert document["format"].startswith("awere.cli.")
            check_document(document)  # every document conforms to S11 11.4
        return found

    @property
    def document(self) -> dict[str, Any]:
        (only,) = self.lines
        return only


def call(*argv: str | Path) -> Called:
    out, err = io.StringIO(), io.StringIO()
    with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
        status = main([str(a) for a in argv])
    return Called(status, out.getvalue(), err.getvalue())


def refusal_code(called: Called) -> str:
    assert called.status == 2, called.err or called.out
    if called.err:
        return called.err.splitlines()[0].rsplit(" ", 1)[1]
    document = called.document
    assert document["format"] == "awere.cli.refusal"
    return document["refusals"][0]["code"]


def run_ids(experiment: Path) -> list[str]:
    return sorted(path.name for path in (experiment / ".awere" / "runs").iterdir())


def _example() -> Path:
    return packed_example("simultaneous")


def new_experiment(path: Path, *schemas: Path) -> Path:
    """Create an experiment and populate its pool with the supplied test schemas."""
    assert call("init", path).status == 0
    for source in schemas or (_example() / SCHEMAS,):
        pool_from_releases(path / ".awere" / "schemas", [source])
    return path


class Base:
    def __init__(self, root: Path) -> None:
        self.example = root / "example"
        shutil.copytree(_example(), self.example)
        self.spec = self.example / "run-spec.json"
        document = json.loads(self.spec.read_text(encoding="utf-8"))
        document["options"]["checkpoints"] = ["1", "2"]
        del document["options"]["seed"]  # the tests choose the seed
        self.spec.write_text(json.dumps(document), encoding="utf-8")
        self.experiment = root / "experiment"
        self.created = call("init", self.experiment, "--name", "cli", "--json")
        pool_from_releases(
            self.experiment / ".awere" / "schemas", [self.example / SCHEMAS]
        )
        self.started = call(
            "run", self.spec, "-e", self.experiment, "--name", "base", "--seed", "3",
            "--jsonl",
        )  # fmt: skip
        (self.run,) = run_ids(self.experiment)


@pytest.fixture(scope="module")
def base(tmp_path_factory: pytest.TempPathFactory) -> Base:
    return Base(tmp_path_factory.mktemp("cli"))


@pytest.fixture
def copy(base: Base, tmp_path: Path) -> Path:
    """A private copy of the experiment directory."""
    target = tmp_path / "copy"
    shutil.copytree(base.experiment, target)
    return target


# The experiment directory ------------------------------------------------------------


def test_create_makes_the_layout_and_refuses_a_used_directory(
    base: Base, tmp_path: Path
) -> None:
    created = base.created.document
    assert created["format"] == "awere.cli.init" and created["name"] == "cli"
    assert {p.name for p in (base.experiment / ".awere").iterdir()} >= {
        "experiment.json",
        "components",
        "runs",
        "sources",
    }
    assert refusal_code(call("init", base.experiment)) == ("experiment_exists")
    assert refusal_code(call("list", "-e", tmp_path / "none")) == "experiment_not_found"
    # experiment.json is required and strict.
    plain = tmp_path / "plain"
    plain.mkdir()
    assert refusal_code(call("list", "-e", plain, "--json")) == "experiment_not_found"
    (plain / "experiment.json").write_text('{"format": "awere.experiment"}')
    assert refusal_code(call("list", "-e", plain)) == "experiment_invalid"


def test_list_shows_runs_and_sources_and_names_a_renamed_directory(
    base: Base, copy: Path
) -> None:
    listed = call("list", "-e", base.experiment, "--json").document
    (entry,) = listed["runs"]
    assert entry["run_id"] == base.run and entry["place"] == "runs"
    assert entry["state"] == "succeeded" and entry["checkpoints"] == 2
    assert "origin" not in entry and listed["renamed"] == []
    text = call("list", "-e", base.experiment).out
    header, row = text.splitlines()[1:]
    assert header.split() == ["NAME", "STATUS", "STARTED", "CHECKPOINTS", "FROM"]
    cells = row.split()
    assert (cells[0], cells[1], cells[4], cells[5]) == (
        short_run(base.run),
        "succeeded",
        "2",
        "-",
    )
    (copy / ".awere" / "runs" / base.run).rename(copy / ".awere" / "runs" / "renamed")
    listing = call("list", "-e", copy, "--json").document
    found = listing["renamed"]
    assert found == [
        {"directory": str(copy / ".awere" / "runs" / "renamed"), "run_id": base.run}
    ]
    assert listing["runs"] == []  # it is invalid, not a run named after the directory
    shown = call("list", "-e", copy).out
    assert "runs/renamed: store" not in shown and "rename it back" in shown
    refused = call("read", "summary", base.run, "-e", copy)
    assert refusal_code(refused) == "run_renamed"
    assert f"rename it back to {base.run}" in refused.err


# Plan and run ---------------------------------------------------------------------


def test_run_looks_up_components_by_digest(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    from awere.package.inspection import package_digest

    named = json.loads(base.spec.read_text())
    for name, member in named["components"].items():
        named["components"][name] = {
            "digest": package_digest(base.example / member["path"])
        }
    spec = base.example / "by-digest.json"
    spec.write_text(json.dumps(named))
    started = call("run", spec, "-e", copy, "-s", "3", "--json")
    assert started.status == 0, started.err
    summary = call(
        "read", "summary", started.document["run_id"], "-e", copy, "--json"
    ).document
    original = call("read", "summary", base.run, "-e", copy, "--json").document
    assert summary["lock_digest"] == original["lock_digest"]
    empty = new_experiment(tmp_path / "empty")
    assert (
        refusal_code(call("run", spec, "-e", empty, "--json")) == "component_not_found"
    )


def test_run_mints_an_id_reports_its_events_and_fills_the_pool(base: Base) -> None:
    first = base.started
    assert first.status == 0, first.err
    started, ended = first.lines
    assert started["format"] == ended["format"] == "awere.cli.event"
    assert started["kind"] == "started" and started["run_id"] == base.run
    assert is_run_id(base.run) and base.run.endswith("-base")
    assert started["path"] == str(base.experiment / ".awere" / "runs" / base.run)
    assert ended["kind"] == "ended" and ended["state"] == "succeeded"
    assert ended["run_id"] == base.run and "hold" not in ended
    assert ended["counts"]["batches"] > 0
    assert ended["end"]["ends"][0]["condition"] == "end_time"
    assert started["lock_digest"] == ended["lock_digest"]
    pool = base.experiment / ".awere" / "components"
    assert sorted(p.name[:7] for p in pool.iterdir()) == ["sha256-", "sha256-"]


def test_run_with_json_writes_one_document_and_refuses_a_bad_name(
    base: Base, copy: Path
) -> None:
    one = call("run", base.spec, "-e", copy, "--seed", "3", "--json")
    assert one.status == 0, one.err
    document = one.document
    assert document["format"] == "awere.cli.run" and document["state"] == "succeeded"
    assert document["run_id"] in run_ids(copy)
    bad = call("run", base.spec, "-e", copy, "--name", "Bad Name")
    assert refusal_code(bad) == "run_name_invalid"
    assert len(run_ids(copy)) == 2  # a refused start leaves no directory


# Reading --------------------------------------------------------------------------


def test_read_summary_and_checkpoints(base: Base) -> None:
    by_id = ("read", "summary", base.run, "-e", base.experiment)
    summary = call(*by_id, "--json").document
    assert summary["format"] == "awere.cli.summary"
    assert summary["kind"] == "run_directory" and summary["state"] == "succeeded"
    assert summary["run_id"] == base.run
    assert [c["name"] for c in summary["checkpoints"]] == ["cp-1-1", "cp-1-2"]
    by_path = (
        "read",
        "summary",
        "--path",
        base.experiment / ".awere" / "runs" / base.run,
    )
    assert call(*by_path, "--json").document == summary
    text = call(*by_id)
    assert text.status == 0 and "checkpoint cp-1-1  at 1 s  scheduled" in text.out
    for checkpoint in summary["checkpoints"]:
        assert checkpoint["content_digest"] not in text.out
    listed = call("read", "checkpoints", base.run, "-e", base.experiment, "--json")
    assert listed.document["format"] == "awere.cli.checkpoints"
    assert [c["name"] for c in listed.document["checkpoints"]] == ["cp-1-1", "cp-1-2"]
    path = base.experiment / ".awere" / "runs" / base.run
    assert (
        call("read", "checkpoints", "--path", path, "--json").document
        == listed.document
    )


def test_read_checkpoint_gives_the_state_and_the_entry_listing(base: Base) -> None:
    shown = call(
        "read", "checkpoints", base.run, "cp-1-1", "-e", base.experiment, "--json"
    ).document
    assert shown["format"] == "awere.cli.checkpoint"
    assert shown["checkpoint"]["name"] == "cp-1-1"
    assert set(shown["components"]) == {"fast", "slow", "world"}
    entries = shown["components"]["fast"]["entries"]
    assert entries and all(
        {"id", "kind", "media_type", "size", "digest"} == set(entry)
        for entry in entries.values()
    )
    assert shown["state"]["format"].startswith("awere.framework-state")
    digest = next(iter(entries.values()))["digest"]
    target = base.experiment / "snapshot-entry"
    assert (
        call(
            "read", "object", base.run, digest, "-e", base.experiment, "-o", target
        ).status
        == 0
    )
    assert "sha256:" + hashlib.sha256(target.read_bytes()).hexdigest() == digest
    path = base.experiment / ".awere" / "runs" / base.run
    assert (
        call(
            "read",
            "checkpoints",
            "--path",
            path,
            shown["checkpoint"]["content_digest"],
            "--json",
        ).document
        == shown
    )
    # Names may follow the options.
    later = call("read", "checkpoints", base.run, "-e", base.experiment, "cp-1-2")
    assert later.status == 0 and "fast: author, snapshot sha256:" in later.out
    assert "  cut: single at 2 s (" in later.out


def test_read_shows_the_framework_version_the_hosts_and_cuts_in_seconds(
    base: Base,
) -> None:
    """The version that ran the run, each host launched, and
    cuts that are readable (seconds, no tick JSON)."""
    from awere_sdk import _version as sdk_version

    from awere import __version__

    summary = call("read", "summary", base.run, "-e", base.experiment, "--json")
    document = summary.document
    assert document["framework_version"] == __version__
    (attempt,) = document["attempts"]
    assert attempt["framework_version"] == __version__
    assert sorted(h["instance"] for h in attempt["hosts"]) == ["fast", "slow", "world"]
    assert all(
        h["implementation"]["version"] == sdk_version.__version__
        for h in attempt["hosts"]
    )
    text = call("read", "summary", base.run, "-e", base.experiment).out
    assert f"AWERE version: {__version__}" in text
    assert f"attempt 1 (fresh): succeeded, AWERE {__version__}" in text
    assert "cp-1-1  at 1 s" in text and "cp-1-2  at 2 s" in text
    assert '"components"' not in text and "000000" not in text


def test_read_streams_the_trajectory_records_and_evidence(base: Base) -> None:
    experiment = ("-e", base.experiment)
    trajectory = call("read", "trajectory", base.run, *experiment, "--jsonl").lines
    parts = [line["part"] for line in trajectory]
    assert parts[-1] == "run_end" and "batches" not in parts and "outputs" in parts
    assert {line["format"] for line in trajectory} == {"awere.cli.trajectory"}
    assert trajectory[-1]["record"]["ends"][0]["condition"] == "end_time"
    batches = call(
        "read", "trajectory", base.run, *experiment, "--batches", "--jsonl"
    ).lines
    assert batches[0]["part"] == "batches" and len(batches) > len(trajectory)
    (digest,) = call(
        "read", "trajectory", base.run, *experiment, "--digest", "--jsonl"
    ).lines
    assert digest["format"] == "awere.cli.trajectory-digest" and digest["version"] == 1
    assert digest["run_id"] == base.run and digest["ended"] and not digest["lineage"]
    assert digest["digest"].startswith("sha256:")
    records = call("read", "records", base.run, *experiment, "--jsonl").lines
    assert (
        records[0]["record_type"] == "run.attempt_started"
        and records[0]["sequence"] == 1
    )
    assert {r["format"] for r in records} == {"awere.cli.record"}
    assert [r["sequence"] for r in records] == list(range(1, len(records) + 1))
    evidence = call("read", "evidence", base.run, *experiment, "--jsonl").lines
    assert evidence and {e["format"] for e in evidence} == {"awere.cli.evidence"}
    assert {"instance", "execution", "sequence", "record"} <= set(evidence[0])
    text = call("read", "records", base.run, *experiment)
    assert text.status == 0 and len(text.out.splitlines()) == len(records)


def test_read_object_writes_the_bytes_to_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.runs.history import RunHistory
    from tests.support.sdk_examples import ROOT, import_schemas

    def whole(*_args: object) -> bytes:
        raise AssertionError("read object holds no object whole")

    # The object is streamed into the file, never read whole.
    monkeypatch.setattr(RunHistory, "object", whole)

    spec = tmp_path / "blob-spec.json"
    launch = {"launcher": "local"}
    spec.write_text(
        json.dumps(
            {
                "format": "awere.run-spec",
                "version": 1,
                "components": {
                    "source": {"path": str(ROOT / "blob_source")},
                    "sink": {"path": str(ROOT / "blob_sink")},
                },
                "instances": {
                    "source": {"component": "source", "config": {}, "launch": launch},
                    "sink": {"component": "sink", "config": {}, "launch": launch},
                },
                "connections": [{"from": "source.blob", "to": "sink.blob"}],
                "options": {
                    "isolation": "debug",
                    "end": {"logical_end": "4"},
                    "checkpoints": ["1"],
                },
            }
        )
    )
    experiment = new_experiment(tmp_path / "experiment")
    import_schemas(experiment / ".awere")
    ran = call("run", spec, "-e", experiment)
    assert ran.status == 0, ran.err
    (run,) = run_ids(experiment)
    outputs = [
        line["record"]
        for line in call("read", "trajectory", run, "-e", experiment, "--jsonl").lines
        if line["part"] == "outputs"
    ]
    # The output's objects are pointers; the reference is the value at the pointer.
    assert outputs[0]["object_pointers"] == [""]
    ref = outputs[0]["value"]
    out = tmp_path / "object.bin"
    read = call("read", "object", run, ref["digest"], "-e", experiment, "--out", out)
    assert read.status == 0, read.err
    data = out.read_bytes()
    assert len(data) == ref["size"]
    assert "sha256:" + hashlib.sha256(data).hexdigest() == ref["digest"]
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".part")] == []
    # Checkpoint files expose their objects through the same streaming command.
    checkpoint = tmp_path / "objects.awere-ckpt"
    exported = call(
        "export", "checkpoint", run, "cp-1-1", "-e", experiment, "--out", checkpoint
    )
    assert exported.status == 0, exported.err
    checkpoint_out = tmp_path / "checkpoint-object.bin"
    with zipfile.ZipFile(checkpoint) as container:
        member = next(
            name for name in container.namelist() if name.startswith("objects/")
        )
        checkpoint_data = container.read(member)
    checkpoint_digest = member.removeprefix("objects/").replace("sha256-", "sha256:")
    read_checkpoint = call(
        "read",
        "object",
        "--path",
        checkpoint,
        checkpoint_digest,
        "--out",
        checkpoint_out,
    )
    assert read_checkpoint.status == 0, read_checkpoint.err
    assert checkpoint_out.read_bytes() == checkpoint_data
    copy = RunHistory.copy_object

    def unread(*_args: object) -> None:
        raise AssertionError("an existing --out is refused before the read")

    monkeypatch.setattr(RunHistory, "copy_object", unread)
    again = call("read", "object", run, ref["digest"], "-e", experiment, "--out", out)
    assert refusal_code(again) == "output_exists"
    monkeypatch.setattr(RunHistory, "copy_object", copy)
    # Bytes that fail verification leave no file and no temporary behind.
    store = experiment / ".awere" / "runs" / run / "store"
    replace_row(store, ref["digest"], b"X" + out.read_bytes()[1:])
    damaged = tmp_path / "damaged.bin"
    bad = call("read", "object", run, ref["digest"], "-e", experiment, "--out", damaged)
    assert refusal_code(bad) == "object_unknown"
    assert not damaged.exists()
    assert [p.name for p in tmp_path.iterdir() if p.name.endswith(".part")] == []
    unknown = call(
        "read", "object", run, "sha256:" + "0" * 64, "-e", experiment,
        "--out", tmp_path / "none",
    )  # fmt: skip
    assert refusal_code(unknown) == "object_unknown"
    # Objects are named by digest only. The fix points to the digest to use.
    assert "`components.<instance>.entries.<entry>.digest`" in unknown.err
    assert "awere read checkpoints RUN CKPT --json" in unknown.err


def test_read_refuses_what_it_cannot_read(base: Base, tmp_path: Path) -> None:
    experiment = ("-e", base.experiment)
    assert (
        refusal_code(call("read", "checkpoints", base.run, "cp-9-9", *experiment))
        == "checkpoint_unknown"
    )
    assert refusal_code(
        call("read", "summary", "20260101T000000-aaaaaaaa", *experiment)
    ) == ("run_unknown")
    missing = call("read", "summary", "--path", tmp_path / "x")
    assert refusal_code(missing) == "path_not_found"
    assert refusal_code(call("read", "summary", "--path", tmp_path)) == "run_invalid"
    assert refusal_code(call("read", "summary", base.run)) == "experiment_not_found"
    both = call("read", "summary", base.run, *experiment, "--path", tmp_path)
    assert both.status == 64


def test_read_refuses_another_working_store_version(tmp_path: Path) -> None:
    import sqlite3

    from awere.storage import LocalStorage

    root = tmp_path / "other-version-run"
    with LocalStorage(root):
        pass
    with sqlite3.connect(root / "metadata.sqlite") as connection:
        connection.execute("UPDATE store_layout SET version = 14")
    refused = call("read", "summary", "--path", root, "--json")
    assert refusal_code(refused) == "version_unsupported"
    assert refused.document["refusals"][0]["why"].startswith(
        "version 14 of awere.store-layout;"
    )


# Export and import ----------------------------------------------------------------


def test_a_run_export_is_read_back_and_imported_into_another_experiment(
    base: Base, tmp_path: Path
) -> None:
    archive = tmp_path / "run.awere-run"
    exported = call(
        "export", "run", base.run, "-e", base.experiment, "--out", archive, "--json"
    ).document
    assert exported["format"] == "awere.cli.export"
    assert exported["kind"] == "run_export" and exported["run_id"] == base.run
    summary = call("read", "summary", "--path", archive, "--json").document
    assert summary["kind"] == "run_export"
    assert summary["content_root"] == exported["content_root"]
    other = new_experiment(tmp_path / "other")
    imported = call("import", archive, "-e", other, "--json").document
    assert imported["format"] == "awere.cli.import" and imported["added"] is True
    assert imported["kind"] == "run_export" and imported["run_id"] == base.run
    target = other / ".awere" / "sources" / f"{base.run}.awere-run"
    assert imported["path"] == str(target)
    assert target.read_bytes() == archive.read_bytes()
    again = call("import", archive, "-e", other, "--json").document
    assert again["added"] is False
    listed = call("list", "-e", other, "--json").document["runs"]
    assert [(e["run_id"], e["place"], e["kind"]) for e in listed] == [
        (base.run, "sources", "run_export")
    ]
    # A run of the experiment itself is not imported again.
    assert refusal_code(call("import", archive, "-e", base.experiment)) == "run_exists"
    exists = call("export", "run", base.run, "-e", base.experiment, "--out", archive)
    assert refusal_code(exists) == "output_exists"


@pytest.mark.parametrize(
    "error", [errno.EPERM, errno.ENOTSUP], ids=["eperm", "enotsup"]
)
def test_import_reports_a_filesystem_that_refuses_the_publication_rename(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: int
) -> None:
    from awere.experiment import transaction
    from awere.experiment.directory import Experiment
    from tests.support.run_fixture import paged_run

    experiment = Experiment.create(tmp_path / "source")
    run_id, path = experiment.new_run_directory("recorded")
    paged_run(path, run_id, checkpoints=1)
    archive = tmp_path / "run.awere-run"
    exported = call("export", "run", run_id, "-e", experiment.path, "--out", archive)
    assert exported.status == 0, exported.err
    other = Experiment.create(tmp_path / "other").path

    def fail_rename(source: Path, target: Path) -> None:
        assert target.parent == other / ".awere" / "sources"
        raise OSError(error, os.strerror(error))

    monkeypatch.setattr(transaction, "rename_new", fail_rename)
    refused = call("import", archive, "-e", other, "--json")
    assert refusal_code(refused) == "source_publish_failed"
    (reason,) = refused.document["refusals"]
    assert reason["class"] == "engineering"
    assert os.strerror(error) in reason["why"]
    assert list((other / ".awere" / "sources").iterdir()) == []


def test_import_refuses_other_content_under_an_id_and_foreign_ids(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    from awere import runs as runs

    archive = tmp_path / "run.awere-run"
    assert call("export", "run", base.run, "-e", copy, "--out", archive).status == 0
    other = new_experiment(tmp_path / "other")
    assert call("import", archive, "-e", other).status == 0
    # The same run with more history is other content under the same id.
    restored = call("restore", base.run, "-e", copy, "cp-1-1")
    assert restored.status == 0, restored.err
    grown = tmp_path / "grown.awere-run"
    assert call("export", "run", base.run, "-e", copy, "--out", grown).status == 0
    assert refusal_code(call("import", grown, "-e", other)) == "source_conflict"
    # A run export of a run whose id AWERE did not mint is refused.
    plain = tmp_path / "plain"
    pool_from_releases(tmp_path / "plain-study" / "schemas", [base.example / SCHEMAS])
    runs.run(base.spec, plain, pool=tmp_path / "plain-study" / "components", seed=3)
    foreign = tmp_path / "foreign.awere-run"
    runs.export(plain, foreign)
    assert refusal_code(call("import", foreign, "-e", other)) == "run_id_invalid"
    assert (
        refusal_code(call("import", tmp_path, "-e", other)) == "source_not_importable"
    )


def test_an_encrypted_export_needs_its_key_to_be_read_and_imported(
    base: Base, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLI_KEY", KEY)
    key = ("--key", "CLI_KEY")
    archive = tmp_path / "credential.awere-run"
    exported = call(
        "export", "run", base.run, "-e", base.experiment, "--out", archive, *key
    )
    assert exported.status == 0, exported.err
    assert call("read", "summary", "--path", archive, *key).status == 0
    assert call("read", "summary", "--path", archive).status == 2
    other = new_experiment(tmp_path / "other")
    assert call("import", archive, "-e", other).status == 2
    imported = call("import", archive, "-e", other, *key)
    assert imported.status == 0, imported.err
    # It stays encrypted in sources/: reading it needs the key again.
    by_id = ("read", "summary", base.run, "-e", other)
    assert call(*by_id).status == 2
    assert call(*by_id, *key).status == 0
    monkeypatch.delenv("CLI_KEY")
    unavailable = call("read", "summary", "--path", archive, *key)
    assert refusal_code(unavailable) == "key_unavailable"


def test_a_checkpoint_file_is_exported_imported_and_derived_from(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    file = tmp_path / "cp.awere-ckpt"
    exported = call(
        "export", "checkpoint", base.run, "cp-1-1", "-e", copy, "--out", file, "--json"
    )
    assert exported.status == 0, exported.err
    assert exported.document["kind"] == "checkpoint_file"
    assert exported.document["checkpoint"] == "cp-1-1"
    summary = call("read", "summary", "--path", file, "--json").document
    assert summary["kind"] == "checkpoint_file" and summary["state"] == "checkpoint"
    listed = call("read", "summary", "--path", file).out
    assert " sequence " not in listed and "at 1 s" in listed and "ticks" not in listed
    digest = summary["checkpoints"][0]["content_digest"]
    other = new_experiment(tmp_path / "other")
    imported = call("import", file, "-e", other, "--json").document
    name = f"{base.run}.{digest.replace(':', '-')}.awere-ckpt"
    assert imported["path"] == str(other / ".awere" / "sources" / name)
    assert imported["digest"] == digest
    # Deriving needs the source's packages in the pool.
    missing = call("derive", base.run, "-e", other, "--json")
    assert refusal_code(missing) == "component_not_found"
    assert "awere install PACKAGE -e DIR" in missing.document["refusals"][0]["fix"]
    for package in sorted((copy / ".awere" / "components").iterdir()):
        added = call("install", package, "-e", other, "--json").document
        assert added["kind"] == "component"
        assert added["digest"] == "sha256:" + package.name.removeprefix("sha256-")
    derive = ("derive", base.run, "-e", other)
    assert refusal_code(call(*derive, "--plan")) == "sandbox_required"
    derived = call(*derive, "--name", "arm", "--allow-no-sandbox", "--jsonl")
    assert derived.status == 0, derived.err or derived.out
    assert derived.lines[-1]["state"] == "succeeded"
    # A full export of the run makes the checkpoint file redundant.
    archive = tmp_path / "run.awere-run"
    assert call("export", "run", base.run, "-e", copy, "--out", archive).status == 0
    third = new_experiment(tmp_path / "third")
    assert call("import", archive, "-e", third).status == 0
    covered = call("import", file, "-e", third, "--json").document
    assert covered["added"] is False and "full export" in covered["note"]


# Restore, derive and rerun --------------------------------------------------------


def test_restore_continues_a_run_and_refuses_an_imported_one(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    restore = ("restore", base.run, "-e", copy)
    restored = call(*restore, "cp-1-1", "--jsonl")
    assert restored.status == 0, restored.err
    started, ended = restored.lines
    assert started["run_id"] == base.run and ended["state"] == "succeeded"
    summary = call("read", "summary", base.run, "-e", copy, "--json").document
    assert [a["start"]["kind"] for a in summary["attempts"]] == ["fresh", "restored"]
    assert refusal_code(call(*restore, "cp-9-9")) == "checkpoint_unknown"
    archive = tmp_path / "run.awere-run"
    assert call("export", "run", base.run, "-e", copy, "--out", archive).status == 0
    other = new_experiment(tmp_path / "other")
    assert call("import", archive, "-e", other).status == 0
    refused = call("restore", base.run, "-e", other, "cp-1-1")
    assert refusal_code(refused) == "run_imported"


def test_restore_takes_a_change_set_of_non_causal_settings_only(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    restore = ("restore", base.run, "-e", copy, "cp-1-1")
    allowed = tmp_path / "settings.json"
    allowed.write_text(
        change_set_text('[{"kind": "settings", "recording": "digest"}]'),
        encoding="utf-8",
    )
    ok = call(*restore, "--changes", allowed)
    assert ok.status == 0, ok.err
    causal = tmp_path / "causal.json"
    causal.write_text(
        change_set_text(
            '[{"kind": "set_config", "instance": "fast", "config": {"agent_id": "f", "think": "1/5"}}]'
        ),
        encoding="utf-8",
    )
    refused = call(*restore, "--changes", causal, "--json")
    assert refusal_code(refused) == "restore_change_refused"
    assert refused.document["refusals"][0]["class"] == "validity"
    malformed = tmp_path / "malformed.json"
    malformed.write_text(change_set_text('[{"kind": "swap"}]'), encoding="utf-8")
    bad = call(*restore, "--changes", malformed, "--json")
    assert refusal_code(bad) == "document_invalid"
    assert bad.document["refusals"][0]["pointer"] == "/changes/0/kind"


def test_restore_is_controlled_from_a_commands_file(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    commands = tmp_path / "commands.txt"
    commands.write_text("pause\ncheckpoint\nstop\n", encoding="utf-8")
    stopped = call(
        "restore", base.run, "-e", copy, "cp-1-1",
        "--commands", commands, "--jsonl",
    )  # fmt: skip
    events = [line["kind"] for line in stopped.lines]
    assert events[0] == "started" and events[-1] == "ended"
    assert "checkpoint_published" in events
    assert {line.get("command") for line in stopped.lines} >= {"pause", "stop"}
    assert stopped.lines[-1]["state"] == "stopped" and stopped.status == 1


def test_derive_starts_a_new_run_and_a_rebind_enters_the_pool(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    change = tmp_path / "change.json"
    change.write_text(
        change_set_text(
            '[{"kind": "set_config", "instance": "fast", "config": {"agent_id": "fast", "think": "1/5"}}]'
        ),
        encoding="utf-8",
    )
    derived = call(
        "derive", base.run, "-e", copy, "cp-1-1", "--changes", change,
        "--name", "variant", "--jsonl",
    )  # fmt: skip
    assert derived.status == 0, derived.err
    run = derived.lines[0]["run_id"]
    assert is_run_id(run) and run.endswith("-variant") and run in run_ids(copy)
    summary = call("read", "summary", run, "-e", copy, "--json").document
    assert summary["origin"]["source_run_id"] == base.run
    assert summary["origin"]["format"] == "awere.origin"
    nameless = call("derive", base.run, "-e", copy)
    assert refusal_code(nameless) == "checkpoint_required"
    # A rebind names a package directory, relative to the change set's file; the
    # new version is copied into the pool.
    package = tmp_path / "agent-v2"
    shutil.copytree(base.example / AGENT, package)
    code = bundle_files(package)["simultaneous/agent.py"][1]
    change_bundle(package, {"simultaneous/agent.py": code + b"\n# a new version\n"})
    rebind = tmp_path / "rebind.json"
    rebind.write_text(
        change_set_text(
            '[{"kind": "rebind", "instance": "fast", "component": "agent-v2"}]'
        ),
        encoding="utf-8",
    )
    before = len(list((copy / ".awere" / "components").iterdir()))
    patched = call("derive", base.run, "-e", copy, "cp-1-1", "--changes", rebind)
    assert patched.status == 0, patched.err
    assert len(list((copy / ".awere" / "components").iterdir())) == before + 1


def test_refused_restore_leaves_a_path_rebind_unpublished(
    base: Base, copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    package = tmp_path / "agent-v2"
    shutil.copytree(base.example / AGENT, package)
    change_bundle(package, {"NOTES.txt": "a new version"})
    experiment = Experiment(copy)
    before = experiment.pool.packages()

    with monkeypatch.context() as patch:
        patch.setattr(
            preparation,
            "restore_checks",
            lambda *args, **kwargs: [
                Refusal(
                    "test_refusal",
                    "restoring",
                    "test refusal",
                    "retry",
                    RefusalClass.VALIDITY,
                )
            ],
        )
        with pytest.raises(Refused) as error:
            asyncio.run(
                operations.restore(
                    experiment,
                    base.run,
                    checkpoint="cp-1-1",
                    changes=[runs.Rebind("fast", package)],
                )
            )
    assert error.value.refusal.code == "test_refusal"
    assert experiment.pool.packages() == before
    assert not experiment.journal_path.exists()

    async def retry() -> str:
        async with await operations.restore(
            experiment,
            base.run,
            checkpoint="cp-1-1",
            changes=[runs.Rebind("fast", package)],
        ) as live:
            await live.drive()
            return (await live.finish()).state

    assert asyncio.run(retry()) == "succeeded"
    assert len(experiment.pool.packages()) == len(before) + 1


def test_the_export_of_a_derived_run_says_that_its_lineage_needs_the_source(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    """S11 11.3.3 requires `lineage_source_needed` for the derived export, with
    standard error transport defined in 11.2 item 8."""
    derived = call("derive", base.run, "-e", copy, "cp-1-1", "--name", "arm", "--jsonl")
    assert derived.status == 0, derived.err
    run = derived.lines[0]["run_id"]
    fresh = call(
        "export", "run", base.run, "-e", copy, "--out", tmp_path / "f.awere-run"
    )
    assert fresh.status == 0 and "lineage_source_needed" not in fresh.err, fresh.err
    out = tmp_path / "d.awere-run"
    text = call("export", "run", run, "-e", copy, "--out", out)
    assert text.status == 0, text.err
    assert text.out.startswith("wrote run_export export")
    source = out.parent / f"{operations.run_name(base.run)}.awere-run"
    first, explanation, export_command, verify_command = text.err.splitlines()
    assert first.startswith("note: arm branches off from ") and "lineage" not in first
    assert explanation == "  export the local source, then verify the branch"
    assert shlex.split(export_command) == [
        "awere",
        "export",
        "run",
        base.run,
        "-e",
        str(copy),
        "-o",
        str(source),
    ]
    assert shlex.split(verify_command) == [
        "awere-verify",
        "--source",
        str(source),
        "--",
        str(out),
    ]
    as_json = call(
        "export", "run", run, "-e", copy, "--out", tmp_path / "j.awere-run", "--json"
    )
    assert as_json.status == 0 and as_json.document["run_id"] == run
    (notice,) = [json.loads(x) for x in as_json.err.splitlines()]
    check_document(notice)
    assert notice["format"] == "awere.cli.notice"
    ((code, subjects),) = [(n["code"], n["subjects"]) for n in notice["notices"]]
    assert (code, subjects) == ("lineage_source_needed", [base.run])


def test_export_with_source_writes_each_run_of_the_lineage_and_never_overwrites(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    arm = call("derive", base.run, "-e", copy, "cp-1-1", "--name", "arm", "--jsonl")
    leaf = call("derive", "arm", "-e", copy, "start", "--name", "leaf", "--jsonl")
    assert arm.status == leaf.status == 0, arm.err + leaf.err
    out = tmp_path / "leaf.awere-run"
    source = out.parent / f"{operations.run_name(base.run)}.awere-run"
    (out.parent / "arm.awere-run").write_bytes(b"")
    refused = call("export", "run", "leaf", "-e", copy, "-o", out, "--with-source")
    assert refusal_code(refused) == "output_exists" and not out.exists()
    (out.parent / "arm.awere-run").unlink()
    written = call(
        "export", "run", "leaf", "-e", copy, "-o", out, "--with-source", "--json"
    )
    assert written.status == 0 and written.err == "", written.err
    check_document(written.document)
    assert written.document["path"] == str(out)
    assert [s["path"] for s in written.document["sources"]] == [
        str(out.parent / "arm.awere-run"),
        str(source),
    ]
    assert source.is_file()


def test_a_derive_whose_snapshot_is_refused_ends_failed_with_a_start_hold(
    base: Base, copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The world keeps the
    SDK's default restore(), which refuses a changed configuration; the derive ends
    `failed`, its hold of kind `start`."""
    change = tmp_path / "change.json"
    change.write_text(
        change_set_text(
            '[{"kind": "set_config", "instance": "world", "config": {"agent_id": "w"}}]'
        ),
        encoding="utf-8",
    )
    derived = call(
        "derive", base.run, "-e", copy, "cp-1-1", "--changes", change, "--jsonl"
    )
    ended = derived.lines[-1]
    assert ended["kind"] == "ended" and ended["state"] == "failed", derived.out
    assert ended["hold"]["kind"] == "start" and ended["hold"]["instance"] == "world"
    assert ended["hold"]["reason"]["code"] == "snapshot_refused"
    assert "configuration changed" in ended["hold"]["reason"]["why"]
    assert ended["hold"]["resumable"] is False
    empty_commands = tmp_path / "commands.txt"
    empty_commands.touch()
    human = call(
        "derive", base.run, "-e", copy, "cp-1-1", "--changes", change,
        "--commands", empty_commands,
    )  # fmt: skip
    assert human.status == 1, human.out + human.err
    assert human.out.startswith("isolation: debug (no sandbox)\n")
    assert human.out.count("[not resumable]") == 1, human.out
    assert "the attempt ends as failed" in human.out
    assert "console" not in human.out, human.out

    monkeypatch.setattr(sys, "stdin", None)
    detached = call("derive", base.run, "-e", copy, "cp-1-1", "--changes", change)
    assert detached.status == 1 and detached.out.count("[not resumable]") == 1
    assert "the attempt ends as failed" in detached.out

    from awere.cli.output import Output

    held = threading.Event()
    original = Output.line

    class Terminal(io.TextIOBase):
        def isatty(self) -> bool:
            return True

        def __iter__(self) -> Iterator[str]:
            if held.wait(30):
                yield "stop\n"

    def announce(
        out: Output, name: str, body: Mapping[str, object], text: str | None
    ) -> None:
        original(out, name, body, text)
        if body.get("kind") == "held":
            held.set()

    monkeypatch.setattr(sys, "stdin", Terminal())
    monkeypatch.setattr(Output, "line", announce)
    terminal = call("derive", base.run, "-e", copy, "cp-1-1", "--changes", change)
    assert terminal.out.count("[not resumable]") == 1, terminal.out
    assert "enter stop to end the attempt" in terminal.out
    assert "stop: ok" in terminal.out and ": stopped" in terminal.out


def world_package(pool: Path) -> Path:
    """The pool entry of the example's world."""
    (package,) = [
        p
        for p in pool.iterdir()
        if json.loads((p / "manifest.json").read_text())["entry"].endswith(
            ":SimultaneousWorld"
        )
    ]
    return package


def test_a_modified_pool_package_is_refused_at_launch(base: Base, copy: Path) -> None:
    package = world_package(copy / ".awere" / "components")
    code = bundle_files(package)["simultaneous/world.py"][1]
    change_bundle(package, {"simultaneous/world.py": code + b"\n# changed\n"})
    restore = ("restore", base.run, "-e", copy, "cp-1-1", "--json")
    refused = call(*restore)
    assert refusal_code(refused) == "package_modified"
    assert "delete it and install it again" in refused.document["refusals"][0]["fix"]


def test_a_refused_run_or_plan_leaves_the_pool_as_it_was(
    base: Base, tmp_path: Path
) -> None:
    # A source directory (an unread manifest version, no `host`) is refused, and the
    # packages of the same spec that are fine are not copied into the pool either.
    directory = new_experiment(tmp_path / "fresh")
    example = tmp_path / "source-example"
    shutil.copytree(base.example, example)
    manifest = example / WORLD / "manifest.json"
    document = json.loads(manifest.read_text(encoding="utf-8"))
    del document["host"]
    document["version"] = 2
    manifest.write_text(json.dumps(document), encoding="utf-8")
    spec = example / base.spec.name
    for argv in (("run", spec, "-e", directory, "--json"),):
        refused = call(*argv)
        assert refused.status == 2, refused.err or refused.out
        assert "version_unsupported" in (refused.err + refused.out), argv
        assert not list((directory / ".awere" / "components").iterdir()), argv
        assert not run_ids(directory), argv
    # Planning refuses the unresolved schema after the packages were resolved: still nothing.
    other = json.loads(base.spec.read_text(encoding="utf-8"))
    other["instances"]["fast"]["config"] = {"unknown": 1}
    broken = base.example / "bad-config.json"
    broken.write_text(json.dumps(other), encoding="utf-8")
    refused = call("run", broken, "-e", directory, "--json")
    assert refused.status == 2, refused.err or refused.out
    assert not list((directory / ".awere" / "components").iterdir())


def test_byte_code_planted_in_a_pool_package_is_refused_and_runs_write_none(
    base: Base, copy: Path
) -> None:
    pool = copy / ".awere" / "components"
    # Two runs in a row of the same pool packages pass, and leave the pool as it was.
    for _ in range(2):
        again = call("rerun", base.run, "-e", copy, "--json")
        assert again.status == 0, again.err
    assert not list(pool.rglob("__pycache__")) and not list(pool.rglob("*.pyc"))
    package = world_package(pool)
    (package / "__pycache__").mkdir()
    (package / "__pycache__" / "barrier_world.cpython-312.pyc").write_bytes(b"x")
    for argv in (
        ("rerun", base.run, "-e", copy, "--json"),
        ("restore", base.run, "-e", copy, "cp-1-1", "--json"),
        ("derive", base.run, "-e", copy, "cp-1-1", "--json"),
    ):
        refused = call(*argv)
        assert refusal_code(refused) == "package_modified", argv
        assert (
            "delete it and install it again" in refused.document["refusals"][0]["fix"]
        )


def test_run_verifies_a_pool_package_before_using_it(base: Base, copy: Path) -> None:
    package = world_package(copy / ".awere" / "components")
    (package / "extra.txt").write_text("added")
    before = run_ids(copy)
    run = call("run", base.spec, "-e", copy, "--json")
    assert run.status == 2, run.err or run.out
    assert refusal_code(run) == "package_modified"
    assert "delete it and install it again" in (run.err + run.out)
    assert run_ids(copy) == before  # no run id was minted, no directory is left


def test_rerun_uses_the_lock_of_a_run_or_a_source(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    again = call("rerun", base.run, "-e", copy, "--name", "rerun", "--json")
    assert again.status == 0, again.err
    document = again.document
    assert document["run_id"].endswith("-rerun") and document["state"] == "succeeded"
    first = call("read", "trajectory", base.run, "-e", copy, "--jsonl").out
    second = call("read", "trajectory", document["run_id"], "-e", copy, "--jsonl").out
    assert first == second  # the same lock and seed: the same trajectory
    summary = call("read", "summary", document["run_id"], "-e", copy, "--json")
    assert "origin" not in summary.document  # a rerun is not derived
    assert call("run", base.spec, "--again", base.run, "-e", copy).status == 64
    assert call("rerun", base.run, "-e", copy, "--seed", "1").status == 64
    # From an imported run export, with its packages imported too.
    archive = tmp_path / "run.awere-run"
    assert call("export", "run", base.run, "-e", copy, "--out", archive).status == 0
    other = new_experiment(tmp_path / "other")
    assert call("import", archive, "-e", other).status == 0
    missing = call("rerun", base.run, "-e", other)
    assert refusal_code(missing) == "component_not_found"
    for package in sorted((copy / ".awere" / "components").iterdir()):
        assert call("install", package, "-e", other).status == 0
    assert refusal_code(call("rerun", base.run, "-e", other)) == "sandbox_required"
    human = call("rerun", base.run, "-e", other, "--allow-no-sandbox")
    assert human.status == 0, human.err
    assert "ended at 4 s (time limit)" in human.out


# Lineage --------------------------------------------------------------------------


def test_lineage_is_looked_up_in_runs_and_sources(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    derived = call(
        "derive", base.run, "-e", copy, "cp-1-1", "--name", "arm",
        "--json",
    )  # fmt: skip
    assert derived.status == 0, derived.err
    arm = derived.document["run_id"]
    found = call("read", "lineage", arm, "-e", copy, "--json").document
    assert found["format"] == "awere.cli.lineage" and found["partial"] is False
    (level,) = found["levels"]
    assert level["origin"]["source_run_id"] == base.run
    assert level["source"] == str(copy / ".awere" / "runs" / base.run)
    joined = call("read", "trajectory", "--lineage", arm, "-e", copy, "--jsonl")
    assert joined.status == 0 and joined.lines[-1]["part"] == "run_end"
    (joined_digest,) = call(
        "read", "trajectory", "--lineage", arm, "-e", copy, "--digest", "--jsonl"
    ).lines
    (base_digest,) = call(
        "read", "trajectory", base.run, "-e", copy, "--digest", "--jsonl"
    ).lines
    assert joined_digest["lineage"] and joined_digest["ended"]
    assert joined_digest["digest"] == base_digest["digest"]

    fresh = call("read", "lineage", base.run, "-e", copy, "--json").document
    assert fresh["levels"] == [] and fresh["partial"] is False
    # Another experiment that imported only the derived run has a partial chain.
    archive = tmp_path / "arm.awere-run"
    assert call("export", "run", arm, "-e", copy, "--out", archive).status == 0
    other = new_experiment(tmp_path / "other")
    assert call("import", archive, "-e", other).status == 0
    partial = call("read", "lineage", arm, "-e", other, "--json").document
    assert partial["partial"] is True and "source" not in partial["levels"][0]
    refused = call("read", "trajectory", "--lineage", arm, "-e", other, "--jsonl")
    assert refusal_code(refused) == "source_not_found"
    source = tmp_path / "base.awere-run"
    assert call("export", "run", base.run, "-e", copy, "--out", source).status == 0
    assert call("import", source, "-e", other).status == 0
    complete = call("read", "lineage", arm, "-e", other, "--json").document
    assert complete["partial"] is False
    assert complete["levels"][0]["source"] == str(
        other / ".awere" / "sources" / f"{base.run}.awere-run"
    )
    assert (
        call("read", "trajectory", "--lineage", arm, "-e", other, "--jsonl").status == 0
    )


# Run arguments, import rules and lineage problems -----------------------------------


def test_a_run_argument_is_a_run_id_never_a_path(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    other = new_experiment(tmp_path / "other")
    outside = f"../../copy/runs/{base.run}"
    absolute = str(copy / ".awere" / "runs" / base.run)
    for bad in (outside, absolute, "@latest", f"{base.run}/.."):
        for argv in (
            ("restore", bad, "-e", other, "cp-1-1"),
            ("derive", bad, "-e", other, "cp-1-1"),
            ("rerun", bad, "-e", other),
            ("export", "run", bad, "-e", other, "--out", tmp_path / "x.awere-run"),
            (
                "export",
                "checkpoint",
                bad,
                "cp-1-1",
                "-e",
                other,
                "--out",
                tmp_path / "x",
            ),
            ("read", "summary", bad, "-e", other),
            ("read", "lineage", bad, "-e", other),
            ("read", "trajectory", "--lineage", bad, "-e", other),
        ):
            called = call(*argv)
            assert called.status == 64, (argv, called.err)
            assert "RUN must be a full id" in called.err
    assert run_ids(other) == [] and not (tmp_path / "x.awere-run").exists()
    # The experiment layer refuses it too, whoever calls it.
    from awere.base.refusal import Refused
    from awere.experiment.directory import Experiment

    with pytest.raises(Refused) as raised:
        Experiment(other).run_directory(outside)
    assert raised.value.refusal.code == "run_id_invalid"
    with pytest.raises(Refused):
        Experiment(other).source(absolute, "reading")


def checkpoint_names(experiment: Path, run: str) -> list[str]:
    listed = call("read", "checkpoints", run, "-e", experiment, "--json").document
    return [c["name"] for c in listed["checkpoints"]]


def test_a_run_id_holds_one_export_or_distinct_checkpoint_files_in_sources(
    base: Base, copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLI_KEY", KEY)
    key = ("--key", "CLI_KEY")
    plain = tmp_path / "plain.awere-run"
    sealed = tmp_path / "sealed.awere-run"
    assert call("export", "run", base.run, "-e", copy, "--out", plain).status == 0
    assert (
        call("export", "run", base.run, "-e", copy, "--out", sealed, *key).status == 0
    )
    cp1, cp2 = tmp_path / "cp1", tmp_path / "cp2"
    for name, target in (("cp-1-1", cp1), ("cp-1-2", cp2)):
        exported = call(
            "export", "checkpoint", base.run, name, "-e", copy, "--out", target
        )
        assert exported.status == 0, exported.err
    sealed_cp = tmp_path / "sealed-cp"
    sealed_exported = call(
        "export", "checkpoint", base.run, "cp-1-1", "-e", copy, "--out", sealed_cp, *key
    )
    assert sealed_exported.status == 0, sealed_exported.err

    def sources(directory: Path) -> list[str]:
        return sorted(p.name for p in (directory / ".awere" / "sources").iterdir())

    def conflict(called: Called, entry: str) -> None:
        assert refusal_code(called) == "source_conflict"
        assert (
            f"preview with `awere remove source {base.run}`" in called.err + called.out
        )
        assert "repeat with `--confirm`" in called.err + called.out
        assert entry in called.err + called.out

    # One export: the same file again is a no-op, a plain or encrypted variant is refused.
    one = new_experiment(tmp_path / "one")
    assert call("import", plain, "-e", one).status == 0
    again = call("import", plain, "-e", one, "--json")
    assert again.document["added"] is False
    entry = f"{base.run}.awere-run"
    conflict(call("import", sealed, "-e", one, *key), entry)
    conflict(call("import", sealed, "-e", one, *key, "--json"), entry)
    # A checkpoint file the export carries adds nothing.
    carried = call("import", cp1, "-e", one, "--json").document
    assert carried["added"] is False
    assert sources(one) == [entry]
    # The encrypted variant first, then the plain one.
    two = new_experiment(tmp_path / "two")
    assert call("import", sealed, "-e", two, *key).status == 0
    conflict(call("import", plain, "-e", two), entry)
    assert call("import", sealed, "-e", two, *key).status == 0
    # A later export of the run (more history) cannot replace an earlier one.
    assert call("restore", base.run, "-e", copy, "cp-1-1").status == 0
    grown = tmp_path / "grown.awere-run"
    assert call("export", "run", base.run, "-e", copy, "--out", grown).status == 0
    conflict(call("import", grown, "-e", one), entry)
    # Checkpoint files with distinct checkpoints live side by side; a full export that
    # does not carry the new checkpoint, or a variant of a checkpoint file, is refused.
    three = new_experiment(tmp_path / "three")
    assert call("import", cp1, "-e", three).status == 0
    assert call("import", cp2, "-e", three).status == 0
    assert call("import", cp1, "-e", three, "--json").document["added"] is False
    assert len(sources(three)) == 2
    first_entry = sorted(sources(three))[0]
    assert refusal_code(call("import", grown, "-e", three)) == "source_conflict"
    variant = call("import", sealed_cp, "-e", three, *key)
    assert refusal_code(variant) == "source_conflict"
    assert len(sources(three)) == 2
    # A checkpoint of the grown run, beside the earlier full export: refused.
    new_name = checkpoint_names(copy, base.run)[-1]
    assert new_name == "cp-2-1"
    fresh = tmp_path / "fresh-cp"
    assert (
        call(
            "export", "checkpoint", base.run, new_name, "-e", copy, "--out", fresh
        ).status
        == 0
    )
    conflict(call("import", fresh, "-e", one), entry)
    assert first_entry.endswith(".awere-ckpt")


def test_lineage_reports_a_locked_or_damaged_source_apart_from_a_missing_one(
    base: Base, copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLI_KEY", KEY)
    key = ("--key", "CLI_KEY")
    derived = call(
        "derive",
        base.run,
        "-e",
        copy,
        "cp-1-1",
        "--name",
        "arm",
        "--json",
    )
    assert derived.status == 0, derived.err
    arm = derived.document["run_id"]
    source, arm_export = tmp_path / "base.awere-run", tmp_path / "arm.awere-run"
    assert (
        call("export", "run", base.run, "-e", copy, "--out", source, *key).status == 0
    )
    assert call("export", "run", arm, "-e", copy, "--out", arm_export, *key).status == 0
    other = new_experiment(tmp_path / "other")
    assert call("import", arm_export, "-e", other, *key).status == 0
    assert call("import", source, "-e", other, *key).status == 0
    # Everything is encrypted: with the key the chain is complete.
    keyed = call("read", "lineage", arm, "-e", other, *key, "--json").document
    assert keyed["partial"] is False and "problem" not in keyed["levels"][0]
    # A plain run beside an encrypted source: the lineage of the plain one needs --key.
    plain_arm = tmp_path / "plain-arm.awere-run"
    assert call("export", "run", arm, "-e", copy, "--out", plain_arm).status == 0
    mixed = new_experiment(tmp_path / "mixed")
    assert call("import", plain_arm, "-e", mixed).status == 0
    assert call("import", source, "-e", mixed, *key).status == 0
    found = call("read", "lineage", arm, "-e", mixed, "--json").document
    assert found["partial"] is True
    (level,) = found["levels"]
    assert "source" not in level and "pass `--key`" in level["problem"]
    text = call("read", "lineage", arm, "-e", mixed).out
    assert "cannot be used" in text and "pass `--key`" in text
    refused = call("read", "trajectory", "--lineage", arm, "-e", mixed, "--jsonl")
    assert refusal_code(refused) == "source_unreadable"
    assert "--key" in refused.out
    # With the key the chain is complete.
    complete = call("read", "lineage", arm, "-e", mixed, *key, "--json").document
    assert complete["partial"] is False
    # A damaged source is told apart from a missing one.
    damaged = mixed / ".awere" / "sources" / f"{base.run}.awere-run"
    damaged.chmod(0o644)
    damaged.write_bytes(damaged.read_bytes()[:-200])
    broken = call("read", "lineage", arm, "-e", mixed, *key, "--json").document
    assert broken["partial"] is True
    assert "verify or re-import" in broken["levels"][0]["problem"]
    refused = call("read", "trajectory", "--lineage", arm, "-e", mixed, *key, "--jsonl")
    assert refusal_code(refused) == "source_unreadable"
    damaged.unlink()
    gone = call("read", "lineage", arm, "-e", mixed, "--json").document
    assert gone["partial"] is True and "problem" not in gone["levels"][0]


# Garbage collection ---------------------------------------------------------------


def test_gc_reports_and_deletes_unused_packages_only_with_confirm(
    base: Base, copy: Path, tmp_path: Path
) -> None:
    unused = tmp_path / "unused"
    shutil.copytree(base.example / AGENT, unused)
    change_bundle(unused, {"extra.txt": "not used by any run"})
    assert call("install", unused, "-e", copy).status == 0
    report = call("gc", "-e", copy, "--json").document
    assert report["format"] == "awere.cli.gc" and report["deleted"] is False
    (digest,) = report["packages"]
    assert (copy / ".awere" / "components" / digest.replace(":", "-")).is_dir()
    deleted = call("gc", "-e", copy, "--confirm", "--json").document
    assert deleted["deleted"] is True
    assert not (copy / ".awere" / "components" / digest.replace(":", "-")).exists()
    assert len(list((copy / ".awere" / "components").iterdir())) == 2
    assert call("read", "summary", base.run, "-e", copy).status == 0


# Conformance ----------------------------------------------------------------------


def test_the_protocol_suite_runs_against_a_host_command() -> None:
    case = "lifecycle/baseline-is-a-copy"
    report = call(
        "protocol",
        "check",
        "--command",
        shlex.join(SDK_HOST),
        "--bundle",
        SDK_PROBE,
        "--case",
        case,
        "--json",
    )
    assert report.status == 0, report.out
    document = report.document
    assert document["format"] == "awere.cli.conformance"
    assert document["suite"] == "protocol"
    assert document["ok"] is True and document["report"]["counts"]["fail"] == 0
    assert [c["name"] for c in document["report"]["cases"]] == [case]
    failing = call(
        "protocol", "check", "--command", "false", "--bundle", SDK_PROBE, "--case", case
    )
    assert failing.status == 1


def test_the_component_suite_checks_a_run_spec(base: Base) -> None:
    scenario = base.example / "conformance.json"
    report = call(
        "component", "check", scenario, "--subject", "world",
        "--schemas", base.example / SCHEMAS, "--json",
    )  # fmt: skip
    assert report.status == 0, report.out
    document = report.document
    assert document["suite"] == "component" and document["ok"] is True


def test_run_selectors_work_for_every_run_command(
    base: Base,
    copy: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    nested = copy / "analysis" / "nested"
    nested.mkdir(parents=True)
    monkeypatch.chdir(nested)
    # Discovery and exact names work together, and read output keeps the full id.
    for view in ("summary", "checkpoints", "lineage"):
        document = call("read", view, "base", "--json").document
        assert document["run_id"] == base.run
    assert (
        call("read", "checkpoints", "base", "cp-1-1", "--json").document["run_id"]
        == base.run
    )
    assert call("read", "trajectory", "base", "--lineage", "--jsonl").status == 0
    assert call("read", "records", "base", "--jsonl").status == 0
    assert call("read", "evidence", "base", "--jsonl").status == 0
    for unit, extra in (("run", ()), ("checkpoint", ("cp-1-1",))):
        exported = call("export", unit, "base", *extra, "-o", tmp_path / unit, "--json")
        assert exported.document["run_id"] == base.run
    derived = call("derive", "base", "cp-1-1", "-n", "arm", "--json")
    assert derived.status == 0, derived.err
    arm = derived.document["run_id"]
    summary = call("read", "summary", "arm", "--json").document
    assert summary["origin"]["source_run_id"] == base.run
    repeated = call("rerun", "base", "--json")
    assert repeated.status == 0, repeated.err
    summary = call("read", "summary", repeated.document["run_id"], "--json").document
    assert summary["rerun_of"]["run_id"] == base.run
    assert call("restore", "base", "cp-1-1", "--json").document["run_id"] == base.run
    # Unique prefixes work too, including a source read by name after import.
    assert call("read", "summary", arm[:-4], "--json").document["run_id"] == arm
    other = new_experiment(tmp_path / "other")
    assert call("import", tmp_path / "run", "-e", other).status == 0
    assert (
        call("read", "summary", "base", "-e", other, "--json").document["run_id"]
        == base.run
    )
    # The object reader resolves RUN before looking up its requested digest.
    assert (
        refusal_code(
            call(
                "read",
                "object",
                "base",
                "sha256:" + "0" * 64,
                "-o",
                tmp_path / "object",
            )
        )
        == "object_unknown"
    )


@pytest.mark.parametrize("name", [".", "..", ".hidden", "_arm", "-arm"])
@pytest.mark.parametrize("command", ["run", "rerun", "derive"])
def test_new_run_names_require_an_initial_lowercase_letter_or_digit(
    name: str,
    command: str,
    base: Base,
    copy: Path,
) -> None:
    args: tuple[str | Path, ...] = (
        (base.spec,)
        if command == "run"
        else (base.run, "cp-1-1")
        if command == "derive"
        else (base.run,)
    )
    before = run_ids(copy)
    refused = call(command, *args, "-e", copy, f"--name={name}", "--json")
    assert refusal_code(refused) == "run_name_invalid"
    assert run_ids(copy) == before


def test_an_exact_name_wins_and_the_notice_stays_out_of_the_runs_data(
    base: Base, copy: Path
) -> None:
    """The exact name wins over id prefixes; the notice that names
    the other run goes to standard error, as text or `awere.cli.notice`."""
    name = base.run[:4]  # the year: a prefix of every id minted this year
    again = call("rerun", base.run, "-e", copy, "-n", name, "--json")
    assert again.status == 0, again.err
    named = again.document["run_id"]
    assert named.endswith("-" + name) and named != base.run
    text = call("read", "summary", name, "-e", copy)
    assert text.status == 0, text.err
    assert text.out == call("read", "summary", named, "-e", copy).out
    assert (
        text.err.startswith(f"note: {name} selects the run named")
        and base.run in text.err
    )
    for view, mode in (("summary", "--json"), ("trajectory", "--jsonl")):
        selected = call("read", view, name, "-e", copy, mode)
        plain = call("read", view, named, "-e", copy, mode)
        assert selected.status == 0, selected.err
        # The run's data is the same as when it is selected by its full id.
        assert selected.lines and selected.out == plain.out and plain.err == ""
        (notice,) = [json.loads(line) for line in selected.err.splitlines()]
        check_document(notice)
        assert notice["format"] == "awere.cli.notice"
        (item,) = notice["notices"]
        assert item["code"] == "run_name_shadows_id_prefix"
        assert item["subjects"] == [base.run] and base.run in item["message"]
    summary = call("read", "summary", name, "-e", copy, "--json").document
    assert summary["run_id"] == named


def test_named_inputs_through_run_restore_derive_and_sealed_export(
    base: Base, copy: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def cli(*args: str | Path) -> Called:
        return call(*args, "-e", copy, "--json")

    first_input = cli("read", "spec", base.run).document
    assert first_input["source"] == base.spec.name
    assert first_input["text"].encode() == base.spec.read_bytes()
    bad = cli("add", "spec", "legacy", "--from-run", base.run)
    assert refusal_code(bad) == "spec_path_reference"

    document = json.loads(first_input["text"])
    with runs.open_run(copy / ".awere" / "runs" / base.run) as history:
        locked = history.lock()
    document["components"] = {
        instance["component"]: {
            "digest": locked.instances[name].component.package_digest
        }
        for name, instance in document["instances"].items()
    }
    draft = tmp_path / "Portable.json"
    originals = (json.dumps(document, indent=2) + "\r\n").encode()
    draft.write_bytes(originals)
    fresh = cli("run", draft, "--save", "settled", "--seed", "3").document
    assert fresh["state"] == "succeeded" and fresh["run_id"].endswith("-settled")
    assert (copy / ".awere/specs/settled.json").read_bytes() == originals
    fresh_id = fresh["run_id"]
    assert cli("read", "spec", fresh_id).document["text"].encode() == originals
    by_name = cli("run", "settled", "--seed", "3").document
    assert by_name["run_id"].endswith("-settled")
    assert cli("read", "spec", by_name["run_id"]).document["source"] == "settled"

    changes = tmp_path / "changes.json"
    change_bytes = (
        change_set_text('[{"kind": "settings", "recording": "digest"}]') + "\r\n"
    ).encode()
    changes.write_bytes(change_bytes)
    assert cli("add", "change", "patch", changes).status == 0
    assert cli("restore", fresh_id, "cp-1-1", "-c", "patch").status == 0
    restored = cli("read", "spec", fresh_id, "--attempt", "2").document
    assert restored["source"] == "patch" and restored["kind"] == "change_set"
    assert restored["text"].encode() == change_bytes
    derived = cli("derive", fresh_id, "cp-1-1", "-c", changes).document
    assert derived["state"] == "succeeded"
    derived_id = derived["run_id"]
    stored = cli("read", "spec", derived_id).document
    assert stored["kind"] == "change_set" and stored["source"] == changes.name
    assert stored["text"].encode() == change_bytes
    rerun = cli("rerun", fresh_id).document
    assert refusal_code(cli("read", "spec", rerun["run_id"])) == "spec_not_recorded"

    archive = tmp_path / "input.awere-run"
    monkeypatch.setenv("CLI_KEY", KEY)
    key = ("--key", "CLI_KEY")
    assert cli("export", "run", fresh_id, "-o", archive, *key).status == 0
    assert originals not in archive.read_bytes()
    other = tmp_path / "loaded"
    assert call("init", other).status == 0
    assert call("import", archive, "-e", other, *key).status == 0
    assert (
        call(
            "add", "spec", "recovered", "--from-run", fresh_id, "-e", other, *key
        ).status
        == 0
    )
    assert (
        call(
            "add", "change", "recovered", "--from-run", fresh_id, "-e", other, *key
        ).status
        == 0
    )
    assert (other / ".awere/specs/recovered.json").read_bytes() == originals
    assert (other / ".awere/changes/recovered.json").read_bytes() == change_bytes
