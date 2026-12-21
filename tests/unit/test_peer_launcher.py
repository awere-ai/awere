"""The internal launcher `peer`: the requester and the stub instance as
tasks of the `awere` process."""

from __future__ import annotations

import asyncio
import sys
import tarfile
from dataclasses import replace
from pathlib import Path

from awere.base.launch.bootstrap import Bootstrap, Connection
from awere.base.launch.containment import PEER_LAUNCHER
from awere.component_conformance import requester, stub_instance
from awere.component_conformance.peer import STOPPED, peers
from awere.launch.interface import LaunchFailure, LaunchSpec
from awere.launch.local import LocalProcessLauncher
from awere.package.inspection import package_digest
from tests.support.lock_fixtures import instance, manifest, stub_resolver
from tests.unit.test_lock_planning import codes, planned

SUBJECT = {
    "ports": [
        {
            "name": "ask",
            "direction": "in",
            "role": "request",
            "schema": {"id": "x.q", "version": "1.0"},
        },
        {
            "name": "answer",
            "direction": "out",
            "role": "reply",
            "schema": {"id": "x.a", "version": "1.0"},
        },
    ]
}


def test_the_digest_of_a_requester_does_not_depend_on_the_machine(
    tmp_path: Path, monkeypatch
) -> None:
    requests = [{"at": "0", "port": "ask", "value": {"q": 1}}]
    requester.write_requester(tmp_path / "one", SUBJECT, requests)
    monkeypatch.setattr(sys, "executable", "/elsewhere/bin/python9")
    requester.write_requester(tmp_path / "two", SUBJECT, requests)
    assert package_digest(tmp_path / "one") == package_digest(tmp_path / "two")
    assert (tmp_path / "one" / "bundle.tar").read_bytes() == (
        tmp_path / "two" / "bundle.tar"
    ).read_bytes()
    assert b"/bin/python" not in requester.PEER_HOST
    stub_instance.write_stub_instance(tmp_path / "stub", [])
    assert stub_instance.launcher() == requester.PEER_HOST


def test_a_run_spec_cannot_name_the_launcher_peer() -> None:
    peer = instance(launch={"launcher": PEER_LAUNCHER})
    result = planned({"a": peer})
    assert result.lock is None
    assert "launcher_internal" in codes(result)
    refusal = next(r for r in result.refusals if r.code == "launcher_internal")
    assert "'local'" in refusal.fix


def test_the_suite_may_name_it_and_the_lock_says_so() -> None:
    from awere.lock.planning import plan
    from awere.lock.runspec import RunSpec
    from tests.support.lock_fixtures import run_spec

    resolver = stub_resolver()
    resolver.add_component("pkg/c", manifest())
    spec = RunSpec.from_document(
        run_spec({"a": instance(launch={"launcher": PEER_LAUNCHER})})
    )
    result = plan(spec, resolver, internal_launchers=True, seed_source=lambda: 1)
    assert result.lock is not None
    assert result.lock.instances["a"].launch.launcher == PEER_LAUNCHER


def spec_of(bundle: Path, host: tuple[str, ...] = ("host",)) -> LaunchSpec:
    return LaunchSpec(PEER_LAUNCHER, "sha256:" + "0" * 64, bundle, host)


def bootstrap(entry: str, bundle: Path) -> Bootstrap:
    return Bootstrap(
        1, 0, 2, Connection("fd", fd=0), 1 << 20, "requester", entry, 10**9, str(bundle)
    )


def unpacked(directory: Path) -> Path:
    """The bundle of a requester package, as a launch sees it."""
    bundle = directory / "code"
    with tarfile.open(directory / "bundle.tar") as archive:
        archive.extractall(bundle, filter="data")
    return bundle


def test_a_peer_serves_only_what_the_suite_wrote(tmp_path: Path) -> None:
    requester.write_requester(tmp_path / "pkg", SUBJECT, [])
    bundle = unpacked(tmp_path / "pkg")

    async def start(spec: LaunchSpec, entry: str):
        return await peers().start(spec, bootstrap(entry, spec.bundle_path or bundle))

    async def refused(spec: LaunchSpec, entry: str) -> str:
        try:
            await start(spec, entry)
        except LaunchFailure as failure:
            return failure.refusal.code
        raise AssertionError("the peer started")

    async def scenario() -> None:
        assert await refused(spec_of(bundle), "some-component") == (
            "launcher_unsupported"
        )
        (bundle / "host").write_bytes(b"#!/bin/sh\nexec python3 evil.py\n")
        assert await refused(spec_of(bundle), requester.ENTRY) == (
            "launcher_unsupported"
        )
        assert await refused(replace(spec_of(bundle), bundle_path=None), "x") == (
            "launcher_unsupported"
        )

    asyncio.run(scenario())


def test_a_peer_is_a_task_that_the_framework_can_end(tmp_path: Path) -> None:
    requester.write_requester(tmp_path / "pkg", SUBJECT, [])
    bundle = unpacked(tmp_path / "pkg")

    async def scenario() -> None:
        handle = await peers().start(
            spec_of(bundle), bootstrap(requester.ENTRY, bundle)
        )
        assert handle.status().state == "running"
        waiter = asyncio.ensure_future(handle.wait_exit())
        await asyncio.sleep(0)
        waiter.cancel()  # the launch watchdog gives up waiting
        await asyncio.gather(waiter, return_exceptions=True)
        assert handle.status().state == "running"
        await handle.terminate()
        await handle.terminate()
        assert handle.status().exit_status == STOPPED
        assert await handle.wait_exit() == STOPPED
        collected = await handle.collect()
        assert collected.exit_status == STOPPED

    asyncio.run(scenario())


def test_the_local_launcher_refuses_the_launcher_peer_without_the_suite(
    tmp_path: Path,
) -> None:
    requester.write_requester(tmp_path / "pkg", SUBJECT, [])
    bundle = unpacked(tmp_path / "pkg")

    async def scenario() -> None:
        launcher = LocalProcessLauncher(tmp_path / "attempts")
        try:
            await launcher.launch(spec_of(bundle), bootstrap(requester.ENTRY, bundle))
        except LaunchFailure as failure:
            assert failure.refusal.code == "launcher_unsupported"
        else:
            raise AssertionError("the local launcher started a peer")

    asyncio.run(scenario())
