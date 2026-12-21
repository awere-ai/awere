"""Dependency roots of held run locks and the experiment index."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field

from awere.experiment.index import Index
from awere.lock.lock import Lock


@dataclass
class Dependencies:
    packages: set[str] = field(default_factory=set)
    data: set[str] = field(default_factory=set)
    schemas: set[tuple[str, str]] = field(default_factory=set)
    externals: set[tuple[str, str]] = field(default_factory=set)


def dependencies(locks: Iterable[Lock]) -> Dependencies:
    """Walk every dependency recorded in the supplied locks."""
    found = Dependencies()
    for lock in locks:
        subjects = [
            *lock.instances.items(),
            *((group.id, group) for group in lock.dynamic_instances),
        ]
        for subject, entry in subjects:
            found.packages.add(entry.component.package_digest)
            for name, source in entry.data_bindings.items():
                if "path" in source:
                    found.externals.add((subject, name))
                digest = source.get("digest")
                if isinstance(digest, str):
                    found.data.add(digest)
        found.schemas.update(lock.schemas.items())
        packages = lock.network.get("packages")
        if isinstance(packages, Mapping):
            for package in packages.values():
                if isinstance(package, Mapping) and isinstance(
                    package.get("package"), str
                ):
                    found.packages.add(str(package["package"]))
    return found


def index_dependencies(index: Index) -> Dependencies:
    """Collect component and named data digests kept by the index."""
    return Dependencies(
        index.package_digests(),
        {digest for digest, row in index.data.items() if row.names},
    )
