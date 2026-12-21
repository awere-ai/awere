"""Own the lifetime of the local hosts and the runs made by the suite."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping
from pathlib import Path

from awere.attempt.recordings import RecordingObjects
from awere.attempt.values import AttemptEngineering
from awere.base.launch.bootstrap import Bootstrap
from awere.base.refusal import Notice
from awere.component_conformance.jobs import finish_on_cancel
from awere.component_conformance.peer import peers
from awere.launch.interface import LaunchSpec, LocalLaunch
from awere.launch.local import LocalProcessHandle, LocalProcessLauncher
from awere.localrun.options import AttemptOptions
from awere.localrun.plan import Lock, PackageResolver
from awere.localrun.run import LocalRun, RunResult, begin_start, prepare_start


class SuiteLauncher(LocalProcessLauncher):
    """Keep handles until the framework has collected them."""

    def __init__(self, base: Path) -> None:
        super().__init__(base, peers=peers())
        self.active: list[LocalLaunch] = []
        self.starting: set[asyncio.Task[LocalLaunch]] = set()
        self.stopping = False

    @staticmethod
    def collected(host: LocalLaunch) -> bool:
        if isinstance(host, LocalProcessHandle):
            return host.wiped
        return host.connection.fileno() < 0

    @staticmethod
    async def dispose(host: LocalLaunch) -> None:
        if isinstance(host, LocalProcessHandle):
            for listener in host.listeners.values():
                listener.close()
        try:
            await host.terminate()
        finally:
            await host.collect()

    async def launch(self, spec: LaunchSpec, bootstrap: Bootstrap) -> LocalLaunch:
        if self.stopping:
            raise asyncio.CancelledError
        self.active = [host for host in self.active if not self.collected(host)]
        # A cancelled spawn can have started the child before handing back its
        # handle. Join the spawn before discarding the child's working directory.
        starting = asyncio.create_task(self.start_host(spec, bootstrap))
        self.starting.add(starting)
        starting.add_done_callback(self.starting.discard)
        try:
            return await asyncio.shield(starting)
        except asyncio.CancelledError:
            (outcome,) = await asyncio.gather(starting, return_exceptions=True)
            if not isinstance(outcome, BaseException) and not self.stopping:
                await self.dispose(outcome)
            raise

    async def start_host(self, spec: LaunchSpec, bootstrap: Bootstrap) -> LocalLaunch:
        host = await super().launch(spec, bootstrap)
        self.active.append(host)
        return host

    async def terminate_hosts(self) -> None:
        """Stop the hosts, including any still waiting for a handshake."""
        self.stopping = True
        await asyncio.gather(*self.starting, return_exceptions=True)
        await asyncio.gather(
            *(host.terminate() for host in self.active if not self.collected(host)),
            return_exceptions=True,
        )

    async def cleanup(self) -> None:
        self.stopping = True
        await asyncio.gather(*self.starting, return_exceptions=True)
        await asyncio.gather(
            *(self.dispose(host) for host in self.active if not self.collected(host)),
            return_exceptions=True,
        )


async def run_local(
    lock: Lock,
    notices: tuple[Notice, ...],
    resolver: PackageResolver,
    root: Path,
    *,
    run_id: str,
    engineering: AttemptEngineering,
    options: AttemptOptions,
    recording_objects: Mapping[str, RecordingObjects] | None = None,
) -> RunResult:
    """Drive one already planned run, including shutdown on timeout or interrupt."""
    launcher = options.launcher
    assert isinstance(launcher, SuiteLauncher)
    prepared = prepare_start(
        lock,
        notices,
        engineering,
        resolver,
        root,
        options=options,
        recording_objects=recording_objects,
    )
    run: LocalRun | None = None

    async def drive() -> RunResult:
        nonlocal run
        if launcher.stopping:
            raise asyncio.CancelledError
        run = await begin_start(prepared, root, run_id)
        try:
            if launcher.stopping:
                run.controller.stop(now=True)
            await run.drive()
            return await run.finish()
        finally:
            run.controller.store.close()

    driving = asyncio.create_task(drive())
    try:
        return await asyncio.shield(driving)
    except BaseException:

        async def cleanup() -> None:
            launcher.stopping = True
            if run is not None and not driving.done():
                run.controller.stop(now=True)
            await launcher.terminate_hosts()
            await asyncio.gather(driving, return_exceptions=True)
            await launcher.cleanup()
            local = prepared.local
            if run is None or run.controller.end_state is None:
                try:
                    if local.hosts.packages is not None:
                        await local.hosts.packages.shutdown()
                finally:
                    try:
                        if local.planned.network is not None:
                            await local.planned.network.shutdown()
                    finally:
                        local.hosts.check_code()

        await finish_on_cancel(cleanup())
        raise
