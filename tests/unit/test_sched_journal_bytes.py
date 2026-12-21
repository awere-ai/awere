"""Pin journal, end record and framework state bytes for scheduler vectors."""

from __future__ import annotations

import json
from pathlib import Path

from tests.support.journal_digest import run_digest
from tests.support.vectors import load_vector_cases

PINNED = Path(__file__).resolve().parents[1] / "data" / "sched-journal-digests.json"


def digests() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    for n in range(1, 13):
        name = f"scheduling-1-v{n}.json"
        for case in load_vector_cases(name):
            spec = case.input
            if spec["kind"] != "run":
                continue
            assert "routes" not in json.dumps(spec["lock"])
            seeds = [None] if "schedule" in spec else [None, 0, 1, 2]
            found[f"{name}:{case.name}"] = [run_digest(spec, seed) for seed in seeds]
    return found


def test_journal_digests_of_runs_without_routes() -> None:
    assert digests() == json.loads(PINNED.read_text(encoding="utf-8"))
