"""Regressions at the CLI and conformance boundaries without starting a host suite."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast
from unittest.mock import Mock

import pytest

from awere import runs
from awere.attempt.policy import InstancePolicy, RunPolicy
from awere.cli import main, read
from awere.component_conformance import checks
from awere.component_conformance.checks import Settings, _Suite
from awere.component_conformance.report import ComponentReport
from awere.localrun.plan import PackageResolver
from awere.localrun.run import RunResult
from awere.protocol_conformance import peer
from awere.protocol_conformance.peer import HostSetup, Peer
from awere.runs.materialize import load_run

EXPORTS = Path(__file__).resolve().parents[2] / "spec" / "vectors" / "exports"
FRESH = EXPORTS / "run-export-turn-based-fresh.awere-run"
DERIVED = EXPORTS / "run-export-turn-based-derived.awere-run"
CHECKPOINT = EXPORTS / "checkpoint-file-1.awere-ckpt"


@pytest.mark.parametrize("source", [FRESH, CHECKPOINT], ids=["export", "checkpoint"])
def test_summary_reads_the_pinned_history(
    source: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / source.name
    shutil.copyfile(source, target)
    replacement = tmp_path / DERIVED.name
    shutil.copyfile(DERIVED, replacement)
    with runs.open_run(target) as history:
        root = history.content_root
    assert root is not None
    expected = read.open_target

    def replace_after_pin(*args: Any) -> tuple[runs.RunHistory, list[str]]:
        opened = expected(*args)
        os.replace(replacement, target)
        return opened

    args = ["read", "summary", "--path", str(target), "--expect-root", root, "--json"]
    assert main(args) == 0
    baseline = capsys.readouterr()
    monkeypatch.setattr(read, "open_target", replace_after_pin)
    assert main(args) == 0
    assert capsys.readouterr() == baseline


def test_follow_translates_the_same_malformed_view_as_a_finished_read(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    run = tmp_path / "run"
    load_run(FRESH, run)
    view = run / "views" / "attempt-1" / "world.jsonl"
    view.parent.mkdir(parents=True, exist_ok=True)
    view.write_bytes(b"{}\n")
    args = ["read", "views", "--path", str(run), "--jsonl"]
    assert main(args) == 2
    baseline = capsys.readouterr()
    assert "views_unreadable" in baseline.out + baseline.err
    assert "awere remove views" in baseline.out + baseline.err
    assert main([*args, "--follow"]) == 2
    assert capsys.readouterr() == baseline


@pytest.mark.parametrize("check", ["bound_invariance", "policy_invariance"])
@pytest.mark.parametrize("case", ["independent", "downstream", "before_input"])
def test_invariance_compares_each_subject(
    check: str, case: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    input_changed = case != "independent"
    subjects = ("variable", "stable")
    report = ComponentReport(subjects)
    suite = _Suite(
        {},
        PackageResolver(None, tmp_path),
        Settings(subjects, frozenset({check}), {}, 1, tmp_path),
        report,
    )
    suite.policy = RunPolicy(
        instances={
            "variable": InstancePolicy(deterministic=False),
            "stable": InstancePolicy(deterministic=True),
        }
    )

    def trace(value: int) -> dict[str, Any]:
        return {
            "outputs": [
                {
                    "sender": "variable",
                    "position": [1, 0],
                    "port": "out",
                    "value": value,
                    "deliveries": ["delivery"] if input_changed else [],
                },
                {
                    "sender": "stable",
                    "position": [1, 1]
                    if case == "before_input" and value == 2
                    else [3, 0],
                    "port": "out",
                    "value": value,
                    "deliveries": [],
                },
            ],
            "batches": [
                {
                    "component": "stable",
                    "position": [2, 0],
                    "inputs": [
                        {"id": "delivery", "sender": "variable", "value": value}
                    ],
                }
            ]
            if input_changed
            else [],
            "drops": [],
            "ends": [],
            "dynamic_instances": [],
            "end": None,
        }

    variant = Mock(trajectory=trace(2), state="succeeded", hold=None)
    monkeypatch.setattr(checks, "signature", lambda value: value)
    suite.invariance(check, "variant", trace(1), variant)
    assert report.status(check, "variable") == "skip"
    (result,) = report.of(check, "stable")
    if case == "downstream":
        assert result.status == "skip"
        assert "inputs differ" in result.message
    else:
        assert result.status == "fail"
        assert "outputs of stable" in result.message
        assert not report.ok


def test_component_check_explains_how_to_fix_an_unknown_receiver(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    report = ComponentReport(("subject",))
    suite = _Suite(
        {},
        PackageResolver(None, tmp_path),
        Settings(("subject",), frozenset({"obligations"}), {}, 1, tmp_path),
        report,
    )
    monkeypatch.setattr(
        checks,
        "journal_failures",
        lambda root: [
            {
                "instance": "subject",
                "class": "protocol_violation",
                "message": "output_receiver_unknown: 'awere' has no connection from subject.out",
            }
        ],
    )
    suite.classify("baseline", cast(RunResult, SimpleNamespace(root=tmp_path, logs={})))
    (result,) = report.of("obligations", "subject")
    assert "fix:" in result.message and "to=" in result.message


def test_protocol_check_refuses_an_empty_selection(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert (
        main(
            [
                "protocol",
                "check",
                "--command",
                "false",
                "--bundle",
                str(tmp_path),
                "--case",
                "no-such-case",
                "--json",
            ]
        )
        == 64
    )
    assert "protocol check --list" in capsys.readouterr().err


@pytest.mark.parametrize("failure", ["handoff", "cancel_handoff", "cancel_spawn"])
def test_protocol_peer_cleans_up_a_failed_start(
    failure: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def exercise() -> None:
        spawn = asyncio.create_subprocess_exec
        caller = asyncio.current_task()
        assert caller is not None
        process = None
        ends = []
        directory = None

        class Endpoint:
            def __init__(self) -> None:
                self.handle = open(os.devnull, "rb")

            def set_inheritable(self, inheritable: bool) -> None:
                os.set_inheritable(self.fileno(), inheritable)

            def fileno(self) -> int:
                return self.handle.fileno()

            def close(self) -> None:
                self.handle.close()

        def endpoints() -> tuple[Any, Any]:
            one, two = Endpoint(), Endpoint()
            ends.extend((one, two))
            return one, two

        async def capture(*args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            nonlocal process, directory
            directory = kwargs["cwd"].parent
            process = await spawn(*args, **kwargs)
            if failure == "cancel_spawn":
                caller.cancel()
                await asyncio.sleep(0)
            return process

        async def handoff_failure(sock: object) -> Any:
            if failure == "cancel_handoff":
                caller.cancel()
                await asyncio.sleep(0)
            raise RuntimeError("stream handoff failed")

        monkeypatch.setattr(peer.socket, "socketpair", endpoints)
        monkeypatch.setattr(peer.asyncio, "create_subprocess_exec", capture)
        monkeypatch.setattr(peer, "open_socket_streams", handoff_failure)
        setup = HostSetup(
            command=(sys.executable, "-c", "import time; time.sleep(60)"),
            bundle=tmp_path,
        )
        try:
            with pytest.raises(
                RuntimeError if failure == "handoff" else asyncio.CancelledError
            ):
                await Peer.start(setup)
            assert process is not None and process.returncode is not None
            assert len(ends) == 2 and all(end.handle.closed for end in ends)
            assert directory is not None and not directory.exists()
        finally:
            if process is not None and process.returncode is None:
                process.kill()
                await process.wait()
            for end in ends:
                end.close()

    asyncio.run(exercise())
