"""Authored inputs, named-document validation and the experiment hold."""

from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import threading
from pathlib import Path
from typing import Any

import pytest

from awere import runs
from awere.attempt import store as attempt_store
from awere.attempt.store import AUTHORED_INPUT_LIMIT, AuthoredInput, RunStore
from awere.base.canonical import canonical_bytes
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.cli import args as cli_args
from awere.cli import main
from awere.experiment import named, operations
from awere.experiment.directory import Experiment
from awere.experiment.ids import RUN_ID_PATTERN
from tests.support.cli_documents import check
from tests.support.run_runs import pool_for, start_scenario
from tests.unit.test_sched_properties import FAMILIES

_VECTOR = json.loads(
    (Path(__file__).parents[2] / "spec/vectors/named-inputs.json").read_bytes()
)
_SPEC = b'{ "format":"awere.run-spec", "version":1, "components":{}, "instances":{}, "options":{"isolation":"debug"} }\r\n'
_CHANGE = _VECTOR["stored_input"]["text"].encode("utf-8")


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _json(
    capsys: pytest.CaptureFixture[str],
    project: Path,
    *args: str | Path,
    status: int = 0,
) -> tuple[dict[str, Any], str]:
    assert main([*map(str, args), "-e", str(project), "--json"]) == status
    out, err = capsys.readouterr()
    document = json.loads(out)
    check(document)
    return document, err


@pytest.mark.parametrize("case", _VECTOR["cases"], ids=lambda case: case["name"])
def test_named_validation_vector(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], case: dict[str, Any]
) -> None:
    project = tmp_path / "project"
    Experiment.create(project)
    source = tmp_path / "source.json"
    source.write_text(json.dumps(case["document"]))
    group = named.COMMANDS[case["kind"]]
    expected = case["expected"]
    result, _ = _json(
        capsys,
        project,
        "add",
        group,
        "vector",
        source,
        status=0 if expected == "valid" else 2,
    )
    if expected != "valid":
        assert result["refusals"][0]["code"] == expected
        assert not (project / ".awere" / named.DIRECTORIES[case["kind"]]).exists()


@pytest.mark.parametrize(
    ("group", "folder", "original"),
    [
        ("spec", "specs", _SPEC),
        ("change", "changes", _CHANGE),
    ],
)
def test_named_document_roundtrip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    group: str,
    folder: str,
    original: bytes,
) -> None:
    project = tmp_path / "project"
    experiment = Experiment.create(project)
    source = tmp_path / "input"
    source.write_bytes(original)
    result, _ = _json(capsys, project, "list", folder)
    assert result["documents"] == []
    assert not (experiment.root / folder).exists()
    first, notice = _json(capsys, project, "add", group, "baseline", source)
    assert first["documents"] == [{"name": "baseline", "digest": _digest(original)}]
    assert notice == ""
    target = experiment.root / folder / "baseline.json"
    initial_inode = target.stat().st_ino
    _, notice = _json(capsys, project, "add", group, "baseline", source)
    assert notice == ""
    assert target.stat().st_ino == initial_inode
    updated = original + b" "
    source.write_bytes(updated)
    _, notice = _json(capsys, project, "add", group, "baseline", source)
    assert json.loads(notice)["notices"][0]["code"] == "spec_replaced"
    assert _digest(original) in notice and _digest(updated) in notice
    assert target.stat().st_ino != initial_inode
    assert target.read_bytes() == updated
    assert main(["show", group, "baseline", "-e", str(project)]) == 0
    assert capsys.readouterr().out.encode() == updated
    shown, _ = _json(capsys, project, "show", group, "baseline")
    assert shown["documents"] == [
        {"name": "baseline", "digest": _digest(updated), "text": updated.decode()}
    ]
    removed, _ = _json(capsys, project, "remove", group, "baseline")
    assert removed["items"] == [
        {
            "name": "baseline",
            "digest": _digest(updated),
            "bytes": len(updated),
            "files": 1,
            "used_by": [],
        }
    ]
    missing, _ = _json(capsys, project, "show", group, "baseline", status=2)
    assert missing["refusals"][0]["code"] == "spec_not_found"
    assert f"awere list {folder}" in missing["refusals"][0]["fix"]


@pytest.mark.parametrize("name", ["../out", "lpt9", "CON", "x.json", "x" * 65])
def test_named_add_refuses_invalid_name(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    project = tmp_path / "project"
    Experiment.create(project)
    source = tmp_path / "input.json"
    source.write_bytes(_SPEC)
    doc, _ = _json(capsys, project, "add", "spec", name, source, status=2)
    assert doc["refusals"][0]["code"] == "spec_name_invalid"


def test_argument_form_is_independent_of_existing_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path)
    monkeypatch.chdir(tmp_path)
    draft = tmp_path / "bare"
    draft.write_bytes(_SPEC)
    missing, _ = _json(capsys, tmp_path, "run", "--plan", "bare", status=2)
    assert missing["refusals"][0]["code"] == "spec_not_found"
    file_plan, _ = _json(capsys, tmp_path, "run", "--plan", "./bare", "-s", "7")
    _json(capsys, tmp_path, "add", "spec", "bare", draft)
    named_plan, _ = _json(capsys, tmp_path, "run", "--plan", "bare", "-s", "7")
    assert named_plan["lock_digest"] == file_plan["lock_digest"]
    assert "!/specs/\n!/changes/\n" in (experiment.root / ".gitignore").read_text()


def test_planning_a_name_requires_an_experiment() -> None:
    with pytest.raises(Refused) as error:
        operations.plan(named.Name("baseline"))
    assert error.value.refusal.code == "experiment_not_found"


@pytest.mark.parametrize(
    ("options", "expected_name", "source"),
    [
        (["--save", "settled"], "settled", "Document.json"),
        (["--save", "settled", "--name", "explicit"], "explicit", "Document.json"),
        (["--in-memory-input"], None, None),
        (["--in-memory-input", "--save", "settled"], None, None),
        (["--in-memory-input", "--name", "explicit"], "explicit", None),
    ],
)
def test_run_name_and_source_follow_the_input_origin(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    expected_name: str | None,
    source: str | None,
) -> None:
    Experiment.create(tmp_path)
    draft = tmp_path / "Document.json"
    draft.write_bytes(_SPEC)
    identifiers: list[str] = []

    async def launch(prepared, directory, *, run_id, before_record=None, **kwargs):
        identifiers.append(run_id)
        match = RUN_ID_PATTERN.fullmatch(run_id)
        assert match is not None and match["name"] == expected_name
        if before_record is not None:
            before_record()
        with RunStore(directory / "store") as store:
            store.create_run(run_id, {})
            store.new_attempt({}, authored_input=prepared.local.options.authored_input)
        raise Refused(
            Refusal(
                "launch_failed",
                "launch",
                "test failure",
                "retry",
                RefusalClass.ENGINEERING,
            )
        )

    monkeypatch.setattr(operations, "begin_start", launch)
    refused, _ = _json(capsys, tmp_path, "run", draft, *options, status=2)
    assert refused["refusals"][0]["code"] == "launch_failed"
    item, _ = _json(capsys, tmp_path, "read", "spec", identifiers[0])
    assert item["text"].encode() == _SPEC
    if source is None:
        assert "source" not in item
    else:
        assert item["source"] == source


@pytest.mark.parametrize(
    ("options", "expected"),
    [
        (["-c", "tuned"], "tuned"),
        (["-c", "./Arm-B.json"], "arm-b"),
        (["-c", "./not valid.json"], None),
        (["-c", "tuned", "--name", "explicit"], "explicit"),
        (["-c", "./Arm-B.json", "--in-memory-input"], None),
        ([], None),
    ],
)
def test_a_derived_run_takes_the_name_of_its_change_set(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    options: list[str],
    expected: str | None,
) -> None:
    Experiment.create(tmp_path)
    monkeypatch.chdir(tmp_path)
    for draft in ("Arm-B.json", "not valid.json"):
        (tmp_path / draft).write_bytes(_CHANGE)
    _json(capsys, tmp_path, "add", "change", "tuned", "Arm-B.json")
    names: list[str | None] = []

    async def launch(_source, _directory, run_id, **kwargs):
        match = RUN_ID_PATTERN.fullmatch(run_id)
        assert match is not None
        names.append(match["name"])
        raise Refused(
            Refusal(
                "launch_failed",
                "launch",
                "test failure",
                "retry",
                RefusalClass.ENGINEERING,
            )
        )

    monkeypatch.setattr(cli_args, "resolve_run", lambda _experiment, run, _notice: run)
    monkeypatch.setattr(operations, "derive_source", lambda *_: tmp_path)
    monkeypatch.setattr(operations, "source_kind", lambda _: "run_directory")
    monkeypatch.setattr(operations, "verify_packages", lambda *_: None)
    import contextlib
    from types import SimpleNamespace

    local = SimpleNamespace(
        source=SimpleNamespace(lock=None),
        prepared=SimpleNamespace(planned=SimpleNamespace(lock=None)),
        planner=SimpleNamespace(
            options=runs.AttemptOptions(),
            resolver=SimpleNamespace(has_pending=False),
            fetch_images=lambda: None,
        ),
    )
    monkeypatch.setattr(
        operations,
        "preparing_derive",
        lambda *args, **kwargs: contextlib.nullcontext(local),
    )
    monkeypatch.setattr(operations, "begin_local_derive", launch)
    refused, _ = _json(capsys, tmp_path, "derive", "base", "cp-1-1", *options, status=2)
    assert refused["refusals"][0]["code"] == "launch_failed"
    assert names == [expected]


def test_saved_name_survives_launch_refusal_and_plan_refusal_leaves_it_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "project"
    experiment = Experiment.create(project)
    draft = tmp_path / "draft.json"

    async def unavailable(*args: object, **kwargs: Any) -> None:
        descriptor = os.open(experiment.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            with pytest.raises(BlockingIOError):
                fcntl.flock(descriptor, fcntl.LOCK_SH | fcntl.LOCK_NB)
        finally:
            os.close(descriptor)
        draft.write_bytes(b"changed after planning")
        raise Refused(
            Refusal(
                "launch_failed",
                "launch",
                "test failure",
                "retry",
                RefusalClass.ENGINEERING,
            )
        )

    draft.write_bytes(
        _SPEC.replace(
            b'"isolation":"debug"', b'"isolation":"debug","clock":{"kind":"real_time"}'
        )
    )
    destination = experiment.root / "specs" / "saved.json"
    refused, err = _json(capsys, project, "run", draft, "--save", "saved", status=2)
    assert refused["refusals"][0]["code"] == "real_time_unsupported"
    assert not destination.exists() and not err
    draft.write_bytes(_SPEC)
    monkeypatch.setattr(operations, "begin_start", unavailable)
    refused, err = _json(capsys, project, "run", draft, "--save", "saved", status=2)
    assert refused["refusals"][0]["code"] == "launch_failed"
    assert json.loads(err)["notices"][0]["code"] == "spec_saved_run_failed"
    assert destination.read_bytes() == _SPEC
    assert list(experiment.entries()) == []


@pytest.mark.parametrize("during_start", [True, False])
def test_run_save_io_error_is_a_refusal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    during_start: bool,
) -> None:
    experiment = Experiment.create(tmp_path)
    draft = tmp_path / "draft.json"
    draft.write_bytes(_SPEC)
    saves = []

    def cannot_save(*args: object) -> None:
        saves.append(args)
        raise OSError("test write failure")

    async def launch_refused(*args: object, **kwargs: object) -> None:
        raise Refused(
            Refusal(
                "launch_failed",
                "launch",
                "test failure",
                "retry",
                RefusalClass.ENGINEERING,
            )
        )

    if not during_start:
        monkeypatch.setattr(operations, "begin_start", launch_refused)
    monkeypatch.setattr(named, "save", cannot_save)
    refused, err = _json(capsys, tmp_path, "run", draft, "--save", "settled", status=2)
    assert refused["refusals"][0]["code"] == "spec_unavailable"
    assert "test write failure" in refused["refusals"][0]["why"]
    assert len(saves) == 1
    assert not err
    assert list(experiment.entries()) == []


def test_list_waits_for_atomic_add(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path)
    source = tmp_path / "spec.json"
    source.write_bytes(_SPEC)
    entered, release, reader_done = (threading.Event() for _ in range(3))
    original_save = named.save

    def held_save(*args: Any) -> Any:
        entered.set()
        assert release.wait(5)
        return original_save(*args)

    monkeypatch.setattr(named, "save", held_save)
    statuses: list[int] = []

    def reader() -> None:
        statuses.append(main(["list", "specs", "-e", str(tmp_path), "--json"]))
        reader_done.set()

    writer = threading.Thread(
        target=lambda: statuses.append(
            main(["add", "spec", "s", str(source), "-e", str(tmp_path)])
        )
    )
    reading = threading.Thread(target=reader)
    writer.start()
    try:
        assert entered.wait(5)
        reading.start()
        assert not reader_done.wait(0.1)
    finally:
        release.set()
        writer.join(5)
        if reading.ident is not None:
            reading.join(5)
    assert statuses == [0, 0]
    assert not writer.is_alive() and not reading.is_alive()
    assert (experiment.root / "specs" / "s.json").read_bytes() == _SPEC
    assert any(
        '"digest":"' + _digest(_SPEC) in line
        for line in capsys.readouterr().out.splitlines()
    )


def test_attempt_selection_and_recovery(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    experiment = Experiment.create(tmp_path)
    run_id, directory = experiment.new_run_directory("source")
    with RunStore(directory / "store") as store:
        store.create_run(run_id, {})
        store.new_attempt({})
        change = AuthoredInput.from_bytes("change_set", "changes.json", _CHANGE)
        store.new_attempt({}, authored_input=change)
        store.new_attempt(
            {}, authored_input=AuthoredInput.from_bytes("run_spec", "source", _SPEC)
        )
        assert change.document() == _VECTOR["stored_input"]
    result, _ = _json(capsys, tmp_path, "read", "spec", "source")
    assert result == {"format": "awere.cli.input", "version": 1, **change.document()}
    missing, _ = _json(
        capsys, tmp_path, "read", "spec", "source", "--attempt", "1", status=2
    )
    assert missing["refusals"][0]["code"] == "spec_not_recorded"
    for command in (
        ("read", "spec", "source"),
        ("add", "change", "recovered", "--from-run", "source"),
    ):
        absent, _ = _json(capsys, tmp_path, *command, "--attempt", "4", status=2)
        assert absent["refusals"][0]["code"] == "attempt_unknown"
        assert "attempt 4" in absent["refusals"][0]["stopped"]
    missing, _ = _json(
        capsys, tmp_path, "add", "spec", "recovered", "--from-run", "source", status=2
    )
    assert missing["refusals"][0]["code"] == "spec_not_recorded"
    mismatch, _ = _json(
        capsys, tmp_path, "add", "change", "recovered", "--from-run", "source", status=2
    )
    assert mismatch["refusals"][0]["code"] == "input_kind_mismatch"
    _json(
        capsys,
        tmp_path,
        "add",
        "change",
        "recovered",
        "--from-run",
        "source",
        "--attempt",
        "2",
    )
    assert (experiment.root / "changes" / "recovered.json").read_bytes() == _CHANGE
    missing, _ = _json(
        capsys, tmp_path, "restore", "source", "cp-1-1", "-c", "absent", status=2
    )
    assert missing["refusals"][0]["code"] == "spec_not_found"
    assert "awere list changes" in missing["refusals"][0]["fix"]


def test_oversize_encoded_input_refuses_before_start(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    experiment = Experiment.create(tmp_path)
    source = tmp_path / "draft.json"
    # Legal trailing JSON whitespace takes two bytes per newline in the record.
    size = len(
        canonical_bytes(
            AuthoredInput.from_bytes("run_spec", source.name, _SPEC).document()
        )
    )
    padding = AUTHORED_INPUT_LIMIT - size
    exact = _SPEC + b"\n" * (padding // 2) + b" " * (padding % 2)
    item = AuthoredInput.from_bytes("run_spec", source.name, exact)
    assert len(canonical_bytes(item.document())) == 32 * 1024 * 1024
    source.write_bytes(exact + b" ")
    refused, _ = _json(capsys, tmp_path, "run", source, "--save", "too-large", status=2)
    assert refused["refusals"][0]["code"] == "input_too_large"
    assert "32 MiB encoded input limit" in refused["refusals"][0]["why"]
    assert not (experiment.root / "specs").exists()
    assert list(experiment.entries()) == []

    # The input itself fits. The complete attempt line with the lock and
    # scheduling metadata crosses the bound and leaves no partial run.
    monkeypatch.setattr(attempt_store, "EXPORT_STRUCTURAL_LIMIT", 1024)
    source.write_bytes(_SPEC + b" " * 700)
    refused, _ = _json(capsys, tmp_path, "run", source, "--save", "too-large", status=2)
    assert refused["refusals"][0]["code"] == "input_too_large"
    assert not (experiment.root / "specs").exists()
    assert list(experiment.entries()) == []


def test_sealed_export_preserves_and_protects_the_attempt_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    project = tmp_path / "project"
    experiment = Experiment.create(project)
    run_id, directory = experiment.new_run_directory("portable")
    attempt_input = AuthoredInput.from_bytes("run_spec", "draft.json", _SPEC)
    scenario = FAMILIES["graph"](2)

    async def finish() -> None:
        controller = await start_scenario(
            directory / "store",
            scenario,
            pool_for(scenario),
            run_id=run_id,
            authored_input=attempt_input,
        )
        try:
            await controller.run()
        finally:
            controller.store.close()

    asyncio.run(finish())
    archive = tmp_path / "input.awere-run"
    monkeypatch.setenv("INPUT_KEY", "1a" * 32)
    key = ("--key", "INPUT_KEY")
    _json(capsys, project, "export", "run", run_id, "-o", archive, *key)
    assert _SPEC not in archive.read_bytes()
    other = tmp_path / "other"
    Experiment.create(other)
    _json(capsys, other, "import", archive, *key)
    assert main(["read", "spec", "--path", str(archive), *key]) == 0
    assert capsys.readouterr().out.encode() == _SPEC
    _json(capsys, other, "add", "spec", "recovered", "--from-run", run_id, *key)
    assert (other / ".awere/specs/recovered.json").read_bytes() == _SPEC
