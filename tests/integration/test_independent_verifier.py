"""The independent verifier on the runtime's run exports.

`awere-verify` runs as a program, from `packages/awere-verify/src` on its path; this
test imports nothing of it, and it imports nothing of the runtime. On every corpus
export it must say `valid`, and its trajectory digest must equal the one that
`awere read trajectory --digest` replays; with `--source`, its lineage digest must equal
the runtime's; the state it folds at each published checkpoint (`--states`) must equal
the runtime's framework state of that checkpoint byte for byte. The runtime also
reads each semantic mutation from the verifier's suite and must also refuse it.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest

from awere.base.refusal import Refused
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.runs.history import open_run
from tests.support import verifier_corpus
from tests.support.sandbox_image import needs_bubblewrap

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[2]
VERIFIER = ROOT / "packages" / "awere-verify"


def verify(
    export: Path,
    sources: tuple[Path, ...] = (),
    states: Path | None = None,
    *,
    key: str | None = None,
) -> tuple[int, dict[str, Any]]:
    command = [sys.executable, "-m", "awere_verify", str(export), "--json"]
    for source in sources:
        command += ["--source", str(source)]
    if states is not None:
        command += ["--states", str(states)]
    env = {**os.environ, "PYTHONPATH": str(VERIFIER / "src")}
    if key is not None:
        command += ["--key", "AWERE_TEST_KEY"]
        env["AWERE_TEST_KEY"] = key
    found = subprocess.run(
        command, capture_output=True, text=True, env=env, timeout=120
    )
    assert found.returncode in (0, 1, 3), found.stderr
    return found.returncode, json.loads(found.stdout)


def runtime_digest(export: Path) -> tuple[bool, str]:
    found = subprocess.run(
        [
            sys.executable,
            "-m",
            "awere",
            "read",
            "trajectory",
            "--path",
            str(export),
            "--digest",
            "--json",
        ],
        capture_output=True,
        text=True,
        timeout=120,
    )
    if found.returncode != 0:
        return False, (found.stdout + found.stderr).strip()
    return True, json.loads(found.stdout)["digest"]


def lineage_digest(export: Path, sources: tuple[Path, ...]) -> str:
    def locate(run_id: str, checkpoint: str) -> list[Path]:
        candidates = []
        for source in sources:
            with open_run(source) as run:
                if run.run_id == run_id:
                    candidates.append(source)
        return candidates

    with open_run(export) as run:
        return run.trajectory_digest(lineage=True, locate=locate)


def failures(report: dict[str, Any]) -> list[tuple[str, str]]:
    return [
        (check["id"], check.get("detail", ""))
        for check in report["checks"]
        if check["status"] == "fail"
    ]


def check_states(name: str, export: Path, states: Path) -> None:
    """Each state the verifier folds at a published checkpoint equals, byte
    for byte, the runtime's framework state of that checkpoint, and every checkpoint
    the run published has one. A derived run's start checkpoint is its source's.

    Under digest recording the journal holds message digests only: the verifier's fold
    has a digest where a committed value was and the value where the framework made
    it, the runtime's state has every value. Both are compared in the form of the
    state digest (S7B 7B.5 rule 3), each message value by its digest."""
    from awere.attempt.fold import comparable
    from awere.base.canonical import canonical_bytes

    written = {path.name: path.read_bytes() for path in states.glob("*.json")}
    expected: dict[str, tuple[Mapping[str, Any], bool]] = {}
    with open_run(export) as run:
        full = {
            attempt.id: cast(Mapping[str, Any], attempt.document["recording"])[
                "messages"
            ]
            == "full"
            for attempt in run.attempts()
        }
        for info in run.checkpoints():
            if info.kind != "derived_start":
                state = run.checkpoint(info.content_digest).state
                file = info.content_digest.replace(":", "-") + ".json"
                expected[file] = (state, full[info.attempt])
    assert set(written) == set(expected), (name, sorted(written), sorted(expected))
    for file, (state, whole) in expected.items():
        if whole:
            assert written[file] == canonical_bytes(cast(Any, state)), (name, file)
        else:
            folded = comparable(json.loads(written[file]), full=False)
            assert canonical_bytes(cast(Any, folded)) == canonical_bytes(
                cast(Any, comparable(state, full=False))
            ), (name, file)


def check_entry(
    name: str, export: Path, sources: tuple[Path, ...], scratch: Path
) -> None:
    states = scratch / f"states-{name}"
    status, report = verify(export, sources, states)
    accepted, digest = runtime_digest(export)
    assert accepted, f"{name}: the runtime refuses its own export: {digest}"
    assert report["verdict"] == "valid" and status == 0, (name, failures(report))
    assert report["trajectory_digest"] == digest, name
    with open_run(export) as run:
        derived = run.origin is not None
    if derived and sources:
        assert report["lineage_trajectory_digest"] == lineage_digest(export, sources)
    else:
        # The lineage trajectory is that of a derived run (S4 4.19 item 5).
        assert report["lineage_trajectory_digest"] is None, name
    check_states(name, export, states)


@pytest.fixture(scope="module")
def corpus(tmp_path_factory: pytest.TempPathFactory) -> list[verifier_corpus.Entry]:
    directory = tmp_path_factory.mktemp("corpus")
    return verifier_corpus.write(directory / "exports", directory / "scratch")


def test_the_verifier_accepts_the_corpus(
    corpus: list[verifier_corpus.Entry], tmp_path: Path
) -> None:
    names = [name for name, _, _ in corpus]
    assert {
        "turn-based-fresh",
        "turn-based-restored",
        "turn-based-derived",
        "graph-derived",
    } <= set(names)
    assert set(verifier_corpus.AFTER_END) <= set(names)
    for name, export, sources in corpus:
        check_entry(name, export, sources, tmp_path)


def test_after_end_is_checked_for_any_producer_version(
    corpus: list[verifier_corpus.Entry], tmp_path: Path
) -> None:
    """S7B 7B.4 distinguishes outputs committed across the end from outputs
    already settled before the end. Producer metadata never changes the check."""
    exports = {name: export for name, export, _ in corpus}
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(VERIFIER / "src"), str(VERIFIER / "tests")]),
    }
    for name, settled in verifier_corpus.AFTER_END.items():
        for version, keys, valid in (
            ("0.9.0", [], True),
            ("0.9.0", settled, False),
            ("0.9.1", [], True),
            ("0.9.1", settled, False),
        ):
            out = tmp_path / f"{name}-{version}-{len(keys)}.awere-run"
            written = subprocess.run(
                [
                    sys.executable,
                    str(ROOT / "tests" / "support" / "verifier_mutations.py"),
                    "after-end",
                    str(exports[name]),
                    str(out),
                    version,
                    json.dumps(keys),
                ],
                capture_output=True,
                text=True,
                env=env,
                cwd=VERIFIER,
                timeout=120,
            )
            assert written.returncode == 0, written.stderr
            status, report = verify(out)
            assert (report["verdict"] == "valid") is valid, (
                name,
                version,
                failures(report),
            )
            if not valid:
                assert {check for check, _ in failures(report)} == {"consequences"}


@needs_bubblewrap
@pytest.mark.skipif(
    landlock_abi() < MINIMUM_ABI, reason=f"needs Landlock ABI {MINIMUM_ABI}"
)
def test_live_network_runs_for_the_verifier(tmp_path: Path) -> None:
    """Live exchanges on a loopback server: with and without streamed
    segments, and a derive from the streamed run with it as the source."""
    from awere.image.store import Store
    from tests.support.sandbox_image import install_host_image

    store = Store(tmp_path / "images")
    image = (store.root, install_host_image(store, tmp_path / "build"))
    entries = verifier_corpus.network_corpus(tmp_path / "exports", image)
    assert [name for name, _, _ in entries] == [
        "net-length",
        "net-stream",
        "net-derived",
    ]
    phases = live_phases(entries[1][1])
    assert {"intent", "segment", "settled"} <= phases, phases
    assert "segment" not in live_phases(entries[0][1])
    for name, export, sources in entries:
        check_entry(name, export, sources, tmp_path)


def live_phases(export: Path) -> set[str]:
    """The phases of the export's `run.network` records."""
    from awere.attempt.records import NETWORK

    with open_run(export) as run:
        return {
            cast(str, record.payload["phase"])
            for attempt in run.attempts()
            for _, record in run.records(attempt)
            if record.record_type == NETWORK
        }


@needs_bubblewrap
def test_the_l2_cohort_is_valid_for_the_verifier(tmp_path: Path) -> None:
    from awere.image.store import Store
    from tests.support.sandbox_image import install_host_image

    store = Store(tmp_path / "images")
    image = (store.root, install_host_image(store, tmp_path / "build"))
    entries = verifier_corpus.l2_corpus(tmp_path / "exports", image)
    assert len(entries) >= 6
    for name, export, sources in entries:
        check_entry(name, export, sources, tmp_path)


def test_runtime_and_verifier_agree_on_the_mutations(tmp_path: Path) -> None:
    """Every mutation must be refused by both readers."""
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(VERIFIER / "src"), str(VERIFIER / "tests")]),
    }
    written = subprocess.run(
        [
            sys.executable,
            str(ROOT / "tests" / "support" / "verifier_mutations.py"),
            str(tmp_path / "mutations"),
        ],
        capture_output=True,
        text=True,
        env=env,
        cwd=VERIFIER,
        timeout=300,
    )
    assert written.returncode == 0, written.stderr
    items = json.loads(written.stdout)

    def verdict(item: dict[str, Any]) -> int:
        return verify(Path(item["path"]), tuple(Path(s) for s in item["sources"]))[0]

    with ThreadPoolExecutor(4) as pool:
        statuses = list(pool.map(verdict, items))
    replay_reasons = {
        "declared_duration_changed": "charged duration 2, but route 'api.test' declares 1",
        "live_without_intent": "of a request sent upstream has no preceding intent",
    }
    for item, status in zip(items, statuses, strict=True):
        mutation = item["mutation"]
        assert status == 1, f"the verifier returned {status} for {mutation}"
        export = Path(item["path"])
        sources = tuple(Path(s) for s in item["sources"])
        try:
            if sources:
                lineage_digest(export, sources)
            else:
                with open_run(export) as run:
                    run.trajectory_digest()
        except Refused as rejected:
            refusal = rejected.refusal
        else:
            pytest.fail(f"the runtime accepts {mutation}")
        if mutation == "live_without_intent":
            assert refusal.code == "run_export_unreadable"
            assert refusal.stopped == f"opening run export {export}"
            assert replay_reasons.pop(mutation) in refusal.why
        elif mutation in replay_reasons:
            assert refusal.code == "history_unreadable"
            assert refusal.stopped == f"reading the run_export {export}"
            assert replay_reasons.pop(mutation) in refusal.why
            assert refusal.fix == (
                "check that the run directory or run export is complete and unchanged"
            )
    assert not replay_reasons


def test_verifier_uses_the_cli_key_for_a_sealed_lineage_source(tmp_path: Path) -> None:
    from awere.export.construction import create_run_export
    from awere.export.protection import ExportProtection
    from awere.runs.materialize import load_run
    from tests.support.export_fixtures import KEY, export_key

    exports = ROOT / "spec" / "vectors" / "exports"
    source = exports / "run-export-turn-based-fresh.awere-run"
    derived = exports / "run-export-turn-based-derived.awere-run"
    status, expected = verify(derived, (source,))
    assert status == 0
    sealed = tmp_path / "source.awere-run"
    working = tmp_path / "source"
    load_run(source, working)
    create_run_export(
        working / "store", sealed, protection=ExportProtection(key=export_key())
    )
    status, actual = verify(derived, (sealed,), key=KEY)
    assert status == 0, actual["checks"]
    assert actual["lineage_trajectory_digest"] == expected["lineage_trajectory_digest"]


def test_verifier_explains_an_unreadable_lineage_source(tmp_path: Path) -> None:
    exports = ROOT / "spec" / "vectors" / "exports"
    derived = exports / "run-export-turn-based-derived.awere-run"
    damaged = tmp_path / "damaged.awere-run"
    damaged.write_bytes(b"broken")
    status, actual = verify(derived, (damaged,))
    assert status == 3
    (finding,) = (
        check for check in actual["checks"] if check["id"] == "lineage.provenance"
    )
    assert finding["status"] == "not_checked"
    assert "unreadable" in finding["detail"] and damaged.name in finding["detail"]
