"""The result of a run replays its journal only when the trajectory is read (S7 7.5.1),
and the counts of its trajectory come from a replay that holds none of it."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.attempt.history import run_trajectory
from awere.attempt.records import RecordError
from awere.attempt.store import RunStore
from awere.attempt.trajectory_stream import count_trajectory, stream_trajectory
from awere.base.canonical import sha256_text
from awere.base.experiment_layout import STORE
from awere.localrun import run as local
from awere.runs import open_run
from awere.values.common import FrozenMap, Sha256Digest
from awere.values.errors import ContractValidationError
from awere.values.storage import JournalRecord, JournalStreamId
from tests.support.run_runs import scheduler_harness
from tests.unit.test_run_restore import _restore, _run_with_checkpoint
from tests.unit.test_sched_properties import FAMILIES

POOL = SimpleNamespace(failures={}, logs={})

pytestmark = pytest.mark.usefixtures(scheduler_harness.__name__)


def _result(root: Path, state: str = "stopped") -> local.RunResult:
    return local.result_of(root, cast(Any, None), (), state, cast(Any, POOL))


def _ended(root: Path, family: str, seed: int, *, stop: bool) -> str:
    scenario = FAMILIES[family](seed)
    names = {d.name for d in scenario.spec.instances}
    snapshot = names | {f"template-{t.id}" for t in scenario.spec.dynamic_instances}
    return _run_with_checkpoint(root / STORE, scenario, snapshot=snapshot, stop=stop)


@pytest.fixture
def replays(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """What the result replays, by the function that does it."""
    found: list[str] = []
    replay, count = local.run_trajectory, local.count_trajectory

    def replayed(source: Any) -> Any:
        found.append("trajectory")
        return replay(source)

    def counted(source: Any, parts: Any) -> Any:
        found.append("counts")
        return count(source, parts)

    monkeypatch.setattr(local, "run_trajectory", replayed)
    monkeypatch.setattr(local, "count_trajectory", counted)
    return found


def test_a_result_replays_nothing_until_its_trajectory_is_read(
    tmp_path: Path, replays: list[str]
) -> None:
    _ended(tmp_path, "graph", 1, stop=True)
    result = _result(tmp_path)
    assert result.end is not None and result.evidence is not None
    assert replays == []
    first = result.trajectory
    assert replays == ["trajectory"]
    assert result.trajectory is first and replays == ["trajectory"]
    assert result.counts() == (len(first.batches), len(first.outputs))
    assert replays == ["trajectory"]


def test_counts_do_not_hold_the_trajectory(tmp_path: Path, replays: list[str]) -> None:
    _ended(tmp_path, "graph", 2, stop=True)
    result = _result(tmp_path)
    batches, outputs = result.counts()
    assert replays == ["counts"] and batches
    assert not result.stored.loaded
    assert (batches, outputs) == (
        len(result.trajectory.batches),
        len(result.trajectory.outputs),
    )


@pytest.mark.parametrize("family", sorted(FAMILIES))
@pytest.mark.parametrize("stop", [True, False])
def test_the_end_and_the_counts_are_those_of_the_replay(
    family: str, stop: bool, tmp_path: Path
) -> None:
    for seed in range(3):
        root = tmp_path / f"{seed}"
        _ended(root, family, seed, stop=stop)
        result = _result(root)
        trajectory = result.trajectory
        assert result.end == trajectory.end
        assert result.counts() == (len(trajectory.batches), len(trajectory.outputs))
        with open_run(root) as opened:
            assert opened.end() == result.end


@pytest.mark.parametrize("family", sorted(FAMILIES))
def test_counting_a_restored_run_agrees_with_its_trajectory(
    family: str, tmp_path: Path
) -> None:
    for seed in range(3):
        scenario = FAMILIES[family](seed)
        names = {d.name for d in scenario.spec.instances}
        snapshot = names | {f"template-{t.id}" for t in scenario.spec.dynamic_instances}
        root = tmp_path / f"{seed}"
        name = _run_with_checkpoint(
            root / STORE, scenario, snapshot=snapshot, stop=True
        )
        _restore(root / STORE, scenario, name, snapshot=snapshot)
        with RunStore(root / STORE, read_only=True) as store:
            assert len(store.attempts()) == 2
            counts, end = count_trajectory(store, ("batches", "outputs"))
            whole = run_trajectory(store)
            assert end == whole.end
            assert counts == {
                "batches": len(whole.batches),
                "outputs": len(whole.outputs),
            }
            for part in ("batches", "outputs"):
                streamed, _ = stream_trajectory(store, part)
                assert sum(1 for _ in streamed) == counts[part]


def test_a_result_keeps_the_run_it_saw_when_the_run_goes_on(tmp_path: Path) -> None:
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    name = _run_with_checkpoint(tmp_path / STORE, scenario, snapshot=names, stop=True)
    result = _result(tmp_path)
    expected = (result.end, result.counts())
    _restore(tmp_path / STORE, scenario, name, snapshot=names)
    with RunStore(tmp_path / STORE, read_only=True) as store:
        assert len(store.attempts()) == 2
        later = run_trajectory(store)
    assert result.trajectory.to_json() != later.to_json()
    assert (result.end, result.counts()) == expected
    assert (len(result.trajectory.batches), len(result.trajectory.outputs)) == (
        expected[1]
    )


def test_a_replay_failure_comes_with_the_first_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ended(tmp_path, "graph", 1, stop=True)

    def failing(source: Any) -> Any:
        raise RecordError("a record does not match the fold")

    monkeypatch.setattr(local, "run_trajectory", failing)
    result = _result(tmp_path)
    with pytest.raises(RecordError):
        result.trajectory  # noqa: B018
    with pytest.raises(RecordError):
        result.trajectory  # noqa: B018


def test_the_end_record_is_read_in_the_schedule_layer() -> None:
    from awere.runs import trajectory
    from awere.schedule import records

    assert trajectory.end_from_document is records.end_from_document
    assert trajectory.position_of is records.position_of


# JournalStore.read ---------------------------------------------------------------


def _records(root: Path) -> tuple[JournalRecord, ...]:
    with RunStore(root / STORE, read_only=True) as store:
        found: list[JournalRecord] = []
        for summary in store.storage.journal.list_streams():
            found += store.storage.journal.read(summary.stream_id)
        return tuple(found)


def test_read_does_not_digest_the_frozen_payload_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _ended(tmp_path, "graph", 1, stop=True)
    from awere.values import storage

    expected = _records(tmp_path)
    digests = 0
    digest = storage.digest_journal_payload

    def counting(payload: FrozenMap) -> Sha256Digest:
        nonlocal digests
        digests += 1
        return digest(payload)

    monkeypatch.setattr(storage, "digest_journal_payload", counting)
    found = _records(tmp_path)
    assert digests == 0
    assert found == expected
    for record in found:
        # The constructor, which does digest, accepts every record that was read.
        assert JournalRecord(*(getattr(record, f) for f in _FIELDS)) == record
    assert digests == len(found)


_FIELDS = (
    "stream_id",
    "sequence",
    "record_type",
    "payload",
    "payload_digest",
    "created_at_unix_ns",
    "record_version",
)


@pytest.mark.parametrize(
    ("assignment", "values"),
    [
        pytest.param("payload_json = ?", (b'{"tampered":1}',), id="bytes"),
        pytest.param("payload_digest = ?", ("sha256:" + "0" * 64,), id="digest"),
    ],
)
def test_read_refuses_bytes_that_differ_from_their_digest(
    tmp_path: Path, assignment: str, values: tuple[object, ...]
) -> None:
    _ended(tmp_path, "graph", 1, stop=True)
    connection = sqlite3.connect(tmp_path / STORE / "metadata.sqlite")
    connection.execute("DROP TRIGGER journal_records_no_update")
    connection.execute(
        f"UPDATE journal_records SET {assignment} WHERE sequence = 2", values
    )
    connection.commit()
    connection.close()
    with pytest.raises(ContractValidationError):
        _records(tmp_path)


def test_read_refuses_canonical_bytes_under_another_digest(tmp_path: Path) -> None:
    """Canonical bytes whose digest is another record's are damage, not a record."""
    _ended(tmp_path, "graph", 1, stop=True)
    other = sha256_text(b'{"other":1}')
    connection = sqlite3.connect(tmp_path / STORE / "metadata.sqlite")
    connection.execute("DROP TRIGGER journal_records_no_update")
    connection.execute(
        "UPDATE journal_records SET payload_digest = ? WHERE sequence = 3", (other,)
    )
    connection.commit()
    connection.close()
    with pytest.raises(ContractValidationError):
        _records(tmp_path)


def test_a_stored_record_is_still_validated_in_its_fields() -> None:
    payload = FrozenMap({"a": 1})
    digest = Sha256Digest(sha256_text(b'{"a":1}'))
    stream = JournalStreamId("s")
    record = JournalRecord.from_stored(stream, 1, "run.x", payload, digest, 5, 1)
    assert record == JournalRecord(stream, 1, "run.x", payload, digest, 5, 1)
    for bad in (
        (0, "run.x", payload, digest, 5, 1),
        (1, "", payload, digest, 5, 1),
        (1, "run.x", payload, digest, -1, 1),
        (1, "run.x", payload, digest, 5, 0),
        (1, "run.x", {"a": 1}, digest, 5, 1),
    ):
        with pytest.raises(ContractValidationError):
            JournalRecord.from_stored(stream, *cast(Any, bad))
