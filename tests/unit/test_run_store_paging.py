"""`RunStore.iterate` reads the journal in pages: the same records, bounded memory."""

from __future__ import annotations

from pathlib import Path

import pytest

from awere.attempt import store as run_store
from awere.attempt.store import RunStore, stream_of
from awere.base.experiment_layout import STORE
from tests.support.run_fixture import paged_run


@pytest.mark.parametrize("page", [1, 7, 2_000])
def test_a_paged_read_yields_the_records_of_one_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, page: int
) -> None:
    paged_run(tmp_path / "run", records=40)
    monkeypatch.setattr(run_store, "JOURNAL_PAGE", page)
    with RunStore(tmp_path / "run" / STORE, read_only=True) as store:
        ((attempt, _),) = store.attempts()[-1:]
        whole = store.storage.journal.read(stream_of(attempt))
        paged = list(store.iterate(attempt))
        assert [n for n, _ in paged] == [r.sequence for r in whole]
        assert [r.record_type for _, r in paged] == [r.record_type for r in whole]
        assert len(paged) > 40
        # From the middle, and past the end.
        tail = list(store.iterate(attempt, 13))
        assert [n for n, _ in tail] == [r.sequence for r in whole][12:]
        assert list(store.iterate(attempt, len(whole) + 1)) == []
