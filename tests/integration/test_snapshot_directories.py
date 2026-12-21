"""Snapshot directories through a real sandbox (S7 7.11.1): a capture at L2 under
bubblewrap, a restore and a derive from it, a run export and a checkpoint file of it, and
what hostile trees do to a run."""

from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest

from awere.attempt.evidence import iter_evidence
from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.base.launch.bootstrap import Bootstrap, Connection
from awere.base.refusal import RefusalClass
from awere.directories.capture import capture_tree
from awere.directories.tree import Place, store_directory
from awere.image.store import Store
from awere.launch.interface import LaunchFailure, LaunchSpec, SandboxLaunch
from awere.launch.local import LocalProcessHandle, LocalProcessLauncher
from awere.localrun.run import derive_from_file, derive_local, restore_local, run_local
from awere.sandbox.bubblewrap import Bubblewrap
from awere.sandbox.profile import WritableData
from awere.storage.objects.store import LocalObjectStore
from tests.support.packing import pack_sdk
from tests.support.run_runs import run
from tests.support.sandbox_image import install_host_image, needs_bubblewrap
from tests.support.sdk_examples import local_resolver

pytestmark = [pytest.mark.integration]

SOURCE = Path(__file__).resolve().parents[1] / "support" / "directory_component"
WORKSPACE = {
    "caf\udce9": ["file", "0o644", "latin-1"],
    "counter": ["file", "0o644", "3"],
    "inward": ["link", "counter"],
    "outward": ["link", "/usr/bin/python3"],
    "pipe": ["other", "0o640"],
    "run.sh": ["file", "0o755", "#!/bin/sh\n"],
    "sub": ["directory", "0o755"],
}


@pytest.fixture(scope="module")
def image(tmp_path_factory: pytest.TempPathFactory) -> tuple[Store, str]:
    base = tmp_path_factory.mktemp("image")
    store = Store(base / "store")
    return store, install_host_image(store, base)


@pytest.fixture(autouse=True)
def image_store(
    image: tuple[Store, str], monkeypatch: pytest.MonkeyPatch
) -> Iterator[None]:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(image[0].root))
    yield


def package(base: Path, digest: str | None) -> Path:
    target = pack_sdk(SOURCE, base / "packages" / "keeper")
    if digest is not None:
        path = target / "manifest.json"
        manifest = json.loads(path.read_text())
        manifest.update(image={"digest": digest})
        path.write_text(json.dumps(manifest))
    return target


def spec(
    level: str = "L2",
    *,
    logical_end: str = "4",
    checkpoints: tuple[str, ...] = ("2",),
    name: str = "agent",
) -> dict[str, Any]:
    return {
        "format": "awere.run-spec",
        "version": 1,
        "components": {"keeper": {"path": "packages/keeper"}},
        "instances": {
            "a": {
                "component": "keeper",
                "config": {"name": name},
                "launch": {"launcher": "local"},
            }
        },
        "options": {
            "isolation": level,
            "end": {"logical_end": logical_end},
            "checkpoints": list(checkpoints),
        },
    }


def reports(root: Path) -> list[dict[str, Any]]:
    with RunStore(root / STORE, read_only=True) as store:
        return [
            json.loads(cast(dict[str, str], item.record)["report"])
            for item in iter_evidence(store)
        ]


def checkpoint_components(root: Path) -> dict[str, Any]:
    """`read checkpoints` of the run's first checkpoint."""
    from awere import runs
    from awere.cli.output import view_doc

    with runs.open_run(root) as history:
        return cast(dict[str, Any], view_doc(history.checkpoint("cp-1-1")))


@needs_bubblewrap
def test_a_capture_at_l2_is_restored_derived_exported_and_read(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    package(tmp_path, image[1])
    root = tmp_path / "run"
    resolver = local_resolver(tmp_path)
    result = run(run_local(spec(), resolver, root, seed=1))
    assert result.state == "succeeded", result.failures
    first = reports(root)
    assert [report["ticks"] for report in first] == [1, 2, 3]

    view = checkpoint_components(root)["components"]["a"]
    workspace = view["directories"]["workspace"]
    assert workspace["digest"].startswith("sha256:")
    listed = {node["path"]: node for node in workspace["nodes"]}
    assert listed["outward"] == {
        "path": "outward",
        "kind": "link",
        "target": "/usr/bin/python3",
    }
    assert listed["listening"] == {"path": "listening", "kind": "socket"}
    assert listed["caf\\xE9"]["kind"] == "file"
    assert listed["pipe"]["kind"] == "fifo" and listed["pipe"]["mode"] == 0o640
    assert listed["run.sh"]["mode"] == 0o755
    assert listed["counter"]["object"]["size"] == 1
    assert {
        node["path"]: node["kind"]
        for node in view["directories"]["deep/agent-home"]["nodes"]
    } == {".": "directory", "profile": "file"}

    async def again() -> Any:
        local = await restore_local(root, "cp-1-1", resolver)
        await local.drive()
        return await local.finish()

    restored = run(again())
    assert restored.state == "succeeded", restored.failures
    third = reports(root)[-1]
    assert third["ticks"] == 3
    assert third["log"] == ["restored at 1"]
    assert third["home"] == {"profile": ["file", "0o644", "tick 1\ntick 2\ntick 3\n"]}
    assert third["workspace"] == WORKSPACE
    # What lies outside the declared directories is gone: a fresh working directory.
    assert [report["not_kept_before"] for report in reports(root)] == [
        False,
        True,
        True,
        False,
        True,
    ]

    async def derived(target: Path) -> Any:
        local = await derive_local(root, "cp-1-1", target, "derived", resolver)
        await local.drive()
        return await local.finish()

    child = tmp_path / "derived"
    assert run(derived(child)).state == "succeeded"
    assert reports(child)[-1]["workspace"] == third["workspace"]

    from awere import runs

    archive = tmp_path / "run.awere-run"
    runs.export(root, archive, allow_unencrypted=True)
    point = tmp_path / "point.awere-ckpt"
    runs.export(archive, point, checkpoint="cp-1-1", allow_unencrypted=True)

    async def from_file(target: Path) -> Any:
        local = await derive_from_file(point, target, "filed", resolver)
        await local.drive()
        return await local.finish()

    filed = tmp_path / "filed"
    assert run(from_file(filed)).state == "succeeded"
    assert reports(filed)[-1]["workspace"] == third["workspace"]
    assert reports(filed)[-1]["home"] == third["home"]


def failure_records(root: Path) -> str:
    """The attempt's failures and holds, as text."""
    with RunStore(root / STORE, read_only=True) as store:
        return json.dumps(
            [
                dict(record.payload)
                for attempt, _ in store.attempts()
                for _, record in store.iterate(attempt)
                if "fail" in record.record_type or "hold" in record.record_type
            ],
            default=str,
        )


def failing_capture(tmp_path: Path, document: dict[str, Any]) -> tuple[Any, str]:
    root = tmp_path / "run"

    async def bounded() -> Any:
        return await asyncio.wait_for(
            run_local(document, local_resolver(tmp_path), root, seed=1), 60
        )

    result = run(bounded())
    return result, failure_records(root)


@needs_bubblewrap
def test_a_sparse_file_past_the_byte_limit_fails_the_capture_at_once(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    package(tmp_path, image[1])
    started = time.monotonic()
    result, failures = failing_capture(tmp_path, spec(name="sparse"))
    assert result.state != "succeeded"
    assert "directory_capture_refused" in failures, failures
    assert "snapshot_directory_bytes" in failures
    assert time.monotonic() - started < 30


@needs_bubblewrap
def test_a_writer_left_running_is_detected_from_inside_a_sandbox(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    package(tmp_path, image[1])
    result, failures = failing_capture(
        tmp_path, spec(name="writer", logical_end="6", checkpoints=("2", "3", "4"))
    )
    assert result.state != "succeeded"
    assert "capture_torn" in failures, failures


@needs_bubblewrap
def test_a_fifo_swapper_inside_a_sandbox_cannot_block_the_capturer(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    package(tmp_path, image[1])
    # Bounded by `failing_capture`: the run ends, whichever way each capture goes.
    failing_capture(
        tmp_path, spec(name="swapper", logical_end="6", checkpoints=("2", "3", "4"))
    )


def test_a_host_caught_up_finds_its_directories_before_it_starts(
    tmp_path: Path,
) -> None:
    package(tmp_path, None)
    root = tmp_path / "run"
    document = spec("debug", name="crash")
    result = run(run_local(document, local_resolver(tmp_path), root, seed=1))
    assert result.state == "succeeded", result.failures
    last = reports(root)[-1]
    assert last["ticks"] == 3
    assert last["log"] == ["restored at 1"]
    assert last["home"] == {"profile": ["file", "0o644", "tick 1\ntick 2\ntick 3\n"]}


def test_debug_refuses_an_outward_link_and_keeps_an_inward_one(tmp_path: Path) -> None:
    package(tmp_path, None)
    result, failures = failing_capture(tmp_path, spec("debug"))
    assert result.state != "succeeded"
    assert "leaves the directory" in failures, failures

    other = tmp_path / "other"
    package(other, None)
    root = other / "run"
    result = run(run_local(spec("debug", name="inward"), local_resolver(other), root))
    assert result.state == "succeeded", result.failures
    view = checkpoint_components(root)["components"]["a"]
    links = [
        node["path"]
        for node in view["directories"]["workspace"]["nodes"]
        if node["kind"] == "link"
    ]
    assert links == ["inward"]


def launch_of(
    base: Path, spec_more: dict[str, Any], script: str
) -> tuple[LocalProcessLauncher, LaunchSpec, Bootstrap]:
    code = base / "code"
    code.mkdir()
    (code / "host").write_text(script)
    (code / "host").chmod(0o755)
    launch = LaunchSpec("local", "sha256:" + "0" * 64, code, ("host",), **spec_more)
    return (
        LocalProcessLauncher(base / "attempts"),
        launch,
        Bootstrap(1, 0, 2, Connection("fd", fd=0), 1 << 20, "a", "m:C", 1000),
    )


def test_a_tree_is_written_before_the_host_starts(tmp_path: Path) -> None:
    source = tmp_path / "source"
    (source / "tree" / "sub").mkdir(parents=True)
    (source / "tree" / "sub" / "file").write_text("from the checkpoint")
    (tmp_path / "store").mkdir()
    store = LocalObjectStore(tmp_path / "store")
    tree = capture_tree(Place(source, ("tree",)), store, sandboxed=False)
    launcher, launch, bootstrap = launch_of(
        tmp_path,
        {"trees": (("kept/tree", tree),), "objects": store},
        "#!/bin/sh\ncat kept/tree/sub/file > seen\nexit 0\n",
    )

    async def main() -> str:
        handle = await launcher.start(launch, bootstrap)
        assert isinstance(handle, LocalProcessHandle)
        await handle.wait_exit()
        seen = (handle.scratch / "seen").read_text()
        await handle.terminate()
        await handle.collect()
        return seen

    assert run(main()) == "from the checkpoint"


def test_an_imported_outward_link_stops_a_launch_without_a_sandbox(
    tmp_path: Path,
) -> None:
    (tmp_path / "store").mkdir()
    store = LocalObjectStore(tmp_path / "store")
    tree = store_directory(
        store, 0o755, [{"name": "out", "kind": "link", "target": "/etc/passwd"}]
    )
    launcher, launch, bootstrap = launch_of(
        tmp_path, {"trees": (("kept", tree),), "objects": store}, "#!/bin/sh\n"
    )
    with pytest.raises(LaunchFailure) as caught:
        run(launcher.start(launch, bootstrap))
    assert caught.value.refusal.code == "directory_restore_refused"
    assert caught.value.refusal.refusal_class is RefusalClass.VALIDITY
    assert not caught.value.retryable
    assert not list((tmp_path / "attempts").iterdir())


@needs_bubblewrap
def test_a_directory_below_an_absolute_mount_comes_back_at_l2(
    tmp_path: Path, image: tuple[Store, str]
) -> None:
    source = tmp_path / "source"
    (source / "mount" / "below").mkdir(parents=True)
    (source / "mount" / "below" / "file").write_text("kept")
    (tmp_path / "store").mkdir()
    store = LocalObjectStore(tmp_path / "store")
    tree = capture_tree(Place(source, ("mount", "below")), store, sandboxed=True)
    part = tmp_path / "part"
    (part / "below").mkdir(parents=True)
    (part / "below" / "stale").write_text("from the package")
    backend = Bubblewrap()
    launcher, launch, bootstrap = launch_of(
        tmp_path,
        {
            "trees": (("/data/rw/below", tree),),
            "objects": store,
            "sandbox": SandboxLaunch(
                backend,
                image[0].rootfs(image[1]).as_posix(),
                image[1],
                {"PATH": "/usr/bin:/bin"},
                writable=((WritableData("data-one", "/data/rw"), part),),
            ),
        },
        "#!/bin/sh\nls /data/rw/below > /awere/work/seen\n"
        "cat /data/rw/below/file >> /awere/work/seen\nexit 0\n",
    )

    async def main() -> str:
        handle = await launcher.start(launch, bootstrap)
        assert isinstance(handle, LocalProcessHandle)
        await handle.wait_exit()
        assert handle.place("/data/rw/below") == Place(
            handle.attempt / "data-one", ("below",)
        )
        seen = (handle.scratch / "seen").read_text()
        await handle.terminate()
        await handle.collect()
        return seen

    assert run(main()) == "file\nkept"
