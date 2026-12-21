"""Regenerate the expected locks of ``spec/vectors/lock-1-resolution.json``.

Run ``python -m tests.support.lock_vectors``. The inputs of every case stay as
written; for a case that plans, the expected lock, its digest and its scheduling
spec (``awere.schedule-spec``, the function of the lock of S7B 7B.8) are recomputed
with the reference planner. Refusals and notices are checked, not rewritten.
"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from awere.attempt.recordings import RecordingObjects, lock_recordings
from awere.attempt.specdoc import spec_document
from awere.base.canonical import JsonValue, canonical_bytes
from awere.localrun.plan import scheduler_spec
from awere.lock.planning import PlanResult, plan
from awere.lock.runspec import RunSpec
from tests.support.lock_fixtures import SPEC_SUPPORT, StubResolver

PATH = (
    Path(__file__).resolve().parents[2] / "spec" / "vectors" / "lock-1-resolution.json"
)


def plan_case(spec: dict[str, Any]) -> PlanResult:
    """Plan the input of one case with the stub resolver and the case's seed."""
    resolver = StubResolver()
    for document in spec["schemas"]:
        resolver.add_schema(document)
    for path, item in spec["components"].items():
        resolver.add_component(path, item["manifest"], item["package_digest"])
    seed = spec["seed"]
    result = plan(
        RunSpec.from_document(cast(JsonValue, spec["spec"])),
        resolver,
        seed_source=lambda: seed,
        support=SPEC_SUPPORT,
    )

    if result.lock is not None and "recordings" in spec:

        def resolve(run: str, route: str, _mode: str):
            data = canonical_bytes(spec["recordings"][run][route])
            return run, None, RecordingObjects(data, {})

        lock, _ = lock_recordings(result.lock, resolve)
        return replace(result, lock=lock)
    return result


def expected_lock(result: PlanResult) -> dict[str, Any]:
    """The members of `expected` that a planned lock gives."""
    lock = result.lock
    assert lock is not None
    expected: dict[str, Any] = {"lock": lock.to_document(), "digest": lock.digest}
    if lock.clock == "logical":  # A real-time run has no scheduling spec yet.
        expected["schedule_spec"] = spec_document(scheduler_spec(lock))
    return expected


def render() -> str:
    document = json.loads(PATH.read_text(encoding="utf-8"))
    for case in document["cases"]:
        expected = case["expected"]
        if "lock" in expected:
            expected.update(expected_lock(plan_case(case["input"])))
    document["layout"]["plan"] = (
        "input {op, seed, spec, components, schemas}. spec is a run spec document"
        " (awere.run-spec); components maps a component path to {package_digest,"
        " manifest}, the package digest and the manifest document (awere.manifest);"
        " schemas lists the schema documents (awere.schema) by content; recordings, when supplied, maps source run IDs and routes to reply lists; seed is the"
        " run-wide seed supplied to planning when the spec sets none."
        " expected {refusals, notices} always, with refusals [{code, class}] (class"
        " validity or engineering) and notices [{code, subjects}] in emission order,"
        " and, when nothing refuses, {lock, digest} and, for a logical clock,"
        " schedule_spec: the lock document (awere.lock), its digest (sha256 over the"
        " canonical awere-json-1 encoding) and the scheduling spec"
        " (awere.schedule-spec) that the lock alone gives (S7B 7B.8)."
    )
    return json.dumps(document, indent=2, ensure_ascii=False) + "\n"


if __name__ == "__main__":
    PATH.write_text(render(), encoding="utf-8")
