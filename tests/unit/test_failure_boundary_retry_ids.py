"""A failure-boundary exclusion names a call by its base id or a retry's id (S7B 7B.4)."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from tests.support.fold_vectors import fold_case

VECTORS = Path(__file__).resolve().parents[2] / "spec" / "vectors" / "fold-1-2.json"


def _case() -> dict[str, Any]:
    cases = json.loads(VECTORS.read_text(encoding="utf-8"))["cases"]
    return next(case for case in cases if case["name"] == "stop-with-open-calls")


def test_a_stop_excluding_a_retry_id_leaves_out_the_original_call() -> None:
    case = _case()
    changed = copy.deepcopy(case["input"])
    stopped = next(r for r in changed["records"] if r["record_type"] == "run.stopped")
    (base,) = stopped["payload"]["excluded"]
    stopped["payload"]["excluded"] = [base + "/retry-1"]
    assert fold_case(changed) == case["expected"] == fold_case(case["input"])
