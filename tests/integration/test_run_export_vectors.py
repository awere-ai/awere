"""Runtime parity with the published S7A run export vectors."""

import json
import zipfile

import pytest

from awere.attempt.records import NETWORK, Record, RecordError
from awere.attempt.replay_checks import ReplayChecks
from awere.export.run_export import RunExportError
from awere.export.verification import inspect_run_export
from awere.export_key import export_key
from awere.runs.history import open_run
from tests.support.vectors import VECTOR_DIRECTORY

pytestmark = pytest.mark.integration
CASES = json.loads((VECTOR_DIRECTORY / "run-export-a3.json").read_bytes())["cases"]


@pytest.mark.parametrize("name", CASES)
def test_runtime_matches_run_export_vectors(name):
    case = CASES[name]
    path = VECTOR_DIRECTORY / "exports/run-export-a3" / (name + ".awere-run")
    if case.get("status") == "pass":
        inspect_run_export(path)
    else:
        detail = (
            "recording selection skips an entry"
            if name in ("recording-skipped", "recording-predecessor-skipped")
            else None
        )
        with pytest.raises(RunExportError, match=detail):
            inspect_run_export(path, key=export_key(case.get("key")))


@pytest.mark.parametrize("key", [None, "5e" * 32])
def test_sealed_compression_refused_before_reading_members(key, monkeypatch):
    path = VECTOR_DIRECTORY / "exports/run-export-a3/sealed-deflated.awere-run"
    monkeypatch.setattr(
        zipfile.ZipFile, "open", lambda *a, **k: pytest.fail("read member")
    )
    with pytest.raises(RunExportError, match="compressed"):
        inspect_run_export(path, key=export_key(key))


def _settlement(path):
    # Exercise replay independently of the export checks that precede open_run.
    with zipfile.ZipFile(path) as archive:
        rows = map(json.loads, archive.read("run/journals/000001.jsonl").splitlines())
        (row,) = (r for r in rows if r["record_type"] == NETWORK)
    return row


@pytest.mark.parametrize("suffix", ["", "-wrong-size", "-wrong-offset"])
def test_recorded_stream_replay(suffix):
    path = (
        VECTOR_DIRECTORY
        / "exports/run-export-a3"
        / f"recorded-stream{suffix}.awere-run"
    )
    row = _settlement(path)
    checks = ReplayChecks(lambda: 1, lambda _: None, lambda _: None, None)
    record = Record(NETWORK, row["payload"])
    if suffix:
        with pytest.raises(RecordError, match="recorded stream"):
            checks.apply(row["sequence"], record, None)
    else:
        checks.apply(row["sequence"], record, None)
        with open_run(path) as run:
            assert run.trajectory_digest()


@pytest.mark.parametrize("full", [True, False])
def test_recorded_stream_partial_and_digest(full):
    path = VECTOR_DIRECTORY / "exports/run-export-a3/recorded-stream.awere-run"
    row = _settlement(path)
    hit = row["payload"]
    if full:
        hit["outcome"] = "not_delivered"
        hit["bytes"]["response"] = 4
    else:
        response = hit["response"]
        response["body"] = {"awere.digest": response["body"]["digest"]}
    checks = ReplayChecks(lambda: 1, lambda _: None, lambda _: None, None, full=full)
    checks.apply(row["sequence"], Record(NETWORK, hit), None)


@pytest.mark.parametrize("kind", ["fresh", "restored", "derived"])
def test_turn_based_attempt_fixture_keeps_authored_input_member(kind):
    path = VECTOR_DIRECTORY / "exports" / f"run-export-turn-based-{kind}.awere-run"
    with zipfile.ZipFile(path) as archive:
        rows = [
            json.loads(line) for line in archive.read("run/metadata.jsonl").splitlines()
        ]
    attempts = [row["payload"] for row in rows if row["kind"] == "attempt"]
    assert attempts and all("input" in attempt for attempt in attempts)
