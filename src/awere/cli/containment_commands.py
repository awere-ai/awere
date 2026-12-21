"""Run sandbox or network package probes without a run (S9 9.16.1)."""

from __future__ import annotations

import argparse
import asyncio
import tempfile
from pathlib import Path

from awere.base.canonical import parse_json_bytes
from awere.base.filesystem import remove_tree
from awere.base.lock.reading import DeclarationError, read_resources
from awere.base.refusal import Refused
from awere.cli.output import EXIT_FAILED, EXIT_SUCCESS, Output, UsageError
from awere.launch.interface import LaunchFailure
from awere.launch.netpackage import check_package
from awere.launch.probes.network import more_groups, package_probes, suite_part
from awere.sandbox.check import containment_report, run_check
from awere.sandbox.planning import SandboxRequest
from awere.sandbox.probes import ProbeResult


def _resources(values: list[str]) -> dict[str, int]:
    supplied = {}
    for value in values:
        name, sep, raw = value.partition("=")
        if not name or not sep or not raw:
            raise UsageError("--resource must be NAME=VALUE")
        if name in supplied:
            raise UsageError(f"--resource gives {name} twice")
        try:
            supplied[name] = parse_json_bytes(raw.encode())
        except ValueError:
            raise UsageError(f"--resource {name} expects an integer") from None
    try:
        return read_resources(supplied, "/launch/resources")
    except DeclarationError as error:
        raise UsageError(f"--resource {error}") from None


def _check(options: argparse.Namespace, out: Output) -> int:
    if options.network_package is not None:
        if options.resource:
            raise UsageError("--resource cannot be used with --network-package")
        return _check_network_package(options, out)
    checked = run_check(
        options.level,
        options.backend,
        resources=_resources(options.resource),
        more=more_groups(),
    )
    failed = [result for result in checked.results if not result.passed]
    lines = [
        f"{checked.document['backend']} at {options.level}: "
        f"{len(checked.results) - len(failed)} of {len(checked.results)} probes passed"
        f" (suite {out.stdout.dim(str(checked.document['suite']))})"
    ]
    lines += [f"  {out.stdout.failure('FAILED')} {result.line()}" for result in failed]
    out.verbatim(checked.document, "\n".join(lines))
    return EXIT_FAILED if failed else EXIT_SUCCESS


def _check_network_package(options: argparse.Namespace, out: Output) -> int:
    work = Path(tempfile.mkdtemp(prefix="awere-network-check-"))
    try:
        checked = asyncio.run(
            check_package(
                options.network_package, work, SandboxRequest(backend=options.backend)
            )
        )
        probes: list[ProbeResult] = []
        if checked.launch is not None:
            probes = asyncio.run(package_probes(checked.launch, work))
    except LaunchFailure as failure:
        raise Refused(failure.refusal) from None
    finally:
        remove_tree(work)
    manifest = checked.manifest
    ready = checked.state == "ready"
    readiness = ProbeResult(
        "package/readiness",
        "ready",
        checked.state,
        f"{manifest.readiness.path} on port {manifest.readiness.port}"
        + (f" after {checked.seconds:.2f} s" if ready else ""),
    )
    results = [readiness, *probes]
    failed = [result for result in results if not result.passed]
    lines = [
        f"network package {manifest.package} ({out.stdout.dim(checked.digest)})",
        f"  readiness: {manifest.readiness.path} on port {manifest.readiness.port}: "
        + (
            f"ready after {checked.seconds:.2f} s"
            if ready
            else f"{out.stdout.status(checked.state)} within {manifest.readiness.timeout} s"
        ),
        f"  package probes: {len(probes) - len(failed) + (not ready)} of {len(probes)}"
        " passed",
    ]
    lines += [
        f"  {out.stdout.failure('FAILED')} {result.line()}"
        for result in failed
        if result is not readiness
    ]
    if not ready and checked.stderr:
        lines.append("  its standard error ends:")
        lines += [f"    {line}" for line in checked.stderr.splitlines()[-10:]]
    assert checked.launch is not None
    backend = checked.launch.backend
    report = containment_report(
        backend, "L2", None, None, results, {"package": checked.digest, **suite_part()}
    )
    out.verbatim(report, "\n".join(lines))
    return EXIT_SUCCESS if not failed else EXIT_FAILED
