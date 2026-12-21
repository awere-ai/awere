"""Every read interface of a working store, run once, for the read-only guarantee (S7 7.4.1).

`python -m tests.support.store_reading STORE SCRATCH [--fold]` reads the store through
`awere.runs` (`inspect`, `open_run` and its iterators, `export` of a run export and of a
checkpoint file) and the storage audit, checks what it reads is a
gap-free committed prefix, writes its exports under SCRATCH (outside the store), and
prints a JSON summary of what it saw. The test runs `awere read summary` as a command.
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from typing import Any

from awere import runs as runs
from awere.storage.inspection import inspect_storage


def read_all(store: Path, scratch: Path, *, fold: bool = False, tag: str = "0") -> dict:
    """Read `store` through every read interface; return the counts that were seen."""
    seen: dict[str, Any] = {}
    summary = runs.inspect(store)
    seen["state"] = summary.state
    with runs.open_run(store) as history:
        records: dict[str, int] = {}
        for attempt in history.attempts():
            sequences = [sequence for sequence, _ in history.iter_records(attempt)]
            assert sequences == list(range(1, len(sequences) + 1)), "gap in a journal"
            assert len(history.records(attempt)) >= len(sequences)
            records[attempt.id] = len(sequences)
        seen["records"] = records
        checkpoints = history.checkpoints()
        seen["checkpoints"] = len(checkpoints)
        seen["evidence"] = len(list(history.iter_evidence()))
        if fold:
            history.trajectory()
            seen["batches"] = len(list(history.iter_trajectory("batches")))
            history.end()
            if checkpoints:
                history.checkpoint(checkpoints[0].name)
    report = inspect_storage(store)
    seen["audited"] = sum(int(str(j["record_count"])) for j in report.journals)
    runs.export(store, scratch / f"archive-{tag}.awere-run")
    if checkpoints:
        runs.export(
            store,
            scratch / f"checkpoint-{tag}.awere-run",
            checkpoint=checkpoints[0].name,
        )
    return seen


def main(argv: list[str]) -> int:
    store, scratch = Path(argv[0]), Path(argv[1])
    rounds = int(argv[argv.index("--rounds") + 1]) if "--rounds" in argv else 1
    for number in range(rounds):
        tag = f"{os.getpid()}-{number}"
        print(json.dumps(read_all(store, scratch, fold="--fold" in argv, tag=tag)))
        sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
