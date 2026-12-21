"""Write the verifier's semantic mutations as files, for the runtime to read.

Run as a program with the verifier's source and tests on the path, never imported by
the runtime's tests: ``python tests/support/verifier_mutations.py OUT`` with
``PYTHONPATH=packages/awere-verify/src:packages/awere-verify/tests``. It imports only
the verifier and its test helpers (`mutate`, `test_mutations`), and prints one JSON
document: `[{check, mutation, path, sources}]`, one entry for each candidate mutation
from `test_mutations.CANDIDATES`, each written to OUT.

``python tests/support/verifier_mutations.py after-end EXPORT OUT VERSION KEYS``
writes to OUT the export with the keys KEYS (a JSON list) left out of the last
attempt's `run.ended.after_end` and VERSION as its `framework_version` (S7B 7B.4).
"""

import json
import sys
from pathlib import Path
from typing import Any


def main(out: Path) -> int:
    import importlib

    # The verifier's test helpers, on the path this program is run with.
    test_mutations = importlib.import_module("test_mutations")
    run_class = importlib.import_module("mutate").Run

    out.mkdir(parents=True, exist_ok=True)
    written: list[dict[str, Any]] = []
    for check, candidates in sorted(test_mutations.CANDIDATES.items()):
        for index, (base, mutation, options) in enumerate(candidates):
            options = dict(options)
            sources = [str(path) for path in options.pop("sources", ())]
            run = mutation(run_class(base))
            if options.pop("rebuild", True):
                run = run.rebuild(**options)
            path = out / f"{check}-{index}.awere-run"
            run.write(path)
            written.append(
                {
                    "check": check,
                    "mutation": mutation.__name__,
                    "path": str(path),
                    "sources": sources,
                }
            )
    print(json.dumps(written))
    return 0


def after_end(export: Path, out: Path, version: str, keys: list[Any]) -> int:
    import importlib

    run = importlib.import_module("mutate").Run(export)
    n = max(
        int(name[len("run/journals/") : -len(".jsonl")])
        for name in run.members
        if name.startswith("run/journals/")
    )
    rows = run.journal(n)
    for row in rows:
        if row["record_type"] == "run.attempt_started":
            row["payload"]["framework_version"] = version
        if row["record_type"] == "run.ended":
            stored = row["payload"]["after_end"]
            assert all(key in stored for key in keys), (stored, keys)
            row["payload"]["after_end"] = [x for x in stored if x not in keys]
    # Keep both observations consistent to isolate the folded consequence.
    meta = run.metadata()
    for entry in meta:
        payload = entry["payload"]
        if n == 1 and entry["kind"] == "run":
            payload["framework_version"] = version
        if entry["kind"] == "attempt" and payload["number"] == n:
            payload["end"] = next(
                row["payload"] for row in rows if row["record_type"] == "run.ended"
            )
    run.set_metadata(meta)
    run.set_journal(rows, n)
    run.rebuild().write(out)
    return 0


if __name__ == "__main__":
    if sys.argv[1] == "after-end":
        sys.exit(
            after_end(
                Path(sys.argv[2]),
                Path(sys.argv[3]),
                sys.argv[4],
                json.loads(sys.argv[5]),
            )
        )
    sys.exit(main(Path(sys.argv[1])))
