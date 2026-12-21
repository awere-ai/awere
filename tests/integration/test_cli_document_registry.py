"""Exercise each S11 document through a CLI command and its SDK reader."""

from __future__ import annotations

import json
from collections import defaultdict
from pathlib import Path
from typing import Any

import pytest
from awere_sdk._authoring import framework
from awere_sdk._refusal import Refused as AuthoringRefused
from awere_sdk._runs import _process

from awere.attempt.records import NETWORK, Record
from awere.attempt.store import RunStore
from awere.base.canonical import canonical_bytes
from awere.experiment import named, operations
from awere.experiment.directory import Experiment
from awere.image.store import store_path
from tests.integration.test_cli import call
from tests.integration.test_experiment_layout import (
    authored_spec as authored_spec,
)
from tests.integration.test_experiment_layout import (
    begin_start_fake,
)
from tests.support.builtin_schemas import s11_cli_schema
from tests.support.cli_documents import check, versions
from tests.support.releases import write_release
from tests.support.run_fixture import grow, paged_run
from tests.support.schema_packages import schema
from tests.unit.test_network_recovery import settled


def test_s11_registry_documents_are_emitted_and_read_by_the_sdk(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    authored_spec: Path,
) -> None:
    registry = versions()
    assert s11_cli_schema().name == "cli-1.0.json"
    assert set(registry.values()) == {1}

    documents: dict[str, list[dict[str, Any]]] = defaultdict(list)

    def invoke(*args: str | Path, mode: str = "--json", status: int = 0):
        result = call(*args, mode)
        assert result.status == status, (args, result.out, result.err)
        for line in result.err.splitlines():
            if line.startswith("{"):
                document = json.loads(line)
                check(document)
                documents[document["format"]].append(document)
        found = result.lines
        assert found, args
        for document in found:
            documents[document["format"]].append(document)
        return found[-1]

    project = tmp_path / "project"
    invoke("init", project)
    scope = ("-e", project)
    for collection in ("runs", "schemas", "data", "components"):
        invoke("list", collection, *scope)
    invoke("gc", *scope)
    invoke("gc", "--reconcile-journal", *scope)
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("input")
    invoke("install", data, "--data", "--name", "sample", *scope)
    invoke("remove", "data", "sample", *scope)
    invoke("install", authored_spec.parent / "schemas", *scope)
    invoke("run", "--plan", authored_spec, *scope)

    spec = tmp_path / "saved.json"
    spec.write_text(
        json.dumps(
            {
                "format": "awere.run-spec",
                "version": 1,
                "components": {},
                "instances": {},
                "options": {"isolation": "debug"},
            }
        )
    )
    invoke("add", "spec", "baseline", spec, *scope)
    spec.write_text(spec.read_text() + "\n")
    invoke("add", "spec", "baseline", spec, *scope)
    experiment_file = tmp_path / "metadata.awere-exp"
    invoke("export", "experiment", "--complete", "-o", experiment_file, *scope)
    invoke("init", tmp_path / "loaded-metadata", "--from", experiment_file)

    release = write_release(
        tmp_path / "release-source", "test.current", [schema("test.current.value")]
    )
    invoke("release", "pack", release, "-o", tmp_path / "release")
    invoke("release", "check", tmp_path / "release")
    invoke("install", tmp_path / "release", *scope)
    invoke("show", "schema", "test.current.value@1.0", *scope)
    component = tmp_path / "dev"
    created = invoke("component", "init", component, "--release-name", "test.dev")
    invoke("component", "pack", component, "-o", tmp_path / "packed-component")
    invoke("schema", "check", created["schemas"])
    value = tmp_path / "value.json"
    value.write_text('"sample"')
    invoke("schema", "validate", created["schemas"], "test.dev.value", "1.0", value)
    invoke("component", "check", "--list")
    invoke("protocol", "check", "--list")
    # The suite's report formatter is exercised independently of a protocol host.
    from awere import protocol_conformance
    from awere.protocol_conformance.runner import ProtocolReport

    monkeypatch.setattr(
        protocol_conformance, "run_suite", lambda *a, **k: ProtocolReport(("fixture",))
    )
    invoke("protocol", "check", "--command", "fixture", "--bundle", component)
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    assert store_path() == tmp_path / "images"
    invoke("list", "images")

    monkeypatch.setattr(operations, "begin_start", begin_start_fake)
    invoke("run", authored_spec, "--name", "one", *scope, mode="--jsonl")
    invoke("run", authored_spec, "--name", "two", *scope)
    invoke("read", "summary", "missing", *scope, status=2)

    experiment = Experiment(project)
    run_id, run_dir = experiment.new_run_directory("recorded")

    def observe(store: RunStore, attempt: str, instance: str, execution: str) -> None:
        grow(store, attempt, instance, execution, evidence=1)
        store.append(
            attempt,
            [
                Record(
                    NETWORK,
                    settled(
                        1,
                        None,
                        source=instance,
                        t=None,
                        charge=None,
                        route=None,
                        response=None,
                        outcome="denied",
                        code="no_route",
                        recording_entry=None,
                    ),
                )
            ],
        )

    fixture = paged_run(run_dir, run_id, checkpoints=1, first_call=observe)
    with RunStore(fixture.store) as store:
        ((attempt, _),) = store.attempts()
        captured = named.capture("run_spec", spec.name, spec.read_bytes())
        store.update_attempt(attempt, {"input": captured.document()})
        stored = store.put_json({"sample": "value"}, "application/json")
    view = run_dir / "views" / "attempt-1" / "c0.jsonl"
    view.parent.mkdir(parents=True)
    view.write_bytes(
        canonical_bytes(
            {
                "format": "frame",
                "version": 1,
                "commit": 1,
                "position": [0, 0],
                "sequence": 1,
                "sync": True,
                "data": {"sample": "value"},
            }
        )
        + b"\n"
    )
    for kind in ("spec", "summary", "progress", "lineage"):
        invoke("read", kind, run_id, *scope)
    (checkpoint,) = invoke("read", "checkpoints", run_id, *scope)["checkpoints"]
    invoke("read", "checkpoints", run_id, checkpoint["name"], *scope)
    invoke("read", "trajectory", run_id, "--digest", *scope, mode="--jsonl")
    for kind in ("trajectory", "records", "evidence", "network", "views"):
        invoke("read", kind, run_id, *scope, mode="--jsonl")
    invoke("read", "progress", run_id, "--follow", *scope, mode="--jsonl")
    invoke(
        "read", "object", run_id, str(stored.digest), "-o", tmp_path / "object", *scope
    )

    output = tmp_path / "archived.awere-run"
    invoke("export", "run", "one", "-o", output, *scope)
    recipient = tmp_path / "recipient"
    invoke("init", recipient)
    invoke("import", output, "-e", recipient)

    assert documents.keys() == registry.keys()
    assert {
        "awere.cli.init",
        "awere.cli.install",
        "awere.cli.export",
        "awere.cli.plan",
        "awere.cli.gc",
    } <= _process.DOCUMENTS.keys()
    command = ["awere", "--json"]
    for format_id, version in _process.DOCUMENTS.items():
        assert version == registry[format_id]
        for document in documents[format_id]:
            if format_id == "awere.cli.refusal":
                with pytest.raises(_process.Refused):
                    _process.decode(json.dumps(document), format_id, command, 2)
            else:
                decoded = _process.decode(json.dumps(document), format_id, command, 0)
                assert decoded is not None
        for wrong in (version - 1, version + 1):
            stale = {**documents[format_id][0], "version": wrong}
            with pytest.raises(_process.AwereError) as error:
                _process.decode(json.dumps(stale), format_id, command, 0)
            assert error.value.code == "version_unsupported"
            assert f"version {wrong} of {format_id}" in str(error.value)
    for format_id, version in framework.DOCUMENTS.items():
        assert version == registry[format_id]
        for document in documents[format_id]:
            framework.check_document(document, "registry test")
        for wrong in (version - 1, version + 1):
            with pytest.raises(AuthoringRefused) as error:
                framework.check_document(
                    {**documents[format_id][0], "version": wrong}, "registry test"
                )
            assert error.value.refusal.code == "version_unsupported"
