"""Containment planning (S9 9.4): what this machine gives each instance.

The lock says which level is requested. The backend is never in it: this runs at the
start of every attempt, chooses the first available backend in a fixed order, or the one
that `--backend` names, finds each image, and walks the experimenter's data. Everything
that is refused here is refused before an attempt exists, and never a silent downgrade
(S9 9.3.5). The levels of a component, which do not depend on the machine, are checked
when the lock is planned (`awere.lock.component_checks`).
"""

from __future__ import annotations

import hashlib
import json
import os
import resource
import shlex
import tempfile
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field, replace
from functools import partial
from pathlib import Path
from typing import Protocol, cast

from awere.base.canonical import INTEGER_MAX, JsonValue, parse_json_bytes
from awere.base.digest import canonical_digest, is_digest, sha256_text
from awere.base.launch.containment import (
    DEBUG_MODE_TAG,
    PEER_LAUNCHER,
    PEER_LEVEL,
    PROXY_PORT,
)
from awere.base.lock.credentials import CredentialIdentity
from awere.base.lock.manifest import ImageDecl, Manifest
from awere.base.lock.netpackage import NetworkPackage
from awere.base.refusal import Refusal, Refused
from awere.base.refusing import engineering, refused
from awere.directories.sources import (
    DataPool,
    SourceRefused,
    data_entry,
    pool_entry,
    walk,
)
from awere.directories.verification import UnprotectedScratch, installed_digest
from awere.image.operations import pull
from awere.image.registry import parse_reference
from awere.image.store import Store, store_path
from awere.lock.lock import Lock, LockedLaunch
from awere.lock.tags import presets, probe_failure_tag
from awere.sandbox.apptainer import Apptainer
from awere.sandbox.backend import RLIMITS, Backend, CommandRefused, SandboxCommand
from awere.sandbox.bubblewrap import Bubblewrap, image_place
from awere.sandbox.proberoot import ProbeRootError, probe_root
from awere.sandbox.probes import GROUPS, gpu_mount_paths, run_suite, suite_digest
from awere.sandbox.profile import (
    MASKED,
    AttemptDirectories,
    ReadOnlyData,
    SandboxProfile,
    WritableData,
    component_environment,
    in_sandbox,
    package_profile,
    sandbox_profile,
)

MISMATCH_TAG = "environment not as declared"
MUTABLE_TAG = "mutable data mount"
IMAGE_ARCHITECTURE = "amd64"


@dataclass(frozen=True)
class SandboxRequest:
    """The invocation's backend, environment and named probe exceptions."""

    backend: str | None = None
    allow_environment_mismatch: bool = False
    accept_probe_failure: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProbeOutcome:
    """The probe root and the failures explicitly accepted for one profile."""

    image: str
    failed: tuple[str, ...] = ()
    accepted: tuple[str, ...] = ()
    gpu_mounts_digest: str | None = None


@dataclass(frozen=True)
class InstancePlan:
    """What one instance or group gets, including resolved data sources at debug."""

    level: str
    backend: Backend | None = None
    root: str = ""
    image: str = ""
    image_environment: Mapping[str, str] = field(default_factory=dict)
    read_only: tuple[ReadOnlyData, ...] = ()
    """The experimenter's mounts, resolved. Package data is added at launch."""
    data_mounts: Mapping[str, str] = field(default_factory=dict)
    """Bound entry names to resolved source directories; defaults are copied at launch."""
    variables: Mapping[str, str] = field(default_factory=dict)
    placeholder_files: tuple[tuple[str, str], ...] = ()
    ports: tuple[int, ...] = ()
    trust: bool = False
    profile: SandboxProfile | None = None


@dataclass(frozen=True)
class ContainmentPlan:
    """The plan of an attempt: `instances` by instance or group, the record of
    `run.attempt_started`, and the tags that the plan adds to the run."""

    instances: Mapping[str, InstancePlan]
    document: Mapping[str, JsonValue]
    tags: tuple[str, ...]

    copies: tuple[tempfile.TemporaryDirectory[str], ...] = ()
    """Private copies of shared data, held until the last host has closed."""

    @property
    def debug_only(self) -> bool:
        return all(plan.level == "debug" for plan in self.instances.values())


BACKENDS = (Bubblewrap, Apptainer)
"""The backends in order of preference (S9 9.4.4)."""


def _launches(
    lock: Lock,
) -> Iterator[
    tuple[str, str, LockedLaunch, str, Mapping[str, Mapping[str, JsonValue]]]
]:
    """The launch, manifest digest and data bindings of each instance and group."""
    for name, instance in sorted(lock.instances.items()):
        yield (
            name,
            instance.isolation,
            instance.launch,
            instance.component.manifest,
            instance.data_bindings,
        )
    for group in lock.dynamic_instances:
        yield (
            group.id,
            group.isolation,
            group.launch,
            group.component.manifest,
            group.data_bindings,
        )


def _missing_image(name: str) -> Refusal:
    return engineering(
        "image_unavailable",
        f"the launch of {name}",
        "L2 needs an image, and its component declares none",
        "build an image, set `image` in the component and pack it again",
    )


def missing_image_refusals(
    lock: Lock, manifests: Mapping[str, Manifest]
) -> tuple[Refusal, ...]:
    """Check the image declaration without selecting a backend or opening an image."""
    return tuple(
        _missing_image(name)
        for name, level, launch, digest, _ in _launches(lock)
        if level == "L2"
        and launch.launcher != PEER_LAUNCHER
        and manifests[digest].image is None
    )


def _choose(
    name: str,
    gpu: int,
    backends: list[Backend],
    request: SandboxRequest,
) -> Backend:
    """The first backend that provides L2 here for this launch; every other's reason
    goes into the refusal."""
    reasons: list[str] = []
    named = [item for item in backends if request.backend in (None, item.name)]
    if not named:
        reasons.append(f"no backend is named {request.backend}")
    for backend in named:
        availability = backend.availability()
        if "L2" not in backend.levels:
            reasons.append(f"{backend.name}: it does not provide L2")
        elif not availability.available:
            reasons.append(f"{backend.name}: {availability.reason}")
        elif gpu > 0 and not backend.capabilities().gpu:
            reasons.append(f"{backend.name}: it has no GPU capability")
        else:
            return backend
    raise _unavailable(name, reasons)


def _unavailable(name: str, reasons: list[str]) -> Refused:
    return refused(
        "isolation_unavailable",
        f"the sandbox of {name}",
        "no backend provides L2 here: " + "; ".join(reasons),
        "see the reason of each backend, name another with `--backend`, or run at"
        " `debug`",
    )


def _image_environment(store: Store, digest: str) -> dict[str, str]:
    """`Env` of the image's configuration: the only member that is used."""
    raw = (store.path_of(digest) / "config.json").read_bytes()
    document = cast(dict[str, object], parse_json_bytes(raw))
    config = cast(dict[str, object], document.get("config") or {})
    result: dict[str, str] = {}
    for item in cast(list[str], config.get("Env") or []):
        key, separator, value = item.partition("=")
        if separator:
            result[key] = value
    return result


def _image(
    store: Store,
    name: str,
    declared: ImageDecl | None,
    *,
    fetch: bool = False,
) -> str:
    """Read and validate an image, fetching it only when beginning."""
    assert declared is not None
    stopped = f"the image of {name}"
    digest = declared.digest
    if not store.has(digest):
        if declared.reference is None or not fetch:
            raise refused(
                "image_unavailable",
                stopped,
                f"{digest} is not in the image store {store.root}",
                "add it with `awere install FILE`",
            )
        name_only = declared.reference.partition("@")[0]
        try:
            pull(store, f"{name_only}@{digest}")
        except Refused as failed:
            if failed.refusals[0].code == "image_digest_mismatch":
                raise
            raise refused(
                "image_unavailable",
                stopped,
                f"{digest} cannot be fetched from {name_only}:"
                f" {failed.refusals[0].why}",
                "add it with `awere install FILE`",
            ) from None
    try:
        raw = (store.path_of(digest) / "manifest.json").read_bytes()
    except OSError:
        raw = b""
    if sha256_text(raw) != digest:
        raise refused(
            "image_digest_mismatch",
            stopped,
            f"the manifest held in the image store is not {digest}",
            f"remove it with `awere remove image {digest}` and fetch it again",
        )
    info = store.info(digest)
    if (info.os, info.architecture) != ("linux", IMAGE_ARCHITECTURE):
        raise refused(
            "image_unavailable",
            stopped,
            f"{digest} is an image for {info.os}/{info.architecture}",
            f"use an image for linux/{IMAGE_ARCHITECTURE}",
        )
    root = store.rootfs(digest)
    if root.is_symlink() or not root.is_dir():
        raise refused(
            "image_unavailable",
            stopped,
            f"{digest} has no unpacked root",
            "install the image again",
        )
    return str(root)


def _imported_data_paths(
    lock: Lock, experiment: Path, allowed: tuple[Path, ...]
) -> dict[str, Path]:
    """Resolve each path once, before inspecting any of the data directories."""
    root = Path(os.path.realpath(experiment))
    paths = {
        path
        for _, _, _, _, bindings in _launches(lock)
        for source in bindings.values()
        if isinstance(path := source.get("path"), str)
    }
    resolved = {path: Path(os.path.realpath(path)) for path in sorted(paths)}
    outside = {path for path in resolved.values() if not path.is_relative_to(root)}
    if outside:
        missing = outside - {Path(os.path.realpath(path)) for path in allowed}
        if missing:
            raise refused(
                "path_consent_required",
                "using data paths from an imported setup",
                "the setup requests data outside the experiment at "
                + ", ".join(repr(str(path)) for path in sorted(outside)),
                "if you trust these paths, add "
                + " ".join(
                    "--allow-path "
                    + (shlex.quote(str(path)) if str(path).isprintable() else "PATH")
                    for path in sorted(missing)
                )
                + " to this invocation",
            )
    return resolved


def _experimenter_mounts(
    name: str,
    bindings: Mapping[str, Mapping[str, JsonValue]],
    manifest: Manifest,
    data_pool: Path | DataPool | None,
    *,
    level: str,
    resolved_paths: Mapping[str, Path],
) -> tuple[tuple[ReadOnlyData, ...], dict[str, str], bool]:
    """Resolve declared data sources; walk every path at L2 and stated digests at debug."""
    found: list[ReadOnlyData] = []
    mutable = False
    mounts: dict[str, str] = {}
    declared = {entry.name: entry for entry in manifest.data}
    for key, item in sorted(bindings.items()):
        mount = declared[key].mount
        stopped = f"the data entry {key} of {name}"
        source = cast(Mapping[str, str], item)
        digest = source.get("digest")
        path = source.get("path")
        if path is None:
            assert digest is not None
            entry = data_entry(data_pool, digest)
            if entry is None or entry.is_symlink() or not entry.is_dir():
                raise refused(
                    "data_unavailable",
                    stopped,
                    f"{digest} is not in the experiment's data pool",
                    "add the directory with `awere install --data DIR`",
                )
            mounts[key] = str(entry.resolve())
            found.append(ReadOnlyData(mounts[key], mount))
            continue
        mutable = True
        real = resolved_paths.get(path)
        if real is None:
            real = Path(os.path.realpath(path))
        if real == Path("/") or not real.is_dir():
            raise refused(
                "data_unavailable",
                stopped,
                f"{path} is the host's root, or not a directory",
                "name a directory that holds only the data",
            )
        try:
            walked = (
                walk(real, hashed=digest is not None, check_writable=level == "L2")
                if level == "L2" or digest is not None
                else None
            )
        except SourceRefused as failed:
            raise refused(
                failed.problem.code,
                stopped,
                failed.problem.why,
                "put the data in the pool with `awere install --data DIR`, and name"
                " it by digest",
            ) from None
        except OSError as error:
            raise refused(
                "data_unavailable", stopped, str(error), "make the data readable"
            ) from None
        if digest is not None and walked != digest:
            raise refused(
                "data_mount_digest_mismatch",
                stopped,
                f"{path} has the digest {walked}, and the run spec says {digest}",
                "correct the digest, or restore the data",
            )
        mounts[key] = str(real)
        found.append(ReadOnlyData(str(real), mount))
    return tuple(found), mounts, mutable


def _verify_installed_data(
    lock: Lock, plans: dict[str, InstancePlan]
) -> tuple[tempfile.TemporaryDirectory[str], ...]:
    """Check each installed data source once before the attempt can use it."""
    verified: set[tuple[Path, str]] = set()
    copies: dict[Path, tempfile.TemporaryDirectory[str]] = {}
    replacements: dict[str, str] = {}
    for name, _, _, _, bindings in _launches(lock):
        mounts = plans[name].data_mounts
        for key, binding in bindings.items():
            if "path" in binding or key not in mounts:
                continue
            digest = cast(str, binding["digest"])
            root = Path(mounts[key])
            if (root, digest) in verified:
                continue
            stopped = f"the data entry {key} of {name}"
            try:
                actual = installed_digest(root, digest, copies=copies)
            except SourceRefused as failed:
                raise refused(
                    failed.problem.code,
                    stopped,
                    failed.problem.why,
                    "restore the data tree",
                ) from None
            except UnprotectedScratch as error:
                raise refused(
                    "data_unavailable",
                    stopped,
                    str(error),
                    "set TMPDIR to a directory you own and only you can write."
                    " Protect every directory above it too (a sticky directory such"
                    " as /tmp is accepted)",
                ) from None
            except OSError as error:
                raise refused(
                    "data_unavailable", stopped, str(error), "make the data readable"
                ) from None
            if actual != digest:
                raise refused(
                    "data_modified",
                    stopped,
                    f"the data tree {digest} was modified",
                    "restore the data tree",
                )
            verified.add((root, digest))
            if root in copies:
                replacements[str(root)] = str(
                    pool_entry(Path(copies[root].name), digest)
                )
    if replacements:
        for name, plan in plans.items():
            profile = plan.profile
            if profile is not None:
                profile = replace(
                    profile,
                    binds=tuple(
                        replace(bind, source=replacements.get(bind.source, bind.source))
                        for bind in profile.binds
                    ),
                )
            plans[name] = replace(
                plan,
                data_mounts={
                    key: replacements.get(path, path)
                    for key, path in plan.data_mounts.items()
                },
                read_only=tuple(
                    replace(item, source=replacements.get(item.source, item.source))
                    for item in plan.read_only
                ),
                profile=profile,
            )
    return tuple(copies.values())


def package_data(
    manifest: Manifest,
    bindings: Mapping[str, str] | None = None,
) -> tuple[tuple[ReadOnlyData, ...], tuple[WritableData, ...]]:
    """The package data that is bound rather than copied into the working directory:
    `ro` entries, from the attempt's unpack, and `rw` entries at an absolute mount, from
    this host's copy. A source is the entry's name until a launch knows its place."""
    read_only = tuple(
        ReadOnlyData(entry.name, entry.mount)
        for entry in manifest.data
        if entry.mode == "ro"
        and not (entry.bound and (not entry.optional or entry.name in (bindings or {})))
    )
    writable = tuple(
        WritableData(f"data-{entry.name}", entry.mount)
        for entry in manifest.data
        if entry.mode != "ro" and entry.absolute
    )
    return read_only, writable


def placeholders(
    manifest: Manifest,
    granted: Mapping[str, str],
    identities: Mapping[str, CredentialIdentity],
) -> tuple[dict[str, str], tuple[tuple[str, str], ...]]:
    """Where the launcher puts the placeholder of each granted network need before the
    host starts (S9 9.8): the variables, and the files below the working directory."""
    variables: dict[str, str] = {}
    files: list[tuple[str, str]] = []
    for name in manifest.network:
        for credential in name.credentials:
            identity = identities.get(granted.get(str(credential["name"]), ""))
            if identity is None or identity.placeholder is None:
                continue
            source = cast(Mapping[str, str], credential["placeholder"])
            if "environment" in source:
                variables[source["environment"]] = identity.placeholder
            else:
                files.append((source["file"], identity.placeholder))
    return variables, tuple(sorted(files))


def binding_variables(
    manifest: Manifest,
    network: Mapping[str, str],
    debug_data: Mapping[str, str] | None = None,
) -> dict[str, str]:
    """Serialize bindings in the namespace of the host."""
    data = (
        dict(debug_data)
        if debug_data is not None
        else {
            entry.name: in_sandbox(entry.mount)
            for entry in manifest.data
            if entry.bound
        }
    )
    return {
        "AWERE_NETWORK_BINDINGS": json.dumps(
            dict(network), sort_keys=True, separators=(",", ":")
        ),
        "AWERE_DATA_MOUNTS": json.dumps(data, sort_keys=True, separators=(",", ":")),
    }


def planned_profile(
    plan: InstancePlan, launch: LockedLaunch, manifest: Manifest
) -> SandboxProfile:
    """The profile of an instance with no attempt yet: host paths masked."""
    read_only, writable = package_data(manifest, plan.data_mounts)
    trust = MASKED if plan.trust else ""
    return sandbox_profile(
        root=plan.root,
        image=plan.image,
        directories=AttemptDirectories.masked(),
        command=host_command(launch),
        environment=component_environment(
            plan.image_environment,
            {
                **launch.environment,
                **(plan.variables or binding_variables(manifest, {})),
            },
            plan.ports,
            trust,
        ),
        ports=plan.ports,
        handover=PLANNED_HANDOVER if plan.ports else -1,
        trust=trust,
        descriptors=(0,),
        memory_mib=launch.memory_mib,
        gpu=launch.gpu,
        read_only=(*read_only, *plan.read_only),
        writable=writable,
    )


def host_command(launch: LockedLaunch) -> tuple[str, ...]:
    """The host command as a sandbox sees it. Its program lies below the bundle; a
    launch checks that against the unpacked bundle."""
    program, *arguments = launch.host
    return (f"/awere/code/{program}", *arguments)


def _boot_id() -> str:
    try:
        return Path("/proc/sys/kernel/random/boot_id").read_text().strip()
    except OSError:
        return ""


def _probe_cache(
    backend: Backend,
    profile: SandboxProfile,
    root_digest: str,
    boot: str,
    gpu_devices: tuple[str, ...] = (),
) -> Path:
    """Where a pass is kept: one file for a profile digest, a boot, a backend version, a
    suite and a probe root (S9 9.16.1). A failure is never kept."""
    availability = backend.availability()
    key = "|".join(
        (
            profile.digest(),
            boot,
            backend.name,
            availability.version,
            suite_digest(),
            root_digest,
            # The invoker's CUDA_VISIBLE_DEVICES can change outside the profile.
            *gpu_devices,
        )
    )
    name = hashlib.sha256(key.encode()).hexdigest()
    return store_path().with_name("probes") / name


def _check_core_limit(profile: SandboxProfile, name: str) -> None:
    """A host whose hard core limit is below the profile's is refused before the cache is
    read: the sandbox inherits the limit and cannot raise it, and at 0 a crash in a
    component starts the host's `core_pattern` helper. The probe fails on it as well, but a
    pass kept from another process would hide it."""
    wanted = profile.rlimits.get("core")
    hard = resource.getrlimit(resource.RLIMIT_CORE)[1]
    if wanted is None or hard == resource.RLIM_INFINITY or hard >= wanted:
        return
    raise refused(
        "probe_failed",
        f"the sandbox of {name}",
        f"this process has a hard limit RLIMIT_CORE of {hard}, below the profile's {wanted}"
        " (soft and hard); a sandbox cannot raise it, and with 0 a crash in a component"
        " starts the host's core_pattern helper",
        "start the framework where the hard RLIMIT_CORE is at least 1 or unlimited: only"
        " a parent can set it (login limits in `limits.conf`, `LimitCORE=infinity` for"
        " a service)",
    )


def _check_limits(profile: SandboxProfile, name: str) -> None:
    stopped = f"the sandbox of {name}"
    _check_core_limit(profile, name)
    for limit, value in profile.rlimits.items():
        hard = resource.getrlimit(RLIMITS[limit])[1]
        if hard != resource.RLIM_INFINITY and hard < value:
            raise refused(
                "probe_failed",
                stopped,
                f"hard RLIMIT_{limit.upper()} of {hard} below the profile's {value}",
                "start the framework with adequate hard limits",
            )


def _preflight(
    backend: Backend,
    profile: SandboxProfile,
    directory: Path,
    name: str,
    accept_probe_failure: tuple[str, ...] = (),
    gpu_devices: tuple[str, ...] = (),
) -> ProbeOutcome:
    """Run the probe suite on this profile, unless this boot has passed it already, and
    return the probe root and any accepted failures.

    The suite tests the projection defined in S9 9.16.1 on the probe root.
    Admission and caching use the full launch profile."""
    stopped = f"the sandbox of {name}"
    _check_limits(profile, name)
    try:
        root = probe_root()
    except ProbeRootError as error:
        raise refused(
            "probe_failed",
            stopped,
            f"the probes cannot run: {error}",
            "see the reason; `--backend` names another backend",
        ) from None
    boot = _boot_id()
    kept = (
        _probe_cache(backend, profile, root.digest, boot, gpu_devices) if boot else None
    )
    if kept is not None:
        try:
            saved = kept.read_text().split()
            if len(saved) == 1 and not profile.gpu and int(saved[0]) > 0:
                return ProbeOutcome(root.digest)
            if (
                profile.gpu
                and len(saved) == 2
                and int(saved[0]) > 0
                and is_digest(saved[1])
            ):
                return ProbeOutcome(root.digest, gpu_mounts_digest=saved[1])
        except (OSError, ValueError):
            pass
    results = run_suite(backend, profile, root, directory)
    incomplete = next((result for result in results if result.incomplete), None)
    if not results or incomplete:
        why = incomplete.line() if incomplete else "empty result inventory"
        raise refused(
            "probe_failed",
            stopped,
            f"incomplete probe suite: {why}",
            "repair the probe setup and run again",
        )
    failed = [result for result in results if not result.passed]
    unaccepted = [result for result in failed if result.id not in accept_probe_failure]
    if unaccepted:
        shown = "; ".join(result.line() for result in failed[:5])
        more = f" (and {len(failed) - 5} more)" if len(failed) > 5 else ""
        raise refused(
            "probe_failed",
            stopped,
            f"the profile {profile.digest()} failed {len(failed)} of {len(results)}"
            f" probes: {shown}{more}",
            "see `awere containment check` for every probe; `--backend` names another"
            " backend",
        )
    digest = canonical_digest(gpu_mount_paths(results)) if profile.gpu else None
    if failed:
        identifiers = tuple(sorted({result.id for result in failed}))
        return ProbeOutcome(root.digest, identifiers, identifiers, digest)
    outcome = ProbeOutcome(root.digest, gpu_mounts_digest=digest)
    if kept is None:
        return outcome
    try:
        kept.parent.mkdir(parents=True, exist_ok=True)
        temporary = kept.with_suffix(f".{os.getpid()}")
        inventory = f" {digest}" if digest else ""
        temporary.write_text(f"{len(results)}{inventory}\n")
        temporary.replace(kept)
    except OSError:
        pass  # a pass that is not kept is run again
    return outcome


def _check_places(name: str, plan: InstancePlan, profile: SandboxProfile) -> None:
    """Keep mounts apart and, when the image is present, check their targets."""
    targets = sorted(
        (bind.target for bind in profile.binds[4:]), key=lambda path: path.split("/")
    )
    stopped = f"the data mounts of {name}"
    for inner, outer in zip(targets[1:], targets):
        if inner == outer or inner.startswith(outer + "/"):
            raise refused(
                "data_mount_unsupported",
                stopped,
                f"the mount {inner} lies at or inside the mount {outer}",
                "keep the package's and the experimenter's mounts apart",
            )
    if not plan.root:
        return
    for bind in profile.layout_binds()[4:]:
        target = bind.target
        if target.startswith("/awere/"):
            continue
        try:
            image_place(plan.root, target)
        except CommandRefused as error:
            raise refused(
                "data_mount_unsupported",
                stopped,
                f"the mount {target} cannot be made: {error}",
                "choose a mount that the image does not hold as a link or a file",
            ) from None


def _check_command(
    name: str, backend: Backend, profile: SandboxProfile
) -> SandboxCommand:
    """What the chosen backend cannot express is refused here and not at a launch."""
    try:
        if profile.rlimits.get("as", 0) > INTEGER_MAX:
            raise CommandRefused("memory_mib exceeds the profile's 64-bit byte limit")
        return backend.command(profile)
    except CommandRefused as error:
        raise refused(
            "isolation_unavailable",
            f"the sandbox of {name}",
            f"{backend.name}: {error}",
            error.fix or "see the reason, or name another backend with `--backend`",
        ) from None


def _record(
    plans: Mapping[str, InstancePlan],
    profiles: Mapping[str, SandboxProfile],
    probed: str | None,
    outcomes: Mapping[str, ProbeOutcome],
    commands: Mapping[str, SandboxCommand],
) -> dict[str, JsonValue]:
    """`containment` of `run.attempt_started` (S9 9.16.2)."""
    instances: dict[str, JsonValue] = {}
    backends: dict[str, JsonValue] = {}
    results: dict[str, JsonValue] = {}
    for name, plan in sorted(plans.items()):
        if plan.backend is None:
            instances[name] = {"level": plan.level}
            continue
        profile = profiles[name]
        entry: dict[str, JsonValue] = {
            "level": plan.level,
            "backend": plan.backend.name,
            "profile": profile.digest(),
            "image": plan.image,
            "preset": "offline",
        }
        availability = plan.backend.availability()
        backends[plan.backend.name] = {
            "version": availability.version,
            "kernel": availability.kernel,
            "lsm": list(availability.lsm),
        }
        outcome = outcomes[profile.digest()]
        if profile.gpu:
            entry["devices"] = [dict(device) for device in commands[name].devices]
            entry["gpu_mounts_digest"] = outcome.gpu_mounts_digest
        instances[name] = entry
        results[profile.digest()] = "failed" if outcome.failed else "passed"
    return {
        "instances": instances,
        "backends": backends,
        "probes": {
            "suite": suite_digest(),
            **({"image": probed} if probed else {}),
            "profile_results": results,
            **(
                {
                    "failed": {
                        digest: list(outcome.failed)
                        for digest, outcome in sorted(outcomes.items())
                        if outcome.failed
                    },
                    "accepted": {
                        digest: list(outcome.accepted)
                        for digest, outcome in sorted(outcomes.items())
                        if outcome.accepted
                    },
                }
                if any(outcome.failed for outcome in outcomes.values())
                else {}
            ),
        }
        if results
        else {},
        "resources": "rlimit" if results else "none",
        "network": None,
    }


class LaunchNetwork(Protocol):
    """The host-visible part of the resolved network, before the mediator starts."""

    def listeners(self, source: str) -> tuple[int, ...]: ...
    def terminates(self) -> bool: ...


@dataclass(frozen=True, slots=True)
class PreparedContainment:
    plans: dict[str, InstancePlan | PendingImage]
    tags: tuple[str, ...]
    backends: list[Backend]

    def fetch_images(self) -> None:
        for name, plan in self.plans.items():
            if isinstance(plan, PendingImage):
                self.plans[name] = plan.fetch()


@dataclass(frozen=True, slots=True)
class PendingImage:
    digest: str
    fetch: Callable[[], InstancePlan]


def _image_plan(
    store: Store,
    name: str,
    declared: ImageDecl,
    plan: InstancePlan,
    profile_for: Callable[[InstancePlan], SandboxProfile],
    *,
    check_places: bool = False,
    allow_image_pull: bool = True,
) -> InstancePlan | PendingImage:
    def checked(*, fetch: bool) -> InstancePlan:
        resolved = replace(
            plan,
            root=_image(store, name, declared, fetch=fetch),
            image_environment=_image_environment(store, declared.digest),
        )
        profile = profile_for(resolved)
        if check_places:
            _check_places(name, resolved, profile)
        _check_limits(profile, name)
        return replace(resolved, profile=profile)

    if store.has(declared.digest) or declared.reference is None:
        return checked(fetch=False)
    if not allow_image_pull:
        reference = f"{declared.reference.partition('@')[0]}@{declared.digest}"
        registry = parse_reference(reference).registry_host
        raise refused(
            "image_install_required",
            f"the image of {name}",
            f"the imported setup needs {declared.digest} from {registry},"
            " and the image is not installed",
            f"run `awere install {shlex.quote(reference)}` and try again",
        )
    profile = profile_for(plan)
    if check_places:
        _check_places(name, plan, profile)
    _check_limits(profile, name)
    return PendingImage(declared.digest, lambda: checked(fetch=True))


def check_probe_options(request: SandboxRequest) -> None:
    for probe in request.accept_probe_failure:
        group, _, name = probe.partition("/")
        if group not in GROUPS or not name.strip() or not name.isprintable():
            raise refused(
                "option_invalid",
                f"accepting probe failure {probe!r}",
                "the value is not a containment probe id",
                "copy the probe id from `awere containment check`",
            )


def _check_backend(
    name: str, gpu: int, backends: list[Backend], request: SandboxRequest
) -> None:
    candidates = [b for b in backends if request.backend in (None, b.name)]
    if any("L2" in b.levels and (not gpu or b.capabilities().gpu) for b in candidates):
        return
    reasons = [
        f"{b.name}: it does not provide L2"
        if "L2" not in b.levels
        else f"{b.name}: it has no GPU capability"
        for b in candidates
    ] or [f"no backend is named {request.backend}"]
    raise _unavailable(name, reasons)


def prepare_containment(
    lock: Lock,
    manifests: Mapping[str, Manifest],
    request: SandboxRequest,
    *,
    images: Store | None = None,
    data_pool: Path | DataPool | None = None,
    imported_experiment: Path | None = None,
    allow_path: tuple[Path, ...] = (),
    network: LaunchNetwork | None = None,
    backends: tuple[Callable[[], Backend], ...] | None = None,
) -> PreparedContainment:
    """Resolve mounts, installed images and profiles without downloading or probing."""
    resolved_paths = (
        {}
        if imported_experiment is None
        else _imported_data_paths(lock, imported_experiment, allow_path)
    )
    store = images or Store()
    made = [make() for make in (backends or BACKENDS)]
    if request.backend is not None and not any(
        request.backend == backend.name and "L2" in backend.levels for backend in made
    ):
        _check_backend("the attempt", 0, made, request)

    plans: dict[str, InstancePlan | PendingImage] = {}
    tags: list[str] = []
    uses = {**lock.instances, **{group.id: group for group in lock.dynamic_instances}}
    has_ca = network is not None and network.terminates()
    for name, level, launch, digest, bindings in _launches(lock):
        manifest = manifests[digest]
        if launch.launcher == PEER_LAUNCHER:
            # A stand-in of the conformance suite runs in this process, like the framework.
            plans[name] = InstancePlan(PEER_LEVEL)
            continue
        read_only, data_mounts, mutable = _experimenter_mounts(
            name,
            bindings,
            manifest,
            data_pool,
            level=level,
            resolved_paths=resolved_paths,
        )
        if mutable:
            tags.append(MUTABLE_TAG)
        if level != "L2":
            if manifest.image is not None:
                if not request.allow_environment_mismatch:
                    raise refused(
                        "image_without_sandbox",
                        f"the launch of {name}",
                        f"its component declares the image {manifest.image.digest},"
                        " and `debug` has no sandbox to run it in",
                        "run it at L2, or accept the machine's environment with"
                        " `--allow-environment-mismatch`",
                    )
                tags.append(MISMATCH_TAG)
            tags.append(DEBUG_MODE_TAG)
            plans[name] = InstancePlan(
                level, read_only=read_only, data_mounts=data_mounts
            )
            continue
        if manifest.image is None:
            raise Refused(_missing_image(name))
        _check_backend(name, launch.gpu, made, request)
        use = uses[name]
        variables, files = placeholders(
            manifest, use.credentials, lock.credential_identities
        )
        variables.update(binding_variables(manifest, use.network_bindings))
        ports = network.listeners(name) if network is not None else ()
        if bool(use.network) != bool(ports):
            raise ValueError(
                f"{name}: the resolved network does not match the route grants"
            )
        plan = InstancePlan(
            level,
            image=manifest.image.digest,
            read_only=read_only,
            data_mounts=data_mounts,
            variables=variables,
            placeholder_files=files,
            ports=ports,
            trust=bool(ports and has_ca),
        )
        plans[name] = _image_plan(
            store,
            name,
            manifest.image,
            plan,
            partial(planned_profile, launch=launch, manifest=manifest),
            check_places=True,
            allow_image_pull=imported_experiment is None,
        )
    return PreparedContainment(plans, tuple(tags), made)


def begin_containment(
    lock: Lock,
    request: SandboxRequest,
    directory: Path,
    prepared: PreparedContainment,
) -> ContainmentPlan:
    prepared.fetch_images()
    plans = {
        name: plan
        for name, plan in prepared.plans.items()
        if isinstance(plan, InstancePlan)
    }
    copies = _verify_installed_data(lock, plans)
    profiles = {
        name: plan.profile for name, plan in plans.items() if plan.profile is not None
    }
    tags = list(prepared.tags)
    commands = {}
    for name, profile in profiles.items():
        backend = _choose(name, profile.gpu, prepared.backends, request)
        commands[name] = _check_command(name, backend, profile)
        plans[name] = replace(plans[name], backend=backend)
    probed: str | None = None
    outcomes: dict[str, ProbeOutcome] = {}
    if profiles:
        directory.mkdir(parents=True, exist_ok=True)
        tried: set[str] = set()
        for name, profile in profiles.items():
            backend = plans[name].backend
            assert backend is not None
            key = f"{backend.name} {profile.digest()}"
            if key not in tried:
                tried.add(key)
                outcome = _preflight(
                    backend,
                    profile,
                    directory,
                    name,
                    request.accept_probe_failure,
                    commands[name].gpu_devices,
                )
                outcomes[profile.digest()] = outcome
                probed = outcome.image
                tags.extend(probe_failure_tag(probe) for probe in outcome.accepted)
    record = _record(plans, profiles, probed, outcomes, commands)
    tags += _network(lock, record)
    return ContainmentPlan(plans, record, tuple(dict.fromkeys(tags)), copies)


def plan_containment(
    lock: Lock,
    manifests: Mapping[str, Manifest],
    request: SandboxRequest,
    directory: Path,
    *,
    images: Store | None = None,
    data_pool: Path | DataPool | None = None,
    network: LaunchNetwork | None = None,
    backends: tuple[Callable[[], Backend], ...] | None = None,
) -> ContainmentPlan:
    """Plan an attempt on this machine, in the run directory `directory`.

    Raises:
        Refused: the requested containment cannot be provided.
    """
    prepared = prepare_containment(
        lock,
        manifests,
        request,
        images=images,
        data_pool=data_pool,
        network=network,
        backends=backends,
    )
    return begin_containment(lock, request, directory, prepared)


PLANNED_HANDOVER = 3
"""The hand-over socket of a planned package profile: a launch has its own number,
which no digest sees."""


def package_planned_profile(
    plan: InstancePlan, manifest: NetworkPackage
) -> SandboxProfile:
    """The package's resolved listeners and CA with host paths masked."""
    return package_profile(
        root=plan.root,
        image=plan.image,
        image_environment=plan.image_environment,
        start=manifest.start,
        sockets=manifest.concurrency,
        directories=AttemptDirectories.masked(),
        handover=PLANNED_HANDOVER,
        ports=plan.ports,
        proxy_port=PROXY_PORT,
        trust=MASKED if plan.trust else "",
    )


def plan_package(
    key: str,
    manifest: NetworkPackage,
    request: SandboxRequest,
    directory: Path,
    *,
    ports: tuple[int, ...] = (),
    trust: bool = False,
    images: Store | None = None,
    allow_image_pull: bool = True,
    backends: tuple[Callable[[], Backend], ...] | None = None,
) -> InstancePlan:
    """What a network package gets: L2 with its image, whatever the run's isolation
    (S9 9.6.9 item 1), on the first backend that provides it here, with the guards of
    an instance's sandbox: the core limit, the command and the probes, which make their
    scratch directories in `directory`. The record of the attempt does not name it yet,
    so no probe failure is accepted.

    Raises:
        Refused: no backend provides L2, the image is not available, or a guard
            refuses.
    """
    made = [make() for make in (backends or BACKENDS)]
    plan = prepare_package(
        key,
        manifest,
        request,
        ports=ports,
        trust=trust,
        images=images,
        backends=made,
        allow_image_pull=allow_image_pull,
    )
    if isinstance(plan, PendingImage):
        plan = plan.fetch()
    profile = plan.profile
    assert profile is not None
    name = f"network package {key}"
    backend = _choose(name, 0, made, request)
    _check_command(name, backend, profile)
    directory.mkdir(parents=True, exist_ok=True)
    _preflight(backend, profile, directory, name, ())
    return replace(plan, backend=backend)


def prepare_package(
    key: str,
    manifest: NetworkPackage,
    request: SandboxRequest,
    *,
    ports: tuple[int, ...] = (),
    trust: bool = False,
    images: Store | None = None,
    backends: list[Backend],
    allow_image_pull: bool = True,
) -> InstancePlan | PendingImage:
    store = images or Store()
    name = f"network package {key}"
    _check_backend(name, 0, backends, request)
    plan = InstancePlan(
        "L2",
        image=manifest.image.digest,
        ports=ports,
        trust=trust,
    )
    return _image_plan(
        store,
        name,
        manifest.image,
        plan,
        partial(package_planned_profile, manifest=manifest),
        allow_image_pull=allow_image_pull,
    )


def _network(lock: Lock, record: dict[str, JsonValue]) -> list[str]:
    """The preset and the tags of each instance with routes (S9 9.7.3), and
    `network` `{"route": "proxy"}` for an attempt with routes (9.16.2); the identifiers
    of those tags for the run's tags."""
    routes = lock.network.get("routes", {})
    grants = {
        name: instance.network
        for name, instance in lock.instances.items()
        if instance.network
    } | {group.id: group.network for group in lock.dynamic_instances if group.network}
    if not grants or not isinstance(routes, Mapping):
        return []
    record["network"] = {"route": "proxy"}
    credentialed = {
        name: bool(instance.credentials) for name, instance in lock.instances.items()
    } | {group.id: bool(group.credentials) for group in lock.dynamic_instances}
    instances = cast(dict[str, dict[str, JsonValue]], record["instances"])
    found: list[str] = []
    if all(
        use.isolation == "debug"
        for use in [*lock.instances.values(), *lock.dynamic_instances]
        if use.network
    ):
        found.append("mediator_unconfined")
    for name, (preset, tags) in presets(
        cast(Mapping[str, Mapping[str, object]], routes), grants, credentialed
    ).items():
        entry = instances.get(name)
        if entry is None:
            continue
        entry["preset"] = preset
        if tags:
            entry["tags"] = cast(JsonValue, tags)
            found += [cast(str, tag["tag"]) for tag in tags]
    return sorted(set(found))


__all__ = [
    "BACKENDS",
    "ContainmentPlan",
    "InstancePlan",
    "SandboxRequest",
    "in_sandbox",
    "plan_containment",
    "plan_package",
]
