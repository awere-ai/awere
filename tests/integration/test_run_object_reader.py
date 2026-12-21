"""`RunHistory.object` and `CheckpointView.object` read one object by its reference."""

from __future__ import annotations

import hashlib
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest

from awere import runs as runs
from awere.base.refusal import Refused
from awere.base.schema import ObjectReference
from awere.schedule.model import object_references
from awere.values.recording import WeakerSettingWarning
from tests.support.run_fixture import KEY, real_run
from tests.support.store_rows import replace_row


def _digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


def _blobs(history: runs.RunHistory) -> list[dict[str, Any]]:
    return [
        dict(cast(Mapping[str, Any], item.to_json()))
        for output in history.trajectory().outputs
        for item in object_references(output.value, output.object_pointers)
    ]


def _check(history: runs.RunHistory) -> None:
    refs = _blobs(history)
    assert refs
    for ref in refs:
        data = history.object(ref)
        assert len(data) == ref["size"] == 200_000 and _digest(data) == ref["digest"]
        same = history.object(
            ObjectReference(ref["digest"], ref["size"], ref["media_type"])
        )
        assert same == data
    with pytest.raises(Refused) as absent:
        history.object({"digest": _digest(b"nothing"), "size": 7})
    assert absent.value.refusal.code == "object_unknown"
    with pytest.raises(Refused) as malformed:
        history.object({"digest": 3})
    assert malformed.value.refusal.code == "object_reference_invalid"


def test_an_object_is_read_from_a_store_an_archive_and_an_encrypted_archive(
    tmp_path: Path,
) -> None:
    fixture = real_run(tmp_path / "run", "run", protect_data=True)
    plain, sealed = tmp_path / "plain.awere-run", tmp_path / "sealed.awere-run"
    with pytest.warns(WeakerSettingWarning, match="protected data, unprotected export"):
        runs.export(fixture.store, plain, allow_unencrypted=True)
    runs.export(fixture.store, sealed, key=KEY)
    with runs.open_run(fixture.root) as history:
        _check(history)
        expected = [history.object(ref) for ref in _blobs(history)]
        info = next(c for c in history.checkpoints())
        view = history.checkpoint(info.name)
        assert [view.object(ref) for ref in _blobs(history)] == expected
        with pytest.raises(Refused):
            view.object({"digest": _digest(b"nothing"), "size": 7})
    with runs.open_run(plain) as history:
        _check(history)
        assert [history.object(ref) for ref in _blobs(history)] == expected
    with runs.open_run(sealed, key=KEY) as history:
        _check(history)
        assert [history.object(ref) for ref in _blobs(history)] == expected


def test_a_corrupted_object_is_refused(tmp_path: Path) -> None:
    fixture = real_run(tmp_path / "run", "run")
    with runs.open_run(fixture.root) as history:
        ref = _blobs(history)[0]
    replace_row(fixture.store, ref["digest"], b"x" * ref["size"])
    with runs.open_run(fixture.root) as history:
        with pytest.raises(Refused) as refused:
            history.object(ref)
        assert refused.value.refusal.code == "object_unknown"
