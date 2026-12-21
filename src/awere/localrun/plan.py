"""Planning for local runs, and the lock's scheduling view.

- `plan_run` plans a run spec document into a lock, resolving its components and
  schemas with a `PackageResolver` (`awere.localrun.component_pool`).
- `scheduler_spec` is the scheduler's view of a lock (S4 4.4, S6 6.3.2):
  instances, connections, groups of dynamic instances (S3 3.8) and planned
  injections (S10 10.9), at the lock's timebase.
- `run_policy` is the run-control policy of a lock (S10).
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
from typing import cast

from awere.attempt.lockspec import port_kinds, scheduler_spec
from awere.attempt.policy import RunPolicy, policy_from_lock
from awere.base.canonical import JsonValue
from awere.base.lock.manifest import Manifest
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.localrun.component_pool import (
    INSTALL_FIX,
    MANIFEST_FILE,
    PackageResolver,
    PoolError,
)
from awere.lock.lock import Lock
from awere.lock.planning import PlanResult, plan
from awere.lock.resolver import CURRENT_SUPPORT, FrameworkSupport
from awere.lock.runspec import RunSpec as PlanSpec
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.version import __version__

__all__ = [
    "MANIFEST_FILE",
    "PackageResolver",
    "PlanRefused",
    "commit_components",
    "lock_manifests",
    "plan_run",
    "port_kinds",
    "release_support",
    "run_policy",
    "scheduler_spec",
]


class PlanRefused(Refused):
    """Planning refused the run spec; `refusals` say why."""

    def __init__(self, refusals: tuple[Refusal, ...]) -> None:
        super().__init__(*refusals)

    def __reduce__(self) -> tuple[object, ...]:
        return type(self), (self.refusals,), self.__dict__


def release_support() -> FrameworkSupport:
    """What this release implements (Architecture §6), with its core version (S5 5.15)."""
    return replace(
        CURRENT_SUPPORT,
        framework_version=__version__,
        mediator_confined=landlock_abi() >= MINIMUM_ABI,
    )


def plan_run(
    document: object,
    resolver: PackageResolver,
    *,
    seed: int | None = None,
    internal_launchers: bool = False,
) -> PlanResult:
    """Plan a run spec document; `seed` fixes the same-instant seed if the spec has none.
    `internal_launchers` is for the conformance suite alone (`launcher_internal`)."""
    spec = PlanSpec.from_document(cast(JsonValue, document))
    return plan(
        spec,
        resolver,
        support=release_support(),
        seed_source=None if seed is None else (lambda: seed),
        internal_launchers=internal_launchers,
    )


def commit_components(resolver: PackageResolver) -> None:
    """Copy the packages of an accepted plan into the component pool.

    Raises:
        Refused: a package changed since it was planned, or the pool cannot take it.
    """
    try:
        resolver.commit()
    except PoolError as error:
        modified = error.code == "package_modified"
        kind = RefusalClass.VALIDITY if modified else RefusalClass.ENGINEERING
        raise Refused(
            Refusal(
                error.code, "use of the run's components", error.why, error.fix, kind
            )
        ) from None


def lock_manifests(
    lock: Lock, resolver: PackageResolver, *, publish: bool = True
) -> dict[str, Manifest]:
    """The manifests of a lock's instances and dynamic-instance groups, by manifest digest.

    Raises:
        Refused: a package the lock names is not in the component pool.
    """
    components = {i.component for i in lock.instances.values()} | {
        p.component for p in lock.dynamic_instances
    }
    resolver.locate({component.package_digest for component in components})
    if publish:
        commit_components(resolver)
    missing = sorted(
        {
            f"{name} ({instance.component.package_digest})"
            for name, instance in lock.instances.items()
            if resolver.directory_of(instance.component.package_digest) is None
        }
        | {
            f"{group.id} ({group.component.package_digest})"
            for group in lock.dynamic_instances
            if resolver.directory_of(group.component.package_digest) is None
        }
    )
    if missing:
        raise Refused(
            Refusal(
                "component_not_found",
                "use of the run's components",
                "these packages are not in the experiment's component pool: "
                + ", ".join(missing),
                f"install each missing package version: `{INSTALL_FIX}`",
                RefusalClass.ENGINEERING,
            )
        )
    return {
        component.manifest: resolver.manifest(component.manifest)
        for component in sorted(components, key=lambda c: c.manifest)
    }


def run_policy(lock: Lock, manifests: Mapping[str, Manifest]) -> RunPolicy:
    """The run-control policy of a lock (S10); `manifests` by manifest digest."""
    return policy_from_lock(lock, manifests)


# Lock to scheduler: `awere.attempt.lockspec` (S7B 7B.8.1).
