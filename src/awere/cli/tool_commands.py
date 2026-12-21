"""The commands for authors of components and hosts: `component init|pack|check` and
`protocol check` (spec S11, S2 2.13, S5 5.16)."""

from __future__ import annotations

import argparse
import os
import re
import shlex
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.cli.args import (
    credentials,
    experiment_if_any,
)
from awere.cli.output import (
    EXIT_FAILED,
    EXIT_SUCCESS,
    Output,
    UsageError,
)
from awere.schemas.pool import refusal_class


def _release_pack(options: argparse.Namespace, out: Output) -> int:
    from awere.release.packing import pack

    packed = pack(options.directory, options.out, compress=options.gzip)
    out.document(
        "release-pack",
        {"path": str(packed.path), "digest": packed.digest},
        f"packed {packed.path} {out.stdout.dim(packed.digest)}",
    )
    return EXIT_SUCCESS


def _release_check(options: argparse.Namespace, out: Output) -> int:
    from awere.release.reader import verify

    checked = verify(options.directory)
    out.document(
        "release-check",
        {"path": str(checked.path), "digest": checked.digest},
        f"checked {checked.path} {out.stdout.dim(checked.digest)}",
    )
    return EXIT_SUCCESS


def _component_init(options: argparse.Namespace, out: Output) -> int:
    from awere.release.authoring import init

    planned = init(
        options.directory, options.schemas, release_name=options.release_name
    )
    directory = options.directory
    out.document(
        "component-init",
        {"path": str(directory), "schemas": str(planned.release)},
        f"created the development directory {directory}: change {directory}/bundle/host"
        f" (or replace it with your host program) and {directory}/manifest.json\n"
        f"  schemas {planned.value} and {planned.config} in {planned.release}\n"
        f"  check it: awere component check {directory} --schemas {planned.release}\n"
        f"  pack it: awere component pack {directory} -o PACKAGE",
    )
    return EXIT_SUCCESS


def _component_pack(options: argparse.Namespace, out: Output) -> int:
    from awere.package.pack import pack

    packed = pack(options.directory, options.out, compress=options.gzip)
    out.document(
        "component-pack",
        {"path": str(packed.path), "bundle": packed.bundle, "data": list(packed.data)},
        f"packed {options.directory} into {packed.path}\n  host:"
        f" {' '.join(packed.command)}"
        + "".join(f"\n  data: {part}" for part in packed.data),
    )
    return EXIT_SUCCESS


def _conformance_report(
    out: Output,
    suite: str,
    ok: bool,
    document: Mapping[str, object],
    text: str,
    package_digest: str | None = None,
    schema_sources: list[dict[str, str]] | None = None,
) -> int:
    body: dict[str, object] = {"suite": suite, "ok": ok, "report": document}
    if package_digest is not None:
        body["package_digest"] = package_digest
    if schema_sources is not None:
        body["schema_sources"] = schema_sources
    out.document("conformance", body, text)
    return EXIT_SUCCESS if ok else EXIT_FAILED


def _protocol(options: argparse.Namespace, out: Output) -> int:
    from awere.protocol_conformance import (
        DEFAULT_VECTORS,
        TIMING,
        HostSetup,
        all_cases,
        run_suite,
    )
    from awere.protocol_conformance.runner import NoCasesSelected

    vectors = options.vectors or DEFAULT_VECTORS
    if options.vectors is not None:
        for kind in ("messages", "frames", "snapshots"):
            required = vectors / f"host-protocol-1-{kind}.json"
            if not required.is_file():
                raise UsageError(f"--vectors requires the file {required}")
        try:
            cases = all_cases(vectors)
        except (OSError, ValueError, LookupError, TypeError, AssertionError) as error:
            raise UsageError(
                f"cannot read the protocol vectors in {vectors}: {error}"
            ) from None
        if not any(case.name.startswith("vector/") for case in cases):
            raise UsageError(f"--vectors found no protocol cases in {vectors}")
    else:
        cases = all_cases(vectors if options.list and vectors.is_dir() else None)
    if options.list:
        listed = [
            {"name": entry.name, "spec": entry.spec, "level": entry.level}
            for entry in cases
        ]
        out.table_document(
            "protocol-cases",
            {"cases": listed},
            (
                (entry["name"], f"S5 {entry['spec']}", entry["level"])
                for entry in listed
            ),
        )
        return EXIT_SUCCESS
    command = tuple(shlex.split(options.command or ""))
    if not command:
        raise UsageError("--command names the host program")
    program = command[0]
    if os.sep in program and not os.path.isabs(program):
        # A relative path names a file below the current directory, as in a shell; the
        # suite starts each host in a directory of its own, so it is made absolute here.
        resolved = os.path.abspath(program)
        if not os.path.isfile(resolved):
            raise UsageError(
                f"--command names {program}, and there is no file {resolved}; name the"
                " host program by a path that exists (or a program on PATH)"
            )
        command = (resolved, *command[1:])
    if options.bundle is None:
        raise UsageError("--bundle names the code directory of the host's probe")
    environment = {}
    for binding in options.environment:
        name, separator, value = binding.partition("=")
        if not separator or not name:
            raise UsageError("--environment must be NAME=VALUE")
        environment[name] = value
    original = {
        name: getattr(TIMING, name) for name in ("receive", "call", "exit_grace")
    }
    try:
        for name, value in original.items():
            setattr(TIMING, name, value * options.patience)
        report = run_suite(
            HostSetup(
                command=command,
                entry=options.entry,
                bundle=options.bundle.resolve(),
                environment=environment,
            ),
            vectors=vectors,
            case=options.case,
            jobs=options.jobs,
        )
    except NoCasesSelected as error:
        raise UsageError(str(error)) from None
    finally:
        for name, value in original.items():
            setattr(TIMING, name, value)
    return _conformance_report(
        out,
        "protocol",
        report.ok,
        report.to_json(),
        report.format(verbose=options.verbose, status_text=out.stdout.status),
    )


def _pins(bindings: list[str]) -> dict[str, tuple[str, int]]:
    """The command-line shape; endpoint and route refusals belong to the suite."""
    pins = {}
    for binding in bindings:
        match = re.fullmatch(
            r"([^=\s]+)=(?:\[([^\[\]\s]+)\]|([^:\s]+)):(-?[0-9]+)", binding
        )
        if match is None:
            raise UsageError(
                "--pin must be ROUTE=ADDRESS:PORT (IPv6: ROUTE=[::1]:PORT)"
            )
        route, ipv6, ipv4, port = match.groups()
        if route in pins:
            raise UsageError(f"--pin names {route} more than once")
        pins[route] = (ipv6 or ipv4, int(port))
    return pins


def _component(options: argparse.Namespace, out: Output) -> int:
    from awere.component_conformance import (
        CHECKS,
        DESCRIPTIONS,
        ScenarioFault,
        check_package,
        check_scenario_file,
    )
    from awere.component_conformance.scenario import RunOptions

    if options.list:
        checks = [{"name": name, "description": DESCRIPTIONS[name]} for name in CHECKS]
        out.table_document(
            "component-checks",
            {"checks": checks},
            ((item["name"], item["description"]) for item in checks),
        )
        return EXIT_SUCCESS
    if options.target is None:
        raise UsageError("name a package, a development directory or a scenario file")
    found = experiment_if_any(options.experiment)
    common: RunOptions = {
        "checks": options.check or None,
        "work": options.work,
        "seed": options.seed,
        "timeout": options.timeout,
        "restore_points": options.restore_points,
        "thorough": options.thorough,
        "subjects": options.subject or None,
        "credentials": credentials(options.credential, need=True),
        "pins": _pins(options.pin),
        "test_ca": options.test_ca,
        "schemas": options.schemas or None,
        "experiment": None if found is None else found.path,
        "isolation": options.isolation,
        "backend": options.backend,
        "allow_environment_mismatch": options.allow_environment_mismatch,
    }
    target = Path(options.target)
    if not target.exists():
        raise _unusable(
            f"{target} does not exist",
            "name a package, a development directory or a scenario file",
        )
    try:
        if target.is_dir():
            if options.subject:
                raise _unusable(
                    "a package has the one subject",
                    "drop --subject, or check a scenario with a run_spec that wires"
                    " the instances",
                )
            report = check_package(target, **common)
        else:
            report = check_scenario_file(target, **common)
    except ScenarioFault as fault:
        raise _fault("checking a component", fault) from None
    except (OSError, ValueError, KeyError) as error:
        raise _unusable(
            f"{target} cannot be checked: {error}",
            "check that the target is a package, a development directory or a"
            " scenario file that can be read",
        ) from None
    # Which schema sources the check used: the result can depend on the experiment
    # that discovery finds, so it is said.
    sources = (
        [] if found is None else [{"kind": "experiment", "path": str(found.path)}]
    ) + [{"kind": "package", "path": str(package)} for package in options.schemas]
    text = (
        report.format(verbose=options.verbose, status_text=out.stdout.status)
        + "\nschema sources: "
        + ", ".join(
            ["the built-in schemas"]
            + [
                f"the schema pool of {item['path']}"
                if item["kind"] == "experiment"
                else f"the release {item['path']}"
                for item in sources
            ]
        )
    )
    for route, (address, port) in sorted(common["pins"].items()):
        endpoint = f"[{address}]" if ":" in address else address
        text += f"\nnetwork test pin: {route}={endpoint}:{port}"
    if options.test_ca is not None:
        text += f"\nnetwork test CA: {options.test_ca}"
    document = report.to_json()
    digest = None
    if target.is_dir() and getattr(options, "component_action", None) == "check":
        from awere.package.inspection import PACK_FIX, PackageError, package_digest

        try:
            digest = package_digest(target)
        except (OSError, PackageError) as error:
            raise _unusable(
                str(error), getattr(error, "fix", None) or PACK_FIX
            ) from None
        text += f"\npackage digest: {out.stdout.dim(digest)}"
    return _conformance_report(
        out, "component", report.ok, document, text, digest, sources
    )


def _fault(stopped: str, fault: Any) -> Refused:
    # Schema and release refusals keep the same class across commands.
    klass = refusal_class(fault.code)
    return Refused(
        Refusal(
            fault.code,
            stopped,
            fault.why,
            fault.fix,
            klass,
            fault.pointer,
        )
    )


def _unusable(why: str, fix: str) -> Refused:
    return Refused(
        Refusal(
            "conformance_unusable",
            "checking a component",
            why,
            fix,
            RefusalClass.ENGINEERING,
        )
    )
