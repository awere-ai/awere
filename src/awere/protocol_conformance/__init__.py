"""The host protocol conformance suite (spec S5 5.16, S2 2.13).

The suite plays the framework against a host implementation, given the command that
starts it. It checks the handshake, every message kind, objects, the evidence window,
failures and shutdown against a scripted framework, and it sends the host the inputs of
the protocol vectors that a host must refuse (`spec/vectors/host-protocol-1-*.json`,
shipped as package data).
Every message the host sends is checked with the reference codec.

    from awere.protocol_conformance import HostSetup, run_suite

    report = run_suite(HostSetup(command=("my-host",), bundle=Path("my-probe")))
    assert report.ok, report.format()

From a shell: ``awere protocol check --command my-host --bundle my-probe``. The host
serves the probe component (`spec/conformance/probe.md`), which each host implementation
provides once, in its own bundle.
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable
from pathlib import Path

from awere.protocol_conformance import cases as cases  # registers the cases
from awere.protocol_conformance.peer import (
    PROBE_DIRECTORY,
    PROBE_ENTRY,
    TIMING,
    HostSetup,
    Timing,
)
from awere.protocol_conformance.runner import (
    CASES,
    Case,
    CaseResult,
    ProtocolReport,
    run_suite_async,
)
from awere.protocol_conformance.violations import register_vectors

DEFAULT_VECTORS = Path(__file__).resolve().parent / "vectors"
"""The vector files shipped with the package (package data). They are copies of
`spec/vectors/host-protocol-1-*.json`, kept equal by a test; pass ``vectors=`` for
another place."""


def all_cases(vectors: Path | None = None) -> list[Case]:
    """The suite's cases: the scripted ones, and those the vector files give."""
    cases = list(CASES)
    if vectors is not None:
        cases.extend(register_vectors(vectors))
    return cases


def run_suite(
    setup: HostSetup,
    *,
    vectors: Path | None = DEFAULT_VECTORS,
    case: Iterable[str] = (),
    jobs: int = 4,
) -> ProtocolReport:
    """Run the suite against the host that `setup` starts.

    Args:
        setup: how to start the host, and where its probe is.
        vectors: the directory with the protocol vector files; the vector cases are
            left out when it has none.
        case: run only the cases whose name contains one of these texts.
        jobs: how many hosts run at a time.
    """
    cases = all_cases(vectors if vectors is not None and vectors.is_dir() else None)
    return asyncio.run(
        run_suite_async(setup, vectors=vectors, case=case, jobs=jobs, cases=cases)
    )


__all__ = [
    "DEFAULT_VECTORS",
    "PROBE_DIRECTORY",
    "PROBE_ENTRY",
    "Case",
    "CaseResult",
    "TIMING",
    "HostSetup",
    "ProtocolReport",
    "Timing",
    "all_cases",
    "run_suite",
]
