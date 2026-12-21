"""A conformance scenario with `network` (S2 2.13): the
recorded exchanges of each network name the component declares, their bodies in
`conformance-objects.tar`, serve the scenario's run from a recording target, so the
check needs no live destination. The re-execution checks serve the calls they repeat
from the run's own records, as a catch-up does, and a re-execution whose
requests the records do not hold fails its check."""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any, cast

import pytest
from awere_verify.report import verify

from awere.base.experiment_layout import STORE
from awere.base.tar import Entry, write_tar
from awere.component_conformance import ScenarioFault, check_package
from awere.component_conformance.report import FAIL, PASS
from awere.export.construction import create_run_export
from awere.localrun.network import NetworkTesting
from awere.localrun.options import AttemptOptions
from awere.localrun.run import run_local
from awere.package.objects import object_file
from awere.runs.history import open_run
from tests.support.network_servers import Destination
from tests.support.packing import pack_sdk
from tests.support.run_recordings import recording_from
from tests.support.run_runs import run
from tests.support.sdk_examples import SCHEMA_POOL, local_resolver

pytestmark = pytest.mark.integration

SOURCE = Path(__file__).resolve().parents[1] / "support" / "network_fetcher"
URL = "http://plain.test/item"
ROUTE = {
    "target": "real",
    "scheme": "http",
    "duration_source": {"kind": "declared", "duration": "1/2"},
    "timeout": "30",
    "limits": {"requests": "none", "bytes": "none"},
    "side_effects": False,
}


def packed_fetcher(tmp_path: Path, *, catch: bool = False) -> Path:
    copied = tmp_path / "source"
    shutil.copytree(SOURCE, copied, ignore=shutil.ignore_patterns("__pycache__"))
    if catch:
        path = copied / "fetcher.py"
        source = path.read_text().replace(
            '        answer = await ctx.fetch("GET", url)',
            '        try:\n            answer = await ctx.fetch("GET", url)\n'
            '        except BaseException:\n            ctx.evidence({"caught": True})\n            return',
        )
        path.write_text(source)
    return pack_sdk(copied, tmp_path / "packages" / "fetcher")


def recorded(
    tmp_path: Path, config: dict[str, Any] | None = None, *, catch: bool = False
) -> tuple[Path, list[dict[str, Any]]]:
    """The fetcher, packed, and the exchanges of a live run of it at `debug`, their
    bodies written into the package's `conformance-objects.tar`."""
    package = packed_fetcher(tmp_path, catch=catch)
    spec = {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"fetcher": {"path": "packages/fetcher"}},
        "instances": {
            "a": {
                "component": "fetcher",
                "config": config or {"name": URL},
                "launch": {"launcher": "local"},
                "network": ["plain.test"],
            }
        },
        "network": {"routes": {"plain.test": ROUTE}},
        "options": {"isolation": "debug", "end": {"logical_end": "3"}},
    }
    server = Destination()
    try:
        testing = NetworkTesting({"plain.test": ("127.0.0.1", server.port)}, "")
        root = tmp_path / "live"
        result = run(
            run_local(
                spec,
                local_resolver(tmp_path),
                root,
                options=AttemptOptions(network_testing=testing),
            )
        )
    finally:
        server.close()
    assert result.state == "succeeded", (result.failures, result.hold)
    recording = recording_from(root)
    exchanges = cast(list[dict[str, Any]], json.loads(recording.data))
    members = {
        object_file(digest): data for digest, (_, data) in recording.bodies.items()
    }
    with (package / "conformance-objects.tar").open("xb") as stream:
        write_tar(stream, [Entry(name, False, data) for name, data in members.items()])
    return package, exchanges


def checked(package: Path, given: dict[str, Any], work: Path) -> Any:
    """Check the package with `given` as its `conformance.json`."""
    (package / "conformance.json").write_text(json.dumps(given))
    return check_package(
        package, experiment=SCHEMA_POOL.directory.parent.parent, work=work
    )


def scenario(exchanges: list[dict[str, Any]], url: str = URL) -> dict[str, Any]:
    return {
        "format": "awere.conformance-scenario",
        "version": 1,
        "config": {"name": url},
        "end": "3",
        "deterministic": True,
        "network": {"plain.test": exchanges},
    }


def test_a_scenario_serves_its_run_from_recorded_exchanges(tmp_path: Path) -> None:
    package, exchanges = recorded(tmp_path)
    assert len(exchanges) == 2
    report = checked(package, scenario(exchanges), tmp_path / "work")
    results = {(r.check, r.status) for r in report.results}
    assert ("run", PASS) in results, [r for r in report.results if r.check == "run"]
    assert not [r for r in report.results if r.status == FAIL], report.results
    replays = {
        r.check: r.status
        for r in report.results
        if r.check
        in (
            "determinism",
            "non_causal_handles",
            "capture_every_boundary",
            "snapshot_round_trip",
        )
    }
    assert replays == dict.fromkeys(replays, PASS) and "determinism" in replays, (
        report.results
    )


def test_a_re_execution_the_records_do_not_serve_fails_its_check(
    tmp_path: Path,
) -> None:
    """The URL carries the workspace paths: the plain re-execution repeats the
    recorded requests, the varied one asks for others, which its records do not hold."""
    url = "http://plain.test/handles"
    package, exchanges = recorded(tmp_path, {"name": url})
    report = checked(package, scenario(exchanges, url), tmp_path / "work")
    status = {r.check: (r.status, r.message) for r in report.results}
    assert status["determinism"][0] == PASS, report.results
    assert status["non_causal_handles"][0] == FAIL
    # The request the records do not hold is denied, which this component fails on.
    assert "replay_diverged" in status["non_causal_handles"][1]


def test_a_recording_miss_stops_a_component_that_catches_every_exception(
    tmp_path: Path,
) -> None:
    package, exchanges = recorded(tmp_path, catch=True)
    report = checked(
        package, scenario(exchanges, "http://plain.test/other"), tmp_path / "work"
    )
    failed = [r for r in report.results if r.check == "run"]
    assert failed and all(
        r.status == FAIL and "recording_miss: request 1" in r.message for r in failed
    ), failed
    assert report.runs["baseline"] == "failed"
    root = tmp_path / "work" / "runs" / "baseline"
    with open_run(root) as history:
        assert not history.committed_network()
        assert list(history.evidence()) == []
    exported = tmp_path / "miss.awere-run"
    create_run_export(root / STORE, exported)
    checked_export = verify(str(exported))
    assert checked_export["verdict"] == "valid", checked_export["failed"]


def test_a_scenario_names_only_declared_network_names(tmp_path: Path) -> None:
    package = packed_fetcher(tmp_path)
    given = scenario([])
    given["network"] = {"other.test": []}
    with pytest.raises(ScenarioFault) as fault:
        checked(package, given, tmp_path / "w")
    assert (fault.value.code, fault.value.pointer) == (
        "scenario_invalid",
        "/network/other.test",
    )
    given["network"] = {"plain.test": "invalid exchanges"}
    with pytest.raises(ScenarioFault) as fault:
        checked(package, given, tmp_path / "v")
    assert (fault.value.code, fault.value.pointer) == (
        "scenario_invalid",
        "/network/plain.test",
    )
