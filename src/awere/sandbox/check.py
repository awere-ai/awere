"""Backend conformance (S9 9.16.1): the whole probe suite on a backend, with no run.

`awere containment check` is this module. It builds the reference sandbox of an instance
that has no data and the requested resources, on the probe root, runs every group that
applies at the level, and writes an `awere.containment-report`.
"""

from __future__ import annotations

import tempfile
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path

from awere.base.canonical import JsonValue
from awere.base.refusing import refused
from awere.sandbox.backend import Backend
from awere.sandbox.planning import BACKENDS, _check_command, _check_limits
from awere.sandbox.proberoot import ProbeRoot, ProbeRootError, probe_root
from awere.sandbox.probes import (
    GROUPS,
    PROBE_PATH,
    ProbeResult,
    gpu_mount_paths,
    run_suite,
    suite_digest,
)
from awere.sandbox.profile import (
    AttemptDirectories,
    SandboxProfile,
    environment_of,
    sandbox_profile,
)
from awere.schemas.documents import (
    CONTAINMENT_REPORT_FORMAT,
    CONTAINMENT_REPORT_VERSION,
)

REFERENCE_MEMORY_MIB = 1024
"""The memory limit of the reference sandbox, so that the resource probe has one to test."""


@dataclass(frozen=True)
class MoreGroups:
    """Groups that run after the sandbox's, which this layer cannot start: the
    network's, with a mediator (S9 9.16.1). `digest` names them in the suite's
    digest."""

    digest: Mapping[str, JsonValue]
    run: Callable[[Backend, SandboxProfile, ProbeRoot, Path], list[ProbeResult]]


@dataclass(frozen=True)
class Checked:
    """The report, and whether every probe passed."""

    document: Mapping[str, JsonValue]
    results: tuple[ProbeResult, ...]

    @property
    def passed(self) -> bool:
        return bool(self.results) and all(result.passed for result in self.results)


CHECK = "the containment check"
"""What a refusal of the check says it stopped."""


def backend_names() -> str:
    """The built sandbox backends, in preference order."""
    return ", ".join(backend.name for backend in BACKENDS)


def reference_profile(
    root: ProbeRoot, resources: Mapping[str, int] | None = None
) -> SandboxProfile:
    """The sandbox of an instance with no data, as planning would build it."""
    return sandbox_profile(
        root=str(root.path),
        image=root.digest,
        directories=AttemptDirectories.masked(),
        command=(PROBE_PATH,),
        environment=environment_of({}, {}),
        descriptors=(0,),
        memory_mib=resources.get("memory_mib") if resources else REFERENCE_MEMORY_MIB,
        gpu=resources.get("gpu", 0) if resources else 0,
    )


def _backend(
    level: str,
    name: str | None,
    backends: tuple[Callable[[], Backend], ...],
    gpu: int,
) -> Backend:
    if level != "L2":
        raise refused(
            "isolation_unavailable",
            CHECK,
            f"isolation {level} is not available here (this implementation checks L2)",
            "check L2",
        )
    reasons: list[str] = []
    made = [make() for make in backends]
    named = [item for item in made if name in (None, item.name)]
    if name is not None and not named:
        raise refused(
            "isolation_unavailable",
            CHECK,
            f"no backend is named {name}",
            "choose one of the built backends: "
            + ", ".join(item.name for item in made),
        )
    for backend in named:
        availability = backend.availability()
        if "L2" not in backend.levels:
            reasons.append(f"{backend.name}: it does not provide L2")
        elif not availability.available:
            reasons.append(f"{backend.name}: {availability.reason}")
        elif gpu and not backend.capabilities().gpu:
            reasons.append(f"{backend.name}: it has no GPU capability")
        else:
            return backend
    raise refused(
        "isolation_unavailable",
        CHECK,
        "no backend provides L2 here: " + "; ".join(reasons),
        "see the reason of each backend, or name another with `--backend`",
    )


def containment_report(
    backend: Backend,
    level: str,
    profile: SandboxProfile | None,
    root: ProbeRoot | None,
    results: list[ProbeResult],
    more: Mapping[str, JsonValue] | None = None,
) -> dict[str, JsonValue]:
    """The `awere.containment-report` of a run of the suite; `more` as for
    `suite_digest`. Without `profile` and `root` (the package probes, whose sandbox
    is a package's), it names no profile and no image."""
    availability = backend.availability()
    passed = bool(results) and all(result.passed for result in results)
    probes: list[JsonValue] = []
    for result in results:
        entry: dict[str, JsonValue] = {
            "id": result.id,
            "result": "passed" if result.passed else "failed",
        }
        if not result.passed:
            entry["detail"] = result.line().removeprefix(f"{result.id}: ")
        elif result.detail:
            entry["detail"] = result.detail
        probes.append(entry)
    return {
        "format": CONTAINMENT_REPORT_FORMAT,
        "version": CONTAINMENT_REPORT_VERSION,
        "suite": suite_digest(more),
        "level": level,
        "backend": backend.name,
        "backends": {
            backend.name: {
                "version": availability.version,
                "kernel": availability.kernel,
                "lsm": list(availability.lsm),
            }
        },
        **({} if root is None else {"image": root.digest}),
        "profiles": {}
        if profile is None
        else {profile.digest(): "passed" if passed else "failed"},
        "gpu_mounts": gpu_mount_paths(results),
        "probes": probes,
    }


def run_check(
    level: str = "L2",
    backend: str | None = None,
    *,
    resources: Mapping[str, int] | None = None,
    work: Path | None = None,
    backends: tuple[Callable[[], Backend], ...] | None = None,
    groups: tuple[str, ...] = GROUPS,
    more: MoreGroups | None = None,
) -> Checked:
    """Run the suite on one backend, and `more` after it.

    Raises:
        Refused: no backend provides the level here, or the probe root cannot be made.
    """
    chosen = _backend(
        level, backend, backends or BACKENDS, (resources or {}).get("gpu", 0)
    )
    try:
        root = probe_root()
    except ProbeRootError as error:
        raise refused(
            "probe_failed",
            CHECK,
            f"the probes cannot run: {error}",
            "see the reason",
        ) from None
    profile = reference_profile(root, resources)
    if resources:
        _check_command(CHECK, chosen, profile)
        _check_limits(profile, CHECK)
    with tempfile.TemporaryDirectory(prefix="containment-") as temporary:
        place = work or Path(temporary)
        results = run_suite(chosen, profile, root, place, groups=groups)
        if not results:
            results = [ProbeResult("suite/ran", "ran", "empty")]
        if more is not None:
            results += more.run(chosen, profile, root, place) or [
                ProbeResult("suite/ran", "ran", "empty", "additional groups")
            ]
    digest = None if more is None else more.digest
    return Checked(
        containment_report(chosen, level, profile, root, results, digest),
        tuple(results),
    )
