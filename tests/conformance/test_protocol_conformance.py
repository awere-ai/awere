"""The host protocol conformance suite (S5 5.16): the Python SDK host passes it, hosts with
one fault each fail the cases that the fault breaks, and a command line reports it."""

from __future__ import annotations

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from awere.protocol_conformance import (
    DEFAULT_VECTORS,
    TIMING,
    HostSetup,
    ProtocolReport,
    all_cases,
    run_suite,
)
from awere.protocol_conformance.peer import Peer, Timing
from tests.support.sdk_probe import SDK_HOST, SDK_PROBE, sdk_setup

BROKEN_HOST = Path(__file__).resolve().parents[1] / "support" / "broken_host.py"
REAL_COMPONENT_KINDS = {"deliver", "emit", "heartbeat", "view"}


STARTUP = 120.0
"""How long a test waits for a host's `hello`: the start of a Python process, which
load slows. No host here is faulty by never saying hello, so this wait only guards
against a hang."""


@pytest.fixture
def patient(monkeypatch: pytest.MonkeyPatch) -> None:
    """The suite's waits, but `STARTUP` for the `hello` that starts each case."""
    expect = Peer.expect

    async def expect_patiently(
        self: Peer, kind: str, *, re: int | None = None, timeout: float | None = None
    ) -> dict[str, Any]:
        if kind == "hello" and timeout is None:
            timeout = STARTUP
        return await expect(self, kind, re=re, timeout=timeout)

    monkeypatch.setattr(Peer, "expect", expect_patiently)


@pytest.fixture
def quick(monkeypatch: pytest.MonkeyPatch, patient: None) -> Iterator[None]:
    """Short waits for hosts that are expected to fail, but for the `hello`."""
    for name, value in vars(Timing(receive=6, call=8, quiet=0.3, exit_grace=3)).items():
        monkeypatch.setattr(TIMING, name, value)
    yield


def broken(mutant: str) -> HostSetup:
    return HostSetup(
        command=(sys.executable, "-B", str(BROKEN_HOST), mutant), bundle=SDK_PROBE
    )


def failed(report: ProtocolReport) -> set[str]:
    return {r.name for r in report.results if r.status in ("fail", "warn")}


@pytest.fixture(scope="module")
def python_host_report() -> ProtocolReport:
    return run_suite(sdk_setup(), jobs=6)


def test_the_python_sdk_host_conforms(python_host_report: ProtocolReport) -> None:
    report = python_host_report
    assert report.ok and not report.warnings, report.format()
    assert not report.skipped, report.format()
    assert len(report.results) >= 80


def test_every_message_kind_but_the_real_component_kinds_is_exchanged(
    python_host_report: ProtocolReport,
) -> None:
    from awere.base.protocol.codec import MessageCodec

    kinds = set(MessageCodec("framework").catalogue.kinds)
    assert kinds - python_host_report.kinds == REAL_COMPONENT_KINDS


def test_the_peer_passes_the_callers_path_and_accepts_an_override(
    tmp_path: Path,
) -> None:
    from awere.protocol_conformance.peer import _environment

    setup = HostSetup(command=("host",), bundle=tmp_path)
    assert _environment(setup, tmp_path) == {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "TMPDIR": str(tmp_path),
        "LC_ALL": "C.UTF-8",
        "AWERE_PROBE_BUNDLE": str(tmp_path),
        **{
            name: os.environ[name]
            for name in ("LD_LIBRARY_PATH", "SYSTEMROOT")
            if name in os.environ
        },
    }
    named = HostSetup(
        command=("host",), bundle=tmp_path, environment={"PATH": "/elsewhere"}
    )
    assert _environment(named, tmp_path)["PATH"] == "/elsewhere"


def test_the_suite_runs_without_vector_files(tmp_path: Path) -> None:
    cases = all_cases(None)
    assert cases and not any(c.name.startswith("vector/") for c in cases)
    assert any(c.name.startswith("vector/") for c in all_cases(DEFAULT_VECTORS))


EXPECTED_FAILURES = {
    "boolean_output": ["lifecycle/advance"],
    "success_on_violation": ["violations/id-not-increasing"],
    "hangs_on_violation": ["violations/id-not-increasing"],
    "two_failures": ["violations/id-not-increasing"],
    "wrong_failure_class": ["violations/id-not-increasing"],
    "uncorrelated_failure": ["violations/second-initialize"],
    "ignore_window": ["evidence/window"],
    "wrong_re": ["lifecycle/advance"],
    "wrong_lookahead": ["handshake/declarations"],
    "extra_member": ["lifecycle/advance"],
    "always_unchanged": ["lifecycle/state-and-snapshot"],
    "lenient_ids": ["violations/id-not-increasing"],
    "leaky_credentials": ["failures/credential-redaction"],
    "hangs_after_close": ["shutdown/close"],
    "big_chunks": ["objects/output"],
    "mute_want": ["objects/output"],
    "wrong_digest": ["objects/output"],
    "aliased_snapshot": ["lifecycle/baseline-is-a-copy"],
    "fetches_twice": ["objects/offer"],
    "drops_the_receiver": ["lifecycle/directed-output"],
    "receiver_without_the_feature": ["handshake/feature-not-negotiated"],
}


@pytest.mark.parametrize("mutant", sorted(EXPECTED_FAILURES))
def test_a_host_with_one_fault_fails_the_case_that_checks_it(
    mutant: str, quick: None
) -> None:
    wanted = EXPECTED_FAILURES[mutant]
    report = run_suite(broken(mutant), case=wanted + ["handshake/hello"], jobs=4)
    assert set(wanted) <= failed(report), report.format(verbose=True)
    assert "handshake/hello" not in failed(report), report.format(verbose=True)
    # The case of an unnegotiated feature is a `should`: a warning, not a failure.
    assert (
        report.warnings if mutant == "receiver_without_the_feature" else not report.ok
    )


def test_a_host_without_directed_delivery_skips_its_case(patient: None) -> None:
    """A host that omits `directed_delivery` still passes."""
    report = run_suite(
        broken("no_directed_delivery"),
        case=["handshake/hello", "lifecycle/directed-output"],
        jobs=2,
    )
    statuses = {result.name: result.status for result in report.results}
    assert statuses["lifecycle/directed-output"] == "skip", report.format(verbose=True)
    assert report.ok


@pytest.mark.parametrize("mutant", ["baseline_1_0_only", "checks_the_bootstrap_range"])
def test_the_checker_speaks_the_range_of_the_host_and_of_its_bootstrap(
    mutant: str, patient: None
) -> None:
    """A host that supports 1.0 passes the handshake and lifecycle cases."""
    cases = ["handshake/hello", "handshake/declarations", "lifecycle/"]
    report = run_suite(broken(mutant), case=cases, jobs=4)
    assert report.ok and not failed(report), report.format(verbose=True)
    statuses = {result.name: result.status for result in report.results}
    expected = "skip" if mutant == "baseline_1_0_only" else "pass"
    assert statuses["lifecycle/directed-output"] == expected, report.format(
        verbose=True
    )


def test_a_host_offering_only_a_future_minor_fails_the_handshake(quick: None) -> None:
    report = run_suite(broken("minor_1_only"), case=["handshake/hello"], jobs=2)
    assert failed(report) == {"handshake/hello"}, report.format(verbose=True)
    detail = report.format(verbose=True)
    assert "no usable range of protocol 1" in detail
    assert "this release reads version 1.0" in detail


@pytest.mark.parametrize("mutant", ["inverted_minor_range", "negative_minor_range"])
def test_a_hello_with_a_malformed_minor_range_fails_the_handshake(
    mutant: str, quick: None
) -> None:
    """A range with `minor_min` above `minor_max` (offering 1.1 to 1.0), or below 0, is
    refused as the production negotiation refuses it, not read as a version the host can
    speak."""
    report = run_suite(broken(mutant), case=["handshake/hello"], jobs=2)
    assert failed(report) == {"handshake/hello"}, report.format(verbose=True)
    detail = report.format(verbose=True)
    assert "minor" in detail and "range" in detail, detail


STUCK = '''"""The SDK probe, whose `fail` command reports evidence and never returns."""

import threading

import awere_sdk as sdk
from awere_sdk.probe import Command, Probe


class Stuck(Probe):
    def on_command(self, ctx: sdk.Context, input: sdk.Input[Command]) -> None:
        if input.value.kind == "fail":
            ctx.evidence({"stuck": True})
            threading.Event().wait()
        super().on_command(ctx, input)
'''


@pytest.mark.parametrize("end", ["second call", "lost connection"])
def test_the_sdk_host_leaves_while_its_component_never_returns(
    end: str, tmp_path: Path, patient: None
) -> None:
    """The host is gone soon after the connection is over, though the component's code
    is still running in its thread (S5 5.13). Nothing here depends on timing: the
    evidence shows that the handler runs, and the handler never returns."""
    import asyncio
    import shutil

    from awere.protocol_conformance.cases import command
    from awere.protocol_conformance.runner import Trial

    bundle = tmp_path / "probe"
    shutil.copytree(SDK_PROBE, bundle)
    (bundle / "stuck_probe.py").write_text(STUCK)
    setup = HostSetup(
        command=(str(bundle / "awere-host"),), bundle=bundle, entry="stuck_probe:Stuck"
    )

    async def scenario() -> int | None:
        trial = Trial(setup, None)
        try:
            session = await trial.running()

            async def hold(received: object) -> None:
                return None

            session.on_evidence = hold  # type: ignore[assignment]
            await session.send_advance(t=0, inputs=[command("fail", message="stuck")])
            first = await session.peer.receive()
            assert first.kind == "evidence", first
            if end == "second call":
                await session.peer.send("capture")
            else:
                session.peer.writer.write_eof()
            return await session.peer.exit_status(timeout=5)
        finally:
            await trial.cleanup()

    status = asyncio.run(scenario())
    assert status is not None, "the host was still there 5 s after the connection ended"
    assert status != 0


def test_the_host_reaction_to_a_violation_is_a_must() -> None:
    """S5 5.12 rule 6: the call-order cases are `must`, like the other violation cases."""
    levels = {
        c.name: c.level for c in all_cases(None) if c.name.startswith("violations/")
    }
    assert levels["violations/advance-before-initialize"] == "must"
    assert levels["violations/second-initialize"] == "must"
    assert levels["violations/call-in-flight"] == "must"
    assert set(levels.values()) == {"must"}


def test_mutants_are_all_listed() -> None:
    from tests.support import broken_host

    separate_cases = {
        "no_directed_delivery",
        "baseline_1_0_only",
        "minor_1_only",
        "checks_the_bootstrap_range",
        "inverted_minor_range",
        "negative_minor_range",
    }
    assert set(broken_host.MUTANTS) == set(EXPECTED_FAILURES) | separate_cases


def test_a_command_that_is_not_a_host_fails_every_case(quick: None) -> None:
    setup = HostSetup(
        command=(sys.executable, "-c", "import sys; sys.exit(3)"), bundle=SDK_PROBE
    )
    report = run_suite(setup, case=["handshake/hello", "lifecycle/initialize"], jobs=2)
    assert failed(report) == {"handshake/hello", "lifecycle/initialize"}


def test_the_command_line_reports_json() -> None:
    process = subprocess.run(
        [
            sys.executable,
            "-m",
            "awere",
            "protocol",
            "check",
            "--command",
            shlex.join(SDK_HOST),
            "--bundle",
            str(SDK_PROBE),
            "--case",
            "handshake/hello",
            "--case",
            "shutdown/close",
            "--json",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    report = json.loads(process.stdout)["report"]
    assert report["ok"] is True
    assert {c["name"] for c in report["cases"]} >= {"handshake/hello", "shutdown/close"}


def test_the_suite_keeps_every_generic_message_refusal():
    from awere.protocol_conformance.violations import GENERIC_CODES

    assert GENERIC_CODES == {"json_invalid", "envelope_invalid", "message_kind_unknown"}
    document = json.loads(
        (DEFAULT_VECTORS / "host-protocol-1-messages.json").read_text()
    )
    expected = {
        f"vector/messages/{case['name']}"
        for case in document["cases"]
        if case["input"]["receiver"] == "framework"
        and case["expected"].get("error") in GENERIC_CODES
    }
    assert expected
    assert expected <= {case.name for case in all_cases(DEFAULT_VECTORS)}


def test_a_relative_command_is_resolved_against_the_current_directory() -> None:
    """`--command` with a relative path names a file below the directory `awere` runs
    in, as in a shell, although each host starts in a directory of its own; a relative
    path to no file is refused at once (exit 64) instead of failing every case."""
    relative = f"{SDK_PROBE.name}/awere-host"
    base = [sys.executable, "-m", "awere", "protocol", "check", "--bundle"]
    process = subprocess.run(
        [*base, SDK_PROBE.name, "--command", relative, "--case", "handshake/hello"],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
        cwd=SDK_PROBE.parent,
    )
    assert process.returncode == 0, process.stdout + process.stderr
    missing = subprocess.run(
        [
            *base,
            SDK_PROBE.name,
            "--command",
            "nowhere/awere-host",
            "--case",
            "handshake/hello",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=300,
        cwd=SDK_PROBE.parent,
    )
    assert missing.returncode == 64, missing.stdout + missing.stderr
    assert "nowhere/awere-host" in missing.stderr
