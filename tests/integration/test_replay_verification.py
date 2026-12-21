"""Replay checks across stored journal, payload digests, chain and public readers."""

from __future__ import annotations

import json
import shutil
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import cast

import pytest

from awere import runs
from awere.attempt.records import COMMIT, NETWORK, Record
from awere.attempt.store import RunStore, cited_object_doc, stream_of
from awere.base.canonical import JsonValue, canonical_bytes
from awere.base.experiment_layout import STORE
from awere.base.refusal import Refused
from awere.cli.entry import main
from awere.storage.repositories.history_index import (
    chain_link,
    chain_start,
    chain_step,
    indexed_cut,
)
from awere.values.common import Sha256Digest
from tests.support.replay_vectors import VectorSource
from tests.support.run_fakes import fake_lock
from tests.support.schedule_harness import spec_from_json
from tests.support.vectors import load_vector_cases

pytestmark = pytest.mark.integration


def assert_altered_store_refused(
    root: Path, copied: Path, expected: int, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["read", "trajectory", "--path", str(root), "--jsonl"]) == 0
    capsys.readouterr()
    shutil.copytree(root, copied)
    store = copied / STORE
    with sqlite3.connect(store / "metadata.sqlite") as connection:
        row = connection.execute(
            "SELECT stream_id, sequence, payload_json FROM journal_records "
            "WHERE record_type = ? ORDER BY sequence",
            (COMMIT,),
        ).fetchall()
        stream, sequence, payload = next(
            (stream, sequence, json.loads(payload))
            for stream, sequence, payload in row
            if json.loads(payload)["charge"] is not None
        )
        execution = payload["execution"]
        assert payload["charge"] == expected
        payload["charge"] += 1
        encoded = canonical_bytes(payload)
        connection.execute("DROP TRIGGER journal_records_no_update")
        connection.execute("DROP TRIGGER journal_integrity_no_update")
        connection.execute(
            "UPDATE journal_records SET payload_json = ?, payload_digest = ? "
            "WHERE stream_id = ? AND sequence = ?",
            (encoded, Sha256Digest.from_bytes(encoded).value, stream, sequence),
        )
        chain = chain_start(stream)
        for number, kind, version, digest in connection.execute(
            "SELECT sequence, record_type, record_version, payload_digest "
            "FROM journal_records WHERE stream_id = ? ORDER BY sequence",
            (stream,),
        ).fetchall():
            chain = chain_link(chain.value, stream, number, kind, version, digest)
            connection.execute(
                "UPDATE journal_integrity SET chain_digest = ? "
                "WHERE stream_id = ? AND sequence = ?",
                (chain.value, stream, number),
            )
    # Payload digests and chain links are valid: the refusal must be semantic.
    with RunStore(store, read_only=True) as opened:
        stream_id = stream_of(opened.attempts()[0][0])
        rebuilt = chain_start(stream_id.value)
        for record in opened.storage.journal.read(stream_id):
            rebuilt = chain_step(rebuilt.value, record)
            assert indexed_cut(opened.storage, stream_id, record.sequence) == rebuilt
    with runs.open_run(copied) as history:
        with pytest.raises(Refused) as raised:
            history.trajectory()
        assert raised.value.refusal.code == "history_unreadable"
        assert execution in str(raised.value)
        assert f"recorded charge {expected + 1}, recomputed charge {expected}" in str(
            raised.value
        )
    assert main(["read", "trajectory", "--path", str(copied), "--jsonl"]) != 0
    captured = capsys.readouterr()
    assert "history_unreadable" in captured.err + captured.out


@pytest.mark.parametrize(
    "name", ["declared-two-settlements", "measured-recorded-r-and-live"]
)
def test_stored_replay_refuses_an_altered_charge(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], name: str
) -> None:
    case = next(
        case for case in load_vector_cases("fold-1-5.json") if case.name == name
    )
    source = VectorSource(case.input)
    root = tmp_path / "original"
    duration_source: JsonValue = (
        {"kind": "declared", "duration": "1/3"}
        if name == "declared-two-settlements"
        else {"kind": "measured"}
    )
    lock = replace(
        fake_lock(
            spec_from_json(source.lock),
            network={
                "routes": {
                    "route.test": {"target": "real", "duration_source": duration_source}
                }
            },
        ),
        timebase=10,
    )
    # The fold vector gives the settlements used in the arithmetic. Supply the
    # dispatch intents needed when replaying them as a complete stored journal.
    records: list[Record] = []
    for record in source.records:
        payload = record.payload
        if record.record_type == NETWORK and payload["source_mode"] == "live":
            records.append(
                Record(
                    NETWORK,
                    {
                        **{
                            key: value
                            for key, value in payload.items()
                            if key != "recording_entry"
                        },
                        "phase": "intent",
                        "charge": None,
                        "response": None,
                        "outcome": None,
                        "resolved": None,
                        "wall": [cast(list[int], payload["wall"])[0], None],
                    },
                )
            )
        records.append(record)
    with RunStore(root / STORE) as store:
        reference = store.create_run("vector", lock.to_document())
        attempt = {
            **source.attempt,
            "lock": cited_object_doc(reference),
            "start": {"kind": "fresh"},
            "state": "completed",
        }
        attempt_id = store.new_attempt(attempt)
        store.append(attempt_id, records)
    expected = next(
        record.payload["charge"]
        for record in source.records
        if record.record_type == COMMIT
    )
    assert isinstance(expected, int)
    assert_altered_store_refused(root, tmp_path / "altered", expected, capsys)


@pytest.mark.parametrize("stream", [False, True])
def test_restored_fold_inherits_last_calls_from_its_selected_checkpoint(
    monkeypatch, stream
):
    from awere.attempt.fold import Fold

    path = (
        Path(__file__).parents[2]
        / "spec/vectors/exports/run-export-turn-based-restored.awere-run"
    )
    apply = Fold.apply
    publications = {}
    starts = []

    def observe(fold, record, **kwargs):
        if record.record_type == "run.checkpoint_published":
            publications[record.payload["content_digest"]] = {
                name: fold.scheduler._component(name).last_call
                for name in fold.scheduler.components
            }
        if record.record_type == "run.attempt_started":
            start = record.payload["start"]
            if start["kind"] == "restored":
                starts.append(
                    {
                        name: fold.scheduler._component(name).last_call
                        for name in fold.scheduler.components
                    }
                )
                assert starts[-1] == publications[start["content_digest"]]
        return apply(fold, record, **kwargs)

    monkeypatch.setattr(Fold, "apply", observe)
    with runs.open_run(path) as history:
        if stream:
            list(history.iter_trajectory("outputs"))
        else:
            history.trajectory()
    assert len(starts) == 1


@pytest.fixture
def restored_derived_exports(tmp_path):
    import asyncio

    from awere.attempt.lockspec import scheduler_spec
    from awere.attempt.preparation import derive_run, list_checkpoints, restore_run
    from awere.export.construction import create_run_export
    from tests.support.run_fakes import fake_planner, fake_policy
    from tests.support.run_runs import pool_for, start_scenario
    from tests.unit.test_sched_properties import FAMILIES

    scenario = FAMILIES["graph"](2)
    scenario = replace(
        scenario,
        spec=scheduler_spec(fake_lock(replace(scenario.spec, checkpoints=(3,)))),
    )
    names = {row.name for row in scenario.spec.instances}
    source, derived = tmp_path / "R", tmp_path / "D"

    def planner():
        return fake_planner(
            scenario.spec,
            fake_policy(scenario.spec, snapshot=names),
            pool_for(scenario),
        )

    async def prepare():
        fresh = await start_scenario(
            source, scenario, pool_for(scenario), snapshot=names
        )
        with fresh.store:
            assert await fresh.run() == "succeeded"
            checkpoint = list_checkpoints(fresh.store)[0].published.checkpoint.name
        first = await derive_run(source, checkpoint, derived, "D", planner())
        with first.store:
            assert await first.run() == "succeeded"
        second = await restore_run(derived, "start", planner())
        with second.store:
            assert await second.run() == "succeeded"

    asyncio.run(prepare())
    source_export, derived_export = tmp_path / "R.awere-run", tmp_path / "D.awere-run"
    create_run_export(source, source_export)
    create_run_export(derived, derived_export)
    return source_export, derived_export


@pytest.mark.parametrize("stream", [False, True])
def test_restore_from_derived_start_inherits_source_last_calls(
    restored_derived_exports, monkeypatch, stream
):
    from awere.attempt.fold import Fold

    source, derived = restored_derived_exports
    starts = {}
    apply = Fold.apply

    def observe(fold, record, **kwargs):
        if record.record_type == "run.attempt_started":
            kind = record.payload["start"]["kind"]
            starts[kind] = fold.scheduler.last_calls()
        return apply(fold, record, **kwargs)

    monkeypatch.setattr(Fold, "apply", observe)
    with runs.open_run(derived) as history:

        def locate(*_):
            return [source]

        if stream:
            history.trajectory_digest(lineage=True, locate=locate)
        else:
            history.lineage_trajectory(locate=locate)
    assert any(value is not None for value in starts["derived"].values())
    assert starts["restored"] == starts["derived"]


def test_independent_replay_inherits_last_calls_at_restored_derived_start(
    restored_derived_exports, monkeypatch
):
    verifier = Path(__file__).parents[2] / "packages/awere-verify/src"
    monkeypatch.syspath_prepend(str(verifier))

    from awere_verify import replay, report

    source, derived = restored_derived_exports
    calls = []
    actual = replay.Fold

    def fold(spec, full, state, last_call):
        if last_call is not None or len(calls):
            calls.append(last_call)
        return actual(spec, full, state, last_call)

    monkeypatch.setattr(replay, "Fold", fold)
    result = report.verify(derived, sources=(source,))
    assert result["verdict"] == "valid", result
    assert len(calls) == 2 and any(value is not None for value in calls[0].values())
    assert calls[1] == calls[0]
