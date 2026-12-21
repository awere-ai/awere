"""Where a run's components come from: an experiment's component pool.

A run spec names a component by path, relative to the spec's directory, or by
package digest. A path is copied into the pool (`awere.localrun.component_pool`);
a digest must already be there. Restore, derive and rerun open the packages of the
lock by digest, from the pool only. Nothing is searched, installed or downloaded.
"""

from __future__ import annotations

from pathlib import Path

from awere.attempt.changes import Rebind
from awere.base.canonical import parse_json_bytes
from awere.base.lock.manifest import manifest_digest
from awere.base.refusal import RefusalClass
from awere.base.refusing import refuse
from awere.localrun.component_pool import (
    MANIFEST_FILE,
    ComponentPool,
    PackageResolver,
    PoolError,
)
from awere.lock.lock import Lock
from awere.lock.resolver import ResolutionError
from awere.package.inspection import INSTALL_FIX

type PoolLike = ComponentPool | Path | str | None
"""A component pool, or the `components/` directory of an experiment directory; None
plans without one (components by path only, in place)."""


def pool_of(pool: PoolLike) -> ComponentPool | None:
    """The component pool `pool` names."""
    if pool is None or isinstance(pool, ComponentPool):
        return pool
    return ComponentPool(Path(pool))


def resolver_for(pool: PoolLike, base: Path | str | None = None) -> PackageResolver:
    """A fresh resolver over `pool`, with component paths relative to `base`."""
    return PackageResolver(pool_of(pool), None if base is None else Path(base))


def rebind(
    resolver: PackageResolver, instance: str, component: Path | str, lock: Lock
) -> Rebind:
    """The run layer's rebind of `instance` of the run with `lock` to the package
    directory or package digest `component`: a directory is copied into the pool,
    a digest must be in it."""
    current = lock.instances.get(instance)
    if current is None:
        refuse(
            "instance_unknown",
            f"rebind of {instance}",
            "the run's lock has no such instance",
            "name one of: " + ", ".join(sorted(lock.instances)),
        )
    text = str(component)
    resolver.locate({current.component.package_digest})
    try:
        previous = resolver.manifest(current.component.manifest)
    except KeyError:
        refuse(
            "component_not_found",
            f"rebind of {instance}",
            f"the package of the version it runs now ({current.component.package_digest}) "
            "is not in the component pool",
            f"install that package version: `{INSTALL_FIX}`",
        )
    if text.startswith("sha256:"):
        try:
            directory = resolver.pooled(text)
        except PoolError as error:
            refuse(
                error.code,
                f"rebind of {instance} to {text}",
                error.why,
                error.fix,
                RefusalClass.VALIDITY,
            )
        if directory is None:
            refuse(
                "component_not_found",
                f"rebind of {instance} to {text}",
                "no package with this package digest is in the component pool",
                f"install it (`{INSTALL_FIX}`), or name its package directory",
            )
        resolved = resolver.register(directory, text)
    else:
        directory = Path(component)
        if not (directory / MANIFEST_FILE).is_file():
            refuse(
                "component_not_found",
                f"rebind of {instance} to {component}",
                f"{directory} has no {MANIFEST_FILE}",
                "name a package directory or the package digest of a pool package",
            )
        try:
            resolved = resolver.add(directory)
        except ResolutionError as error:
            refuse(
                "component_not_found",
                f"rebind of {instance} to {component}",
                str(error),
                "name a package directory or the package digest of a pool package",
            )
        found = resolver.directory_of(resolved.package_digest)
        assert found is not None
        directory = found
    document = parse_json_bytes((directory / MANIFEST_FILE).read_bytes())
    return Rebind(
        instance,
        resolved.package_digest,
        manifest_digest(document),
        resolver.manifest(manifest_digest(document)),
        previous,
    )
