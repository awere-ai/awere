"""What a journal read decodes and what it verifies (S7 7.5.1): a reader that uses few of
the records decodes only those, and every record it passes over is still verified."""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum
from fractions import Fraction
from pathlib import Path

import pytest

from awere.attempt.preparation import find_checkpoint, list_checkpoints
from awere.attempt.records import CHECKPOINT_PUBLISHED, COMMIT, RecordError
from awere.attempt.store import RunStore
from awere.base.canonical import sha256_text
from awere.base.refusal import Refused
from awere.cli.output import plain
from awere.runs import open_run
from awere.storage.core import codec
from awere.values.errors import ContractValidationError
from tests.unit.test_run_restore import _run_with_checkpoint
from tests.unit.test_sched_properties import FAMILIES


def _store(root: Path) -> str:
    scenario = FAMILIES["graph"](1)
    names = {d.name for d in scenario.spec.instances}
    return _run_with_checkpoint(root, scenario, snapshot=names, stop=True)


def _database(root: Path) -> Path:
    return root / "metadata.sqlite"


def _tamper(root: Path, assignment: str, *values: object) -> None:
    """Rewrite one `run.called` record, which no checkpoint listing uses."""
    connection = sqlite3.connect(_database(root))
    try:
        connection.execute("DROP TRIGGER journal_records_no_update")
        changed = connection.execute(
            f"""
            UPDATE journal_records SET {assignment}
            WHERE (stream_id, sequence) = (
                SELECT stream_id, sequence FROM journal_records
                WHERE record_type = 'run.called' ORDER BY sequence LIMIT 1
            )
            """,
            values,
        )
        assert changed.rowcount == 1
        connection.commit()
    finally:
        connection.close()


def test_only_keeps_the_types_named_and_count_agrees(tmp_path: Path) -> None:
    _store(tmp_path)
    with RunStore(tmp_path, read_only=True) as store:
        attempt = store.attempts()[0][0]
        everything = store.read(attempt)
        kinds = (COMMIT, CHECKPOINT_PUBLISHED)
        assert list(store.iterate(attempt, only=kinds)) == [
            item for item in everything if item[1].record_type in kinds
        ]
        start = everything[len(everything) // 2][0]
        assert store.count(attempt, COMMIT, start) == sum(
            1
            for sequence, record in everything
            if sequence >= start and record.record_type == COMMIT
        )


def test_plain_records_equal_the_frozen_ones(tmp_path: Path) -> None:
    _store(tmp_path)
    with RunStore(tmp_path, read_only=True) as store:
        attempt = store.attempts()[0][0]
        stream = store.storage.journal.list_streams()[0].stream_id
        frozen = store.storage.journal.read(stream)
        plain_records = store.read(attempt)
    assert len(frozen) == len(plain_records)
    for record, (sequence, read) in zip(frozen, plain_records, strict=True):
        assert (record.sequence, record.record_type) == (sequence, read.record_type)
        assert list(read.payload) == list(record.payload)
        assert isinstance(read.payload, dict)
        assert sha256_text(codec.canonical_bytes(read.payload)) == (
            record.payload_digest.value
        )


def test_a_listing_decodes_only_the_records_it_uses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    name = _store(tmp_path)
    connection = sqlite3.connect(_database(tmp_path))
    unused = {
        bytes(row[0])
        for row in connection.execute(
            "SELECT payload_json FROM journal_records WHERE record_type != ?",
            (CHECKPOINT_PUBLISHED,),
        )
    }
    connection.close()
    assert unused
    decoded: set[bytes] = set()
    parse = codec.require_canonical_json

    def counting(data: bytes) -> object:
        decoded.add(data)
        return parse(data)

    monkeypatch.setattr(codec, "require_canonical_json", counting)
    with RunStore(tmp_path, read_only=True) as store:
        assert find_checkpoint(store, name).published.checkpoint.name == name
        store.count(store.attempts()[0][0], COMMIT)
    assert decoded and not decoded & unused


@pytest.mark.parametrize(
    ("assignment", "values", "error"),
    [
        pytest.param(
            "payload_json = ?",
            (b'{"tampered":1}',),
            ContractValidationError,
            id="bytes",
        ),
        pytest.param(
            "payload_digest = ?",
            ("sha256:" + "0" * 64,),
            ContractValidationError,
            id="digest",
        ),
        pytest.param("record_type = ?", ("run.unknown",), RecordError, id="type"),
        pytest.param("record_version = ?", (99,), RecordError, id="version"),
    ],
)
def test_a_record_a_reader_passes_over_is_still_verified(
    tmp_path: Path,
    assignment: str,
    values: tuple[object, ...],
    error: type[Exception],
) -> None:
    name = _store(tmp_path)
    _tamper(tmp_path, assignment, *values)
    readers: tuple[Callable[[RunStore], object], ...] = (
        list_checkpoints,
        lambda store: find_checkpoint(store, name),
        lambda store: store.count(store.attempts()[0][0], COMMIT),
        lambda store: list(store.iterate(store.attempts()[0][0], only=(COMMIT,))),
    )
    with RunStore(tmp_path, read_only=True) as store:
        for reader in readers:
            with pytest.raises(error):
                reader(store)


def test_a_history_listing_refuses_a_damaged_record(tmp_path: Path) -> None:
    _store(tmp_path)
    _tamper(tmp_path, "payload_json = ?", b'{"tampered":1}')
    with open_run(tmp_path) as history, pytest.raises(Refused):
        history.checkpoints()


class _Name(StrEnum):
    ONE = "one"


@dataclass(frozen=True)
class _Value:
    number: int
    record: str = "left out"


class _Items(list[object]):
    pass


def test_plain_keeps_every_shape() -> None:
    value = {
        "scalars": [None, True, 1, 1.5, "text"],
        "name": _Name.ONE,
        "fraction": Fraction(1, 3),
        "tuple": (1, (2,)),
        "subclass": _Items([1]),
        "dataclass": _Value(1),
        1: {"nested": []},
    }
    assert plain(value) == {
        "scalars": [None, True, 1, 1.5, "text"],
        "name": "one",
        "fraction": "1/3",
        "tuple": [1, [2]],
        "subclass": [1],
        "dataclass": {"number": 1},
        "1": {"nested": []},
    }
