"""The network packages of a local attempt (spec S9 9.6.9): which start, their start in
sandboxes of their own, their pools and readiness, a cut, and their end.

Planning starts only the packages that a live route needs: a route to the package in
source mode `live`. Each starts before any host, from
the kept trees of the start checkpoint on a restore, gets its pool handed to the broker
and its listeners to the parsing process, and must answer its readiness within its
timeout (`package_not_ready` otherwise, a launch failure). A package that exits later
makes its routes fail (`package_lost`). At a cut every package is stopped, the parsing
process gives the requests that may repeat at startup, each `keep` is copied, and every
package continues: the checkpoint's `packages` member.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, cast

from awere.attempt.store import cited_object_doc, cited_object_from
from awere.base.lock.netpackage import NetworkPackage, read_network_package
from awere.base.refusal import Refusal, Refused
from awere.base.refusing import engineering
from awere.directories.tree import DirectoryRefused, Publisher
from awere.launch.interface import LaunchFailure
from awere.launch.netpackage import PackageLaunch, RunningPackage, start_package
from awere.lock.lock import Lock
from awere.network.attempt import NetworkAttempt
from awere.network.mediator import MediatorLost
from awere.sandbox.planning import SandboxRequest, plan_package
from awere.values.storage import ObjectStore

if TYPE_CHECKING:
    from awere.localrun.hosts import ProcessHosts


def selected(lock: Lock) -> dict[str, str]:
    """The package digest of each selected package, by key."""
    packages = lock.network.get("packages", {})
    assert isinstance(packages, Mapping)
    return {
        str(key): str(cast(Mapping[str, object], item)["package"])
        for key, item in sorted(packages.items())
    }


def package_ports(lock: Lock, resolver: object) -> dict[str, tuple[int, ...]]:
    """The declared ports of each selected package, its manifest read from the pool."""
    resolve = getattr(resolver, "network_package", None)
    if resolve is None:
        return {}
    return {
        key: tuple(item.port for item in read_network_package(resolve(digest)).ports)
        for key, digest in selected(lock).items()
    }


def package_models(
    lock: Lock, resolver: object
) -> dict[str, tuple[str, tuple[int, str, Mapping[str, object]] | None]]:
    """The digest of each selected package and, for a latency model, its duration
    interface: port, path and parameter defaults (S4 4.5.7 item 3)."""
    resolve = getattr(resolver, "network_package", None)
    if resolve is None:
        return {}
    found: dict[str, tuple[str, tuple[int, str, Mapping[str, object]] | None]] = {}
    for key, digest in selected(lock).items():
        interface = read_network_package(resolve(digest)).duration
        found[key] = (
            digest,
            None
            if interface is None
            else (interface.port, interface.path, interface.parameters),
        )
    return found


def needed(lock: Lock, modes: Mapping[str, str]) -> list[str]:
    """The packages that a live route needs (S9 9.6.9 item 4), and every latency
    model a route names, since a reply served again may need its duration."""
    routes = lock.network.get("routes", {})
    assert isinstance(routes, Mapping)
    found = set()
    for key, route in routes.items():
        source = route.get("duration_source") if isinstance(route, Mapping) else None
        model = source.get("model") if isinstance(source, Mapping) else None
        if isinstance(model, Mapping):
            found.add(str(model["package"]))
        target = route.get("target") if isinstance(route, Mapping) else None
        if not isinstance(target, Mapping) or "package" not in target:
            continue
        if modes.get(str(key), "live") == "live":
            found.add(str(target["package"]))
    return sorted(found)


@dataclass
class PackageRunner:
    hosts: ProcessHosts
    lock: Lock
    request: SandboxRequest
    base: Path
    """Where the packages' attempt directories are made."""
    manifests: dict[str, NetworkPackage] = field(default_factory=dict)
    running: dict[str, RunningPackage] = field(default_factory=dict)
    watchers: list[asyncio.Task[None]] = field(default_factory=list)
    closing: bool = False
    objects: ObjectStore | None = None
    network: NetworkAttempt | None = None
    allow_image_pull: bool = True

    def manifest(self, key: str) -> NetworkPackage:
        known = self.manifests.get(key)
        if known is None:
            digest = selected(self.lock)[key]
            resolve = getattr(self.hosts.resolver, "network_package")
            known = read_network_package(resolve(digest))
            self.manifests[key] = known
        return known

    async def start(
        self,
        network: NetworkAttempt,
        kept: Mapping[str, object],
        objects: ObjectStore | None = None,
    ) -> tuple[str, Refusal] | None:
        """Start the packages a live route needs; the package and refusal of the first
        that cannot start or does not get ready."""
        self.objects = objects
        self.network = network
        keys = needed(self.lock, network.modes)
        digests = selected(self.lock)
        launches: list[PackageLaunch] = []
        for key in keys:
            try:
                launches.append(await self._launch(network, key, digests[key], kept))
            except Refused as refused:
                return key, refused.refusals[0]
            except LaunchFailure as failure:
                return key, failure.refusal
            except (OSError, ValueError) as error:
                return key, engineering(
                    "package_unreadable",
                    f"the network package {key}",
                    f"the package cannot be read: {error}",
                    "install the package again",
                )
        started = await asyncio.gather(
            *(start_package(item, self.base, objects) for item in launches),
            return_exceptions=True,
        )
        failure: tuple[str, Refusal] | None = None
        for launch, outcome in zip(launches, started, strict=True):
            if isinstance(outcome, RunningPackage):
                self.running[launch.key] = outcome
            elif isinstance(outcome, LaunchFailure) and failure is None:
                failure = (launch.key, outcome.refusal)
            elif isinstance(outcome, BaseException) and failure is None:
                raise outcome
        if failure is not None:
            return failure
        for key, running in sorted(self.running.items()):
            if running.listeners:
                await network.listen(key, running.listeners)
                await network.open_package(key)
            await network.pool(key, running.pool)
            running.pool = []
            self.watchers.append(asyncio.create_task(self._watch(network, running)))
        for key, running in sorted(self.running.items()):
            readiness = running.manifest.readiness
            state = await network.wait_ready(
                key, readiness.port, readiness.path, float(readiness.timeout)
            )
            if state != "ready":
                tail = running.tail()
                return key, engineering(
                    "package_not_ready",
                    f"the network package {key}",
                    f"it did not answer {readiness.path} on port {readiness.port} with"
                    f" a 2xx status within {readiness.timeout} s ({state})"
                    + (f"; its standard error ends: {tail[-400:]}" if tail else ""),
                    "check that `start` serves the readiness path, or raise its"
                    " timeout",
                )
        return None

    async def _launch(
        self,
        network: NetworkAttempt,
        key: str,
        digest: str,
        kept: Mapping[str, object],
    ) -> PackageLaunch:
        manifest = self.manifest(key)
        listeners = network.listeners(key) if network.serves(key) else ()
        trust = network.ca if listeners else ""
        plan = await asyncio.to_thread(
            plan_package,
            key,
            manifest,
            self.request,
            self.base,
            ports=listeners,
            trust=bool(trust),
            allow_image_pull=self.allow_image_pull,
        )
        bundle, _ = await self.hosts._bundle(digest)  # noqa: SLF001 - the attempt's unpack
        assert plan.backend is not None
        trees = {}
        own = kept.get(key)
        if isinstance(own, Mapping):
            directories = own.get("directories", {})
            assert isinstance(directories, Mapping)
            trees = {
                str(path): cited_object_from(tree)
                for path, tree in directories.items()
                if path in manifest.keep
            }
        return PackageLaunch(
            key,
            manifest,
            bundle,
            plan.backend,
            plan.root,
            plan.image,
            plan.image_environment,
            listeners,
            trust,
            trees,
            plan.profile,
        )

    async def _watch(self, network: NetworkAttempt, running: RunningPackage) -> None:
        await running.process.wait()
        if not self.closing:
            with contextlib.suppress(MediatorLost):
                await network.package_lost(running.key)

    async def cut(self, network: NetworkAttempt) -> dict[str, object]:
        """Stop every package, take its requests that may repeat at startup, copy each
        `keep`, continue every package (S9 9.6.9 item 5)."""
        if not self.running:
            return {}
        objects = cast(Publisher, self.objects)
        packages = sorted(self.running.values(), key=lambda item: item.key)
        try:
            for running in packages:
                await asyncio.to_thread(running.stop)
            held = await network.package_requests()

            def copy() -> dict[str, dict[str, object]]:
                return {
                    running.key: {
                        path: cited_object_doc(tree)
                        for path, tree in running.capture(objects).items()
                    }
                    for running in packages
                }

            trees = await asyncio.to_thread(copy)
        except DirectoryRefused as refused:
            raise Refused(
                engineering(
                    "directory_capture_refused",
                    "the network package kept",
                    f"a kept directory cannot be copied: {refused}",
                    "keep regular files, directories and links in `keep`",
                )
            ) from None
        finally:
            for running in packages:
                running.resume()
        found: dict[str, object] = {}
        for running in packages:
            sets = held.get(running.key, {})
            found[running.key] = {
                "directories": trees[running.key],
                "open_requests": sets.get("open", []),
                "unconsumed_requests": sets.get("unconsumed", []),
            }
        return found

    async def shutdown(self) -> None:
        """End every package, then let the requests of their own that are still open
        run to their settlement, bounded by each route's `timeout`."""
        self.closing = True
        for running in list(self.running.values()):
            await running.terminate()
            await running.wipe()
        if self.network is not None and self.running:
            with contextlib.suppress(MediatorLost):
                await self.network.end_packages()
        for task in self.watchers:
            task.cancel()
        await asyncio.gather(*self.watchers, return_exceptions=True)
        self.running.clear()
        self.watchers.clear()
