"""Containment planning (S9 9.4): every refusal, never a silent downgrade. The
backend is a stand-in, so that these hold on a machine without bubblewrap; a preflight
needs a sandbox, and is tested with `tests/integration/test_sandbox_l2.py`."""

from __future__ import annotations

import os
import resource
import socket
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest

from awere.base.lock.manifest import Manifest
from awere.base.lock.netpackage import NetworkPackage, read_network_package
from awere.base.refusal import Refused
from awere.directories import sources, verification
from awere.directories.sources import install_data, walk
from awere.experiment.directory import Experiment
from awere.image.operations import import_file
from awere.image.store import Store
from awere.sandbox import planning, probes
from awere.sandbox.backend import (
    Availability,
    Capabilities,
    CommandRefused,
    SandboxCommand,
)
from awere.sandbox.planning import (
    MISMATCH_TAG,
    MUTABLE_TAG,
    SandboxRequest,
    plan_containment,
)
from awere.sandbox.proberoot import ProbeRootError
from awere.sandbox.probes import ProbeResult
from awere.sandbox.profile import AttemptDirectories, SandboxProfile, package_profile
from tests.support.image_fixtures import build_image, file, tar_bytes, write_layout
from tests.support.lock_fixtures import instance, manifest, stub_resolver
from tests.unit.test_lock_planning import planned


class Stand:
    """A backend that answers as told, and builds nothing."""

    levels = frozenset({"L2"})
    own_namespaces = frozenset({"user"})

    def __init__(
        self, name: str = "bubblewrap", *, reason: str | None = None, gpu: bool = False
    ) -> None:
        self.name = name
        self.reason = reason
        self.gpu = gpu

    def availability(self) -> Availability:
        return Availability(self.reason, "1.0", "7.0", ("landlock",))

    def capabilities(self) -> Capabilities:
        return Capabilities(gpu=self.gpu)

    def command(self, profile: SandboxProfile) -> SandboxCommand:
        return SandboxCommand(
            ("no sandbox in these tests",),
            b"",
            (),
            {},
            devices=tuple(
                {"kind": "gpu", "driver": "example"} for _ in range(profile.gpu)
            ),
        )

    def expected_mounts(
        self, command: SandboxCommand, profile: SandboxProfile
    ) -> dict[str, str]:
        return {}


_REAL_PREFLIGHT = planning._preflight
_REAL_CORE_CHECK = planning._check_core_limit


@pytest.fixture(autouse=True)
def no_preflight(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    seen: list[str] = []

    def preflight(
        backend: Any,
        profile: Any,
        directory: Path,
        name: str,
        accepted: tuple[str, ...],
        gpu_devices: tuple[str, ...] = (),
    ) -> planning.ProbeOutcome:
        seen.append(name)
        return planning.ProbeOutcome(
            "sha256:probe-root",
            gpu_mounts_digest="sha256:" + "a" * 64 if profile.gpu else None,
        )

    monkeypatch.setattr(planning, "_preflight", preflight)
    return seen


@pytest.fixture(autouse=True)
def removable(tmp_path: Path) -> Iterator[None]:
    """Data directories here are read-only, on purpose; the test directory is removed."""
    yield
    for directory, _, _ in os.walk(tmp_path):
        os.chmod(directory, 0o755)


@pytest.fixture
def store(tmp_path: Path) -> Store:
    return Store(tmp_path / "images")


@pytest.fixture
def image(store: Store, tmp_path: Path) -> str:
    built = build_image(
        [tar_bytes([file("usr/bin/x")])], env=["PATH=/image/bin", "VENDOR=1"]
    )
    info, _ = import_file(store, write_layout(tmp_path / "layout", [built]))
    return info.digest


def lock_of(
    document: dict[str, Any],
    level: str,
    launch: dict[str, Any] | None = None,
    bindings: dict[str, Any] | None = None,
) -> tuple[Any, dict[str, Manifest]]:
    """The lock of one instance `x` of the component `document`, and its manifests."""
    fields: dict[str, Any] = {"isolation": level}
    if launch is not None:
        fields["launch"] = {"launcher": "local", **launch}
    if bindings is not None:
        fields["data_bindings"] = bindings
        document = {
            **document,
            "version": 1,
            "data": {
                **document.get("data", {}),
                "x": {"mount": "/data/x", "mode": "ro", "bound": True},
            },
        }
    result = planned(
        {"x": instance("c", **fields)},
        resolver=stub_resolver(c=document),
        version=1,
    )
    assert result.lock is not None, result.refusals
    digest = result.lock.instances["x"].component.manifest
    return result.lock, {digest: Manifest.from_document(document)}


def plan_of(
    tmp_path: Path,
    store: Store,
    document: dict[str, Any],
    level: str = "L2",
    *,
    launch: dict[str, Any] | None = None,
    bindings: dict[str, Any] | None = None,
    request: SandboxRequest = SandboxRequest(),
    backends: tuple[Any, ...] = (Stand,),
    data_pool: Path | None = None,
) -> planning.ContainmentPlan:
    lock, manifests = lock_of(document, level, launch, bindings)
    return plan_containment(
        lock,
        manifests,
        request,
        tmp_path / "run",
        images=store,
        data_pool=data_pool,
        backends=backends,
    )


def codes(error: pytest.ExceptionInfo[Refused]) -> list[str]:
    return [refusal.code for refusal in error.value.refusals]


def with_image(digest: str, **more: Any) -> dict[str, Any]:
    return manifest(version=1, image={"digest": digest}, **more)


def refused_levels(document: dict[str, Any], level: str) -> list[str]:
    result = planned(
        {"x": instance("c", isolation=level)}, resolver=stub_resolver(c=document)
    )
    return [refusal.code for refusal in result.refusals]


# Planning of the lock: what does not depend on the machine ------------------------------


def test_a_level_below_the_floor_of_an_image_is_refused() -> None:
    document = with_image("sha256:" + "1" * 64)
    assert "isolation_below_minimum" in refused_levels(document, "L1")
    assert refused_levels(document, "L2") == []


@pytest.mark.parametrize("level", ["debug", "L2"])
def test_min_isolation_raises_the_floor(level: str) -> None:
    document = manifest(version=1, min_isolation="L3")
    assert "isolation_below_minimum" in refused_levels(document, level)


def test_debug_with_an_image_waits_for_the_invocation() -> None:
    assert refused_levels(with_image("sha256:" + "1" * 64), "debug") == []


@pytest.mark.parametrize("level", ["L1", "L3", "L4"])
def test_the_levels_that_are_not_built_stay_refused(level: str) -> None:
    assert "isolation_unavailable" in refused_levels(manifest(version=1), level)


@pytest.mark.parametrize("level", ["debug", "L1"])
def test_an_absolute_mount_needs_a_sandbox(level: str) -> None:
    document = manifest(version=1, data={"corpus": {"mount": "/data/corpus"}})
    assert "data_mount_unsupported" in refused_levels(document, level)


def test_an_absolute_mount_plans_at_l2() -> None:
    document = manifest(version=1, data={"corpus": {"mount": "/data/corpus"}})
    assert refused_levels(document, "L2") == []


def test_an_absolute_bound_entry_plans_at_debug() -> None:
    document = manifest(
        version=1,
        data={
            "corpus": {
                "mount": "/data/corpus",
                "mode": "ro",
                "bound": True,
                "optional": True,
            }
        },
    )
    assert refused_levels(document, "debug") == []


# Planning of an attempt: this machine ----------------------------------------------------


def test_a_debug_run_needs_no_backend(tmp_path: Path, store: Store) -> None:
    def no_backend() -> Any:
        raise AssertionError

    plan = plan_of(
        tmp_path, store, manifest(version=1), "debug", backends=(Stand, no_backend)[:1]
    )
    assert plan.debug_only
    assert plan.document["instances"] == {"x": {"level": "debug"}}
    assert plan.document["resources"] == "none"
    assert plan.document["probes"] == {}
    assert plan.tags == (planning.DEBUG_MODE_TAG,)


def test_an_image_at_debug_is_refused_without_the_flag(
    tmp_path: Path, store: Store, image: str
) -> None:
    with pytest.raises(Refused) as error:
        plan_of(tmp_path, store, with_image(image), "debug")
    assert codes(error) == ["image_without_sandbox"]


def test_the_flag_runs_it_with_a_tag(tmp_path: Path, store: Store, image: str) -> None:
    plan = plan_of(
        tmp_path,
        store,
        with_image(image),
        "debug",
        request=SandboxRequest(allow_environment_mismatch=True),
    )
    assert plan.tags == (MISMATCH_TAG, planning.DEBUG_MODE_TAG)


def test_l2_without_an_image_is_refused(tmp_path: Path, store: Store) -> None:
    with pytest.raises(Refused) as error:
        plan_of(tmp_path, store, manifest(version=1))
    assert codes(error) == ["image_unavailable"]


def test_the_record_is_the_effective_profile(
    tmp_path: Path, store: Store, image: str, no_preflight: list[str]
) -> None:
    plan = plan_of(tmp_path, store, with_image(image))
    document: Any = plan.document
    entry = document["instances"]["x"]
    assert entry["level"] == "L2"
    assert entry["backend"] == "bubblewrap"
    assert entry["image"] == image
    assert entry["preset"] == "offline"
    assert "devices" not in entry and "gpu_mounts_digest" not in entry
    assert plan.document["backends"] == {
        "bubblewrap": {"version": "1.0", "kernel": "7.0", "lsm": ["landlock"]}
    }
    assert document["probes"]["profile_results"] == {entry["profile"]: "passed"}
    assert plan.document["resources"] == "rlimit"
    assert plan.document["network"] is None
    assert plan.tags == ()
    assert no_preflight == ["x"]
    assert plan.instances["x"].image_environment == {
        "PATH": "/image/bin",
        "VENDOR": "1",
    }


def test_no_backend_is_refused_with_each_reason(
    tmp_path: Path, store: Store, image: str
) -> None:
    backends = (
        lambda: Stand(reason="Failed RTM_NEWADDR"),
        lambda: Stand("apptainer", reason="not installed"),
    )
    with pytest.raises(Refused) as error:
        plan_of(tmp_path, store, with_image(image), backends=backends)
    assert codes(error) == ["isolation_unavailable"]
    assert "Failed RTM_NEWADDR" in str(error.value)
    assert "not installed" in str(error.value)


def test_the_first_available_backend_serves(
    tmp_path: Path, store: Store, image: str
) -> None:
    backends = (lambda: Stand(reason="no"), lambda: Stand("apptainer"))
    plan = plan_of(tmp_path, store, with_image(image), backends=backends)
    document: Any = plan.document
    assert document["instances"]["x"]["backend"] == "apptainer"


def test_backend_names_one_and_never_falls_back(
    tmp_path: Path, store: Store, image: str
) -> None:
    backends = (Stand, lambda: Stand("apptainer", reason="not installed"))
    with pytest.raises(Refused) as error:
        plan_of(
            tmp_path,
            store,
            with_image(image),
            backends=backends,
            request=SandboxRequest(backend="apptainer"),
        )
    assert codes(error) == ["isolation_unavailable"]
    with pytest.raises(Refused, match="no backend is named nothing"):
        plan_of(
            tmp_path,
            store,
            with_image(image),
            request=SandboxRequest(backend="nothing"),
        )


def test_a_gpu_needs_a_backend_that_has_one(
    tmp_path: Path, store: Store, image: str
) -> None:
    with pytest.raises(Refused, match="no GPU capability") as error:
        plan_of(
            tmp_path,
            store,
            with_image(image),
            launch={"resources": {"gpu": 1}},
        )
    assert codes(error) == ["isolation_unavailable"]
    plan = plan_of(
        tmp_path,
        store,
        with_image(image),
        launch={"resources": {"gpu": 1}},
        backends=(lambda: Stand(gpu=True),),
    )
    assert plan.instances["x"].backend is not None


def test_a_gpu_goes_past_a_backend_without_one_and_the_profile_says_so(
    tmp_path: Path, store: Store, image: str
) -> None:
    seen: list[SandboxProfile] = []

    class Seen(Stand):
        def command(self, profile: SandboxProfile) -> SandboxCommand:
            seen.append(profile)
            return super().command(profile)

    plan = plan_of(
        tmp_path,
        store,
        with_image(image),
        launch={"resources": {"gpu": 2}},
        backends=(Stand, lambda: Seen("apptainer", gpu=True)),
    )
    document: Any = plan.document
    assert document["instances"]["x"]["backend"] == "apptainer"
    assert [profile.gpu for profile in seen] == [2]


def test_an_absent_image_without_a_reference_names_import(
    tmp_path: Path, store: Store
) -> None:
    with pytest.raises(Refused, match="awere install") as error:
        plan_of(tmp_path, store, with_image("sha256:" + "9" * 64))
    assert codes(error) == ["image_unavailable"]


def test_an_absent_image_is_pulled_from_its_reference(
    tmp_path: Path, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    built = build_image([tar_bytes([file("x")])])
    pulled: list[str] = []

    def pull(target: Store, reference: str) -> None:
        pulled.append(reference)
        layout = write_layout(tmp_path / "pulled", [built])
        import_file(target, layout)

    monkeypatch.setattr(planning, "pull", pull)
    document = manifest(
        version=1,
        image={
            "digest": built.manifest_digest,
            "reference": "docker.io/library/python:3.12-slim",
        },
    )
    plan = plan_of(tmp_path, store, document)
    assert pulled == [f"docker.io/library/python:3.12-slim@{built.manifest_digest}"]
    assert plan.instances["x"].image == built.manifest_digest


def test_an_image_that_cannot_be_fetched_is_unavailable(
    tmp_path: Path, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def pull(target: Store, reference: str) -> None:
        from awere.image.errors import fail

        fail("image_source_invalid", "pulling", "no route to the registry", "retry")

    monkeypatch.setattr(planning, "pull", pull)
    document = manifest(
        version=1,
        image={"digest": "sha256:" + "9" * 64, "reference": "example.test/x:1"},
    )
    with pytest.raises(Refused, match="no route to the registry") as error:
        plan_of(tmp_path, store, document)
    assert codes(error) == ["image_unavailable"]


def test_a_downloaded_image_is_checked_for_mount_targets_before_probing(
    tmp_path: Path,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    no_preflight: list[str],
) -> None:
    built = build_image([tar_bytes([file("data/blocked")])])
    layout = write_layout(tmp_path / "layout", [built])
    target = tmp_path / "run"

    def pull(destination: Store, reference: str) -> None:
        assert not target.exists()
        import_file(destination, layout)

    monkeypatch.setattr(planning, "pull", pull)
    document = manifest(
        version=1,
        image={"digest": built.manifest_digest, "reference": "example.test/x:1"},
        data={"sample": {"mount": "/data/blocked", "mode": "ro"}},
    )
    lock, manifests = lock_of(document, "L2")
    request = SandboxRequest()
    prepared = planning.prepare_containment(
        lock, manifests, request, images=store, backends=(Stand,)
    )
    assert not store.has(built.manifest_digest)
    with pytest.raises(Refused) as error:
        planning.begin_containment(lock, request, target, prepared)
    assert codes(error) == ["data_mount_unsupported"]
    assert not target.exists()
    assert no_preflight == []


def test_an_image_whose_bytes_changed_is_refused(
    tmp_path: Path, store: Store, image: str
) -> None:
    held = store.path_of(image) / "manifest.json"
    held.write_bytes(held.read_bytes() + b" ")
    with pytest.raises(Refused) as error:
        plan_of(tmp_path, store, with_image(image))
    assert codes(error) == ["image_digest_mismatch"]


def test_an_image_for_another_machine_is_refused(
    tmp_path: Path, store: Store, image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(planning, "IMAGE_ARCHITECTURE", "riscv64")
    with pytest.raises(Refused, match="linux/amd64") as error:
        plan_of(tmp_path, store, with_image(image))
    assert codes(error) == ["image_unavailable"]


def test_a_data_entry_at_a_link_of_the_image_is_refused(
    tmp_path: Path, store: Store, image: str
) -> None:
    (store.rootfs(image) / "data").symlink_to("/etc")
    document = with_image(image, data={"corpus": {"mount": "/data/corpus"}})
    with pytest.raises(Refused, match="a link") as error:
        plan_of(tmp_path, store, document)
    assert codes(error) == ["data_mount_unsupported"]


def path_mount(path: Path | str, **source: str) -> dict[str, Any]:
    return {"x": {"path": str(path), **source}}


def sealed(path: Path) -> Path:
    os.chmod(path, 0o555)
    return path


def test_a_path_mount_is_tagged_and_read_only(
    tmp_path: Path, store: Store, image: str
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "a").write_text("a")
    sealed(data)
    plan = plan_of(tmp_path, store, with_image(image), bindings=path_mount(data))
    assert plan.tags == (MUTABLE_TAG,)
    assert [(item.source, item.mount) for item in plan.instances["x"].read_only] == [
        (str(data), "/data/x")
    ]


def test_a_socket_below_a_path_mount_is_refused(
    tmp_path: Path, store: Store, image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    data = tmp_path / "d"
    data.mkdir()
    with socket.socket(socket.AF_UNIX) as server:
        # xdist's temporary directory can exceed AF_UNIX's pathname limit.
        with monkeypatch.context() as binding:
            binding.chdir(data)
            server.bind("agent.sock")
        sealed(data)
        with pytest.raises(Refused) as error:
            plan_of(tmp_path, store, with_image(image), bindings=path_mount(data))
    assert codes(error) == ["data_mount_special_file"]


def test_a_fifo_below_a_path_mount_is_refused(
    tmp_path: Path, store: Store, image: str
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    os.mkfifo(data / "queue")
    sealed(data)
    with pytest.raises(Refused) as error:
        plan_of(tmp_path, store, with_image(image), bindings=path_mount(data))
    assert codes(error) == ["data_mount_special_file"]


def test_a_writable_directory_below_a_path_mount_is_refused(
    tmp_path: Path, store: Store, image: str
) -> None:
    data = tmp_path / "data"
    (data / "inner").mkdir(parents=True)
    sealed(data)
    with pytest.raises(Refused) as error:
        plan_of(tmp_path, store, with_image(image), bindings=path_mount(data))
    assert codes(error) == ["data_mount_writable"]


def test_the_host_root_cannot_be_mounted(
    tmp_path: Path, store: Store, image: str
) -> None:
    with pytest.raises(Refused) as error:
        plan_of(tmp_path, store, with_image(image), bindings=path_mount("/"))
    assert codes(error) == ["data_unavailable"]


def test_a_path_digest_is_verified(tmp_path: Path, store: Store, image: str) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "a").write_text("a")
    sealed(data)
    digest = walk(data)
    assert digest is not None
    plan_of(
        tmp_path, store, with_image(image), bindings=path_mount(data, digest=digest)
    )
    with pytest.raises(Refused) as error:
        plan_of(
            tmp_path,
            store,
            with_image(image),
            bindings=path_mount(data, digest="sha256:" + "3" * 64),
        )
    assert codes(error) == ["data_mount_digest_mismatch"]


def test_a_digest_source_comes_from_the_data_pool(
    tmp_path: Path, store: Store, image: str
) -> None:
    data = tmp_path / "data"
    (data / "inner").mkdir(parents=True)
    (data / "inner" / "a").write_text("a")
    pool = tmp_path / "pool"
    digest, entry, added = install_data(pool, data)
    assert added
    pool.chmod(0o755)
    assert install_data(pool, data)[2] is False
    assert walk(entry, check_writable=False) == digest
    bindings = {"x": {"digest": digest}}
    plan = plan_of(
        tmp_path, store, with_image(image), bindings=bindings, data_pool=pool
    )
    assert plan.instances["x"].read_only[0].source == str(entry)
    assert plan.tags == ()
    with pytest.raises(Refused) as error:
        plan_of(
            tmp_path, store, with_image(image), bindings=bindings, data_pool=tmp_path
        )
    assert codes(error) == ["data_unavailable"]


@pytest.mark.parametrize("level", ["debug", "L2"])
@pytest.mark.parametrize(
    "change", ["add", "remove", "replace", "rewrite", "restored-mtime", "chmod"]
)
def test_an_attempt_refuses_a_modified_installed_tree(
    tmp_path: Path,
    store: Store,
    image: str,
    monkeypatch: pytest.MonkeyPatch,
    level: str,
    change: str,
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("original")
    experiment = Experiment.create(tmp_path / "experiment")
    installed = experiment.install_data(data)
    experiment.data_directory.chmod(0o755)
    monkeypatch.delenv("AWERE_DATA_CHECK", raising=False)
    monkeypatch.setattr(verification, "_MIN_SIZE", 1)
    monkeypatch.setattr(verification, "_filesystem", lambda _: "ext4")
    clock = SimpleNamespace(time_ns=lambda: time.time_ns() + 3_000_000_000)
    monkeypatch.setattr(verification, "time", clock)
    hashes = []

    def counted(root: Path, *, check_writable: bool) -> str | None:
        hashes.append(root)
        return walk(root, check_writable=check_writable)

    monkeypatch.setattr(verification, "walk", counted)
    component = with_image(image) if level == "L2" else manifest()
    lock, manifests = lock_of(
        component, level, bindings={"x": {"digest": installed.digest}}
    )
    request = SandboxRequest()
    prepared = planning.prepare_containment(
        lock,
        manifests,
        request,
        images=store,
        data_pool=experiment.data_directory,
        backends=(Stand,),
    )
    run_directory = tmp_path / "run"
    planning.begin_containment(lock, request, run_directory, prepared)
    record = verification.verification_record(installed.path)
    assert record.is_file() and hashes == [installed.path]
    planning.begin_containment(lock, request, run_directory, prepared)
    assert hashes == [installed.path]

    file = installed.path / "file"
    original = file.stat()
    if change == "add":
        (installed.path / "new").write_text("added")
        (installed.path / "new").chmod(0o644)
    elif change == "remove":
        file.unlink()
    elif change == "replace":
        replacement = tmp_path / "replacement"
        replacement.write_text("replaced")
        replacement.chmod(0o644)
        replacement.replace(file)
    elif change == "chmod":
        file.chmod(0o544)
    else:
        time.sleep(0.01)
        file.chmod(0o644)
        file.write_text("replaced")
        file.chmod(0o444)
        if change == "restored-mtime":
            os.utime(file, ns=(original.st_atime_ns, original.st_mtime_ns))
            current = file.stat()
            assert current.st_mtime_ns == original.st_mtime_ns
            assert current.st_ctime_ns != original.st_ctime_ns
            assert current.st_ino == original.st_ino
            assert current.st_mode == original.st_mode
            assert current.st_size == original.st_size

    with pytest.raises(Refused) as refused_install:
        experiment.install_data(data)
    assert codes(refused_install) == ["data_modified"]

    with pytest.raises(Refused) as refused_start:
        planning.begin_containment(lock, request, run_directory, prepared)
    assert codes(refused_start) == ["data_modified"]
    assert "was modified" in refused_start.value.refusal.why
    assert hashes == [installed.path, installed.path]


def test_a_bound_source_covers_a_nonempty_image_directory(
    tmp_path: Path, store: Store, image: str
) -> None:
    place = store.rootfs(image) / "data" / "x"
    place.mkdir(parents=True)
    (place / "image-file").write_text("covered")
    data = tmp_path / "data"
    data.mkdir()
    sealed(data)
    assert (
        plan_of(tmp_path, store, with_image(image), bindings=path_mount(data))
        .instances["x"]
        .read_only
    )


@pytest.mark.parametrize("stated_digest", [False, True])
def test_debug_walks_only_a_stated_digest_without_writability_checks(
    tmp_path: Path,
    store: Store,
    monkeypatch: pytest.MonkeyPatch,
    stated_digest: bool,
) -> None:
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("content")
    digest = walk(data, check_writable=False)

    def no_walk(*args: Any, **kwargs: Any) -> None:
        pytest.fail("debug must not walk an unverified path")

    if not stated_digest:
        os.mkfifo(data / "queue")
        monkeypatch.setattr(planning, "walk", no_walk)
    bindings = path_mount(data, **({"digest": digest} if stated_digest else {}))
    plan = plan_of(
        tmp_path, store, manifest(version=1), level="debug", bindings=bindings
    )
    assert plan.instances["x"].data_mounts == {"x": str(data)}
    assert set(plan.tags) == {MUTABLE_TAG, "developer debug mode — no containment"}
    if stated_digest:
        (data / "file").write_text("changed")
        with pytest.raises(Refused) as error:
            plan_of(
                tmp_path, store, manifest(version=1), level="debug", bindings=bindings
            )
        assert codes(error) == ["data_mount_digest_mismatch"]


def test_a_peer_of_the_conformance_suite_is_outside_every_sandbox(
    tmp_path: Path, store: Store, image: str
) -> None:
    """The requester runs in the `awere` process beside an L2 subject: no sandbox for it,
    no debug tag for the run, and the record says `peer`."""
    from awere.lock.planning import plan
    from awere.lock.runspec import RunSpec
    from tests.support.lock_fixtures import run_spec

    document = with_image(image)
    resolver = stub_resolver(c=document, p=manifest(version=1))
    spec = RunSpec.from_document(
        run_spec(
            {
                "x": instance("c", isolation="L2"),
                "r": instance("p", isolation="debug", launch={"launcher": "peer"}),
            }
        )
    )
    result = plan(spec, resolver, internal_launchers=True, seed_source=lambda: 1)
    assert result.lock is not None, result.refusals
    manifests = {
        entry.component.manifest: Manifest.from_document(
            document if name == "x" else manifest(version=1)
        )
        for name, entry in result.lock.instances.items()
    }
    contained = plan_containment(
        result.lock,
        manifests,
        SandboxRequest(),
        tmp_path / "run",
        images=store,
        backends=(Stand,),
    )
    instances = cast(dict[str, Any], contained.document["instances"])
    assert instances["r"] == {"level": "peer"}
    assert instances["x"]["level"] == "L2"
    assert contained.tags == ()


def core_profile(core: int | None) -> SandboxProfile:
    """Only `rlimits` is read by the check of the host's core limit."""
    limits = {} if core is None else {"core": core}
    return cast(SandboxProfile, SimpleNamespace(rlimits=limits))


def test_a_host_whose_hard_core_limit_is_below_the_profiles_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    unlimited = resource.RLIM_INFINITY
    for held in ((0, 0),):
        monkeypatch.setattr(planning.resource, "getrlimit", lambda kind, h=held: h)
        with pytest.raises(Refused) as error:
            planning._check_core_limit(core_profile(1), "x")
        refusal = error.value.refusals[0]
        assert refusal.code == "probe_failed"
        assert "RLIMIT_CORE of 0" in str(refusal.why)
        assert "RLIMIT_CORE" in str(refusal.fix)
    for held in ((1, 1), (0, 1), (unlimited, unlimited), (0, unlimited)):
        monkeypatch.setattr(planning.resource, "getrlimit", lambda kind, h=held: h)
        planning._check_core_limit(core_profile(1), "x")
    monkeypatch.setattr(planning.resource, "getrlimit", lambda kind: (0, 0))
    planning._check_core_limit(core_profile(None), "x")


def test_a_process_with_a_hard_core_limit_of_zero_is_refused_before_any_cache() -> None:
    """The real limit, in a process of its own: lowering the hard limit cannot be undone."""
    script = (
        "import resource\n"
        "resource.setrlimit(resource.RLIMIT_CORE, (0, 0))\n"
        "from types import SimpleNamespace\n"
        "from awere.base.refusal import Refused\n"
        "from awere.sandbox import planning\n"
        "try:\n"
        "    planning._check_core_limit(SimpleNamespace(rlimits={'core': 1}), 'x')\n"
        "except Refused as error:\n"
        "    print(error.refusals[0].why, '|', error.refusals[0].fix)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, check=True
    )
    assert "hard limit RLIMIT_CORE of 0" in done.stdout
    assert "LimitCORE=infinity" in done.stdout


@pytest.fixture
def probe_results(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> list[ProbeResult]:
    results = [
        ProbeResult("filesystem/write", "denied", "allowed"),
        ProbeResult("process/signal", "denied", "allowed"),
        ProbeResult("network/connect", "denied", "denied"),
    ]
    monkeypatch.setattr(planning, "_preflight", _REAL_PREFLIGHT)
    monkeypatch.setattr(planning, "_check_core_limit", lambda *args: None)
    monkeypatch.setattr(
        planning, "probe_root", lambda: SimpleNamespace(digest="sha256:root")
    )
    monkeypatch.setattr(planning, "_probe_cache", lambda *args: tmp_path / "probe-pass")
    monkeypatch.setattr(planning, "run_suite", lambda *args: results)
    return results


@pytest.mark.parametrize("accepted", [(), ("filesystem/write",), ("*",), ("unknown",)])
def test_each_unaccepted_failure_still_refuses(
    tmp_path: Path,
    store: Store,
    image: str,
    probe_results: list[ProbeResult],
    accepted: tuple[str, ...],
) -> None:
    with pytest.raises(Refused) as error:
        plan_of(
            tmp_path,
            store,
            with_image(image),
            request=SandboxRequest(accept_probe_failure=accepted),
        )
    assert codes(error) == ["probe_failed"]
    assert "process/signal" in str(error.value)
    assert not (tmp_path / "probe-pass").exists()


def test_accepted_failures_are_recorded_and_tagged_and_never_cached(
    tmp_path: Path,
    store: Store,
    image: str,
    probe_results: list[ProbeResult],
) -> None:
    accepted = (
        "process/signal",
        "filesystem/write",
        "process/signal",
        "network/connect",
    )
    plan = plan_of(
        tmp_path,
        store,
        with_image(image),
        request=SandboxRequest(accept_probe_failure=accepted),
    )
    document: Any = plan.document
    profile = document["instances"]["x"]["profile"]
    probes = document["probes"]
    failed = ["filesystem/write", "process/signal"]
    assert probes == {
        "suite": planning.suite_digest(),
        "image": "sha256:root",
        "profile_results": {profile: "failed"},
        "failed": {profile: failed},
        "accepted": {profile: failed},
    }
    assert plan.tags == tuple(
        f"containment not as claimed: probe {p} failed" for p in failed
    )
    assert not (tmp_path / "probe-pass").exists()
    # A later attempt must run the suite and require its own acceptance.
    with pytest.raises(Refused) as error:
        plan_of(tmp_path, store, with_image(image))
    assert codes(error) == ["probe_failed"]


def test_a_real_pass_can_be_cached_even_with_unused_acceptances(
    tmp_path: Path,
    store: Store,
    image: str,
    probe_results: list[ProbeResult],
) -> None:
    probe_results[:] = [ProbeResult("filesystem/write", "denied", "denied")]
    first = plan_of(
        tmp_path,
        store,
        with_image(image),
        request=SandboxRequest(accept_probe_failure=("filesystem/write",)),
    )
    assert not first.tags
    assert (tmp_path / "probe-pass").is_file()
    probe_results[:] = [ProbeResult("filesystem/write", "denied", "allowed")]
    second = plan_of(tmp_path, store, with_image(image))
    assert second.document == first.document


def test_probe_setup_failure_cannot_be_accepted(
    tmp_path: Path,
    store: Store,
    image: str,
    probe_results: list[ProbeResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unavailable() -> Any:
        raise ProbeRootError("unavailable")

    monkeypatch.setattr(planning, "probe_root", unavailable)
    with pytest.raises(Refused) as error:
        plan_of(
            tmp_path,
            store,
            with_image(image),
            request=SandboxRequest(
                accept_probe_failure=tuple(r.id for r in probe_results)
            ),
        )
    assert codes(error) == ["probe_failed"]
    assert "cannot run" in str(error.value)


def test_acceptance_does_not_bypass_the_core_limit_precheck(
    tmp_path: Path,
    store: Store,
    image: str,
    probe_results: list[ProbeResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(planning, "_check_core_limit", _REAL_CORE_CHECK)
    monkeypatch.setattr(planning.resource, "getrlimit", lambda which: (0, 0))
    with pytest.raises(Refused) as error:
        plan_of(
            tmp_path,
            store,
            with_image(image),
            request=SandboxRequest(
                accept_probe_failure=tuple(r.id for r in probe_results)
            ),
        )
    assert codes(error) == ["probe_failed"]
    assert "RLIMIT_CORE" in str(error.value)


# Network packages: the guards of an instance's sandbox (S9 9.6.9 item 1) ---------------


def package_manifest(image: str) -> NetworkPackage:
    return read_network_package(
        {
            "format": "awere.network-package",
            "version": 1,
            "package": "test/package",
            "image": {"digest": image},
            "names": ["model.test"],
            "ports": [{"port": 8090, "protocol": "http"}],
            "start": ["bin/serve", "--port", "8090"],
            "readiness": {"port": 8090, "path": "/healthz", "timeout": "30"},
            "concurrency": 4,
        }
    )


def plan_package_of(
    tmp_path: Path,
    store: Store,
    image: str,
    backends: tuple[Any, ...] = (Stand,),
    request: SandboxRequest = SandboxRequest(),
) -> planning.InstancePlan:
    return planning.plan_package(
        "k",
        package_manifest(image),
        request,
        tmp_path / "packages",
        images=store,
        backends=backends,
    )


def test_an_imported_network_package_requires_an_explicit_image_install(
    tmp_path: Path, store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected_pull(*_args: Any) -> None:
        pytest.fail("the network package attempted to pull an image")

    monkeypatch.setattr(planning, "pull", unexpected_pull)
    digest = "sha256:" + "1" * 64
    package = package_manifest(digest)
    reference = "registry.invalid/images/service"
    package = replace(package, image=replace(package.image, reference=reference))
    request = SandboxRequest()
    with pytest.raises(Refused, match="awere install") as planned:
        planning.prepare_package(
            "k",
            package,
            request,
            images=store,
            backends=[Stand()],
            allow_image_pull=False,
        )
    with pytest.raises(Refused, match="awere install") as launched:
        planning.plan_package(
            "k",
            package,
            request,
            tmp_path,
            images=store,
            backends=(Stand,),
            allow_image_pull=False,
        )
    assert codes(planned) == codes(launched) == ["image_install_required"]
    assert f"awere install {reference}@{digest}" in planned.value.refusal.fix


def test_a_network_package_s_sandbox_is_checked_and_probed_at_planning(
    tmp_path: Path, store: Store, image: str, no_preflight: list[str]
) -> None:
    seen: list[SandboxProfile] = []

    class Recording(Stand):
        def command(self, profile: SandboxProfile) -> SandboxCommand:
            seen.append(profile)
            return super().command(profile)

    plan = plan_package_of(tmp_path, store, image, (Recording,))
    assert (plan.level, plan.image) == ("L2", image)
    assert no_preflight == ["network package k"]
    [profile] = seen
    assert profile.command == ("/awere/code/bin/serve", "--port", "8090")
    assert (profile.sockets, len(profile.descriptors)) == (4, 1)
    launched = package_profile(
        root=plan.root,
        image=image,
        image_environment=plan.image_environment,
        start=("bin/serve", "--port", "8090"),
        sockets=4,
        directories=AttemptDirectories("/a", "/a/code", "/a/w", "/a/run", "/a/s"),
        handover=17,
    )
    assert profile.digest() == launched.digest()


def test_a_network_package_is_refused_below_the_core_limit(
    tmp_path: Path, store: Store, image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_suite(*args: Any) -> list[ProbeResult]:
        raise AssertionError("the probes run after the core limit")

    monkeypatch.setattr(planning, "_preflight", _REAL_PREFLIGHT)
    monkeypatch.setattr(planning, "run_suite", no_suite)
    monkeypatch.setattr(planning.resource, "getrlimit", lambda which: (0, 0))
    with pytest.raises(Refused) as error:
        plan_package_of(tmp_path, store, image)
    assert codes(error) == ["probe_failed"]
    assert error.value.refusals[0].stopped == "the sandbox of network package k"
    assert "RLIMIT_CORE" in str(error.value)


def test_a_network_package_s_command_is_checked_before_its_probes(
    tmp_path: Path, store: Store, image: str, no_preflight: list[str]
) -> None:
    class Refusing(Stand):
        def command(self, profile: SandboxProfile) -> SandboxCommand:
            raise CommandRefused("it cannot be expressed", fix="name another")

    with pytest.raises(Refused) as error:
        plan_package_of(tmp_path, store, image, (Refusing,))
    assert codes(error) == ["isolation_unavailable"]
    assert error.value.refusals[0].fix == "name another"
    assert no_preflight == []


def test_a_network_package_accepts_no_probe_failure(
    tmp_path: Path, store: Store, image: str, probe_results: list[ProbeResult]
) -> None:
    every = SandboxRequest(accept_probe_failure=tuple(r.id for r in probe_results))
    with pytest.raises(Refused) as error:
        plan_package_of(tmp_path, store, image, request=every)
    assert codes(error) == ["probe_failed"]
    assert "process/signal" in str(error.value)
    assert not (tmp_path / "probe-pass").exists()


def test_the_probes_of_a_package_profile_make_no_pool(tmp_path: Path) -> None:
    template = package_profile(
        root="/image",
        image="sha256:image",
        image_environment={},
        start=("bin/serve",),
        sockets=4,
        directories=AttemptDirectories.masked(),
        handover=planning.PLANNED_HANDOVER,
    )
    places = {name: tmp_path / name for name in ("code", "scratch", "run", "staging")}
    root = cast(Any, SimpleNamespace(path=tmp_path / "root", digest="sha256:root"))
    probed = probes._profile(template, root, places, 5)
    assert (probed.ports, probed.sockets, probed.handover) == ((), 0, -1)
    assert probed.descriptors == (5,)
    assert probed.rlimits == template.rlimits


def test_install_data_accepts_writable_directories_with_the_same_digest(
    tmp_path: Path,
) -> None:
    source = tmp_path / "writable"
    (source / "inner").mkdir(parents=True)
    (source / "inner" / "file").write_text("data")
    (source / "link").symlink_to("inner/file")
    (source / "executable").write_text("executable")
    (source / "executable").chmod(0o755)
    digest, entry, added = install_data(tmp_path / "pool", source)
    assert added
    assert (entry / "link").is_symlink()
    assert (entry / "executable").stat().st_mode & 0o777 == 0o555
    assert (entry / "inner" / "file").stat().st_mode & 0o222 == 0
    for directory, _, files in os.walk(source):
        for name in files:
            path = Path(directory) / name
            if not path.is_symlink():
                path.chmod(path.stat().st_mode & 0o555)
        sealed(Path(directory))
    assert walk(source) == digest
    assert install_data(tmp_path / "other-pool", source)[0] == digest
    assert install_data(tmp_path / "pool", source) == (digest, entry, False)
    assert list((tmp_path / "pool").iterdir()) == [entry]


def test_a_pool_entry_of_a_world_writable_source_allows_only_the_owner_to_write(
    tmp_path: Path,
) -> None:
    source = tmp_path / "shared"
    (source / "inner").mkdir(parents=True)
    (source / "inner" / "file").write_text("data")
    for directory in (source, source / "inner"):
        directory.chmod(0o777)
    _, entry, added = install_data(tmp_path / "pool", source)
    assert added
    for directory in (entry, entry / "inner"):
        assert directory.stat().st_mode & 0o222 == 0o200


def test_the_data_digest_records_a_link_to_a_directory(tmp_path: Path) -> None:
    trees = []
    for target in ("x", "y"):
        tree = tmp_path / target
        for name in ("x", "y"):
            (tree / name).mkdir(parents=True)
        (tree / "x" / "file").write_text("data")
        (tree / "l").symlink_to(target)
        trees.append(tree)
    first, second = (walk(tree, check_writable=False) for tree in trees)
    assert first != second
    with (trees[0] / "x" / "file").open("rb") as stream:
        file_digest = sources.stream_digest(stream)[0]
    nodes: list[dict[str, Any]] = [
        {"path": "l", "kind": "link", "target": "x"},
        {"path": "x", "kind": "directory"},
        {
            "path": "x/file",
            "kind": "file",
            "digest": file_digest,
            "size": 4,
            "executable": False,
        },
        {"path": "y", "kind": "directory"},
    ]
    assert first == sources.canonical_digest(nodes)
    pool = tmp_path / "pool"
    a, entry_a, _ = install_data(pool, trees[0])
    b, entry_b, added = install_data(pool, trees[1])
    assert (a, b) == (first, second)
    assert added and entry_a != entry_b
    assert os.readlink(entry_b / "l") == "y"


def test_install_data_refuses_a_fifo_before_copying(tmp_path: Path) -> None:
    source = tmp_path / "source"
    source.mkdir()
    os.mkfifo(source / "queue")
    with pytest.raises(sources.SourceRefused) as raised:
        install_data(tmp_path / "pool", source)
    assert raised.value.problem.code == "data_mount_special_file"
    assert not (tmp_path / "pool").exists()


@pytest.mark.timeout(5)
def test_install_data_refuses_a_file_swapped_for_a_fifo_after_the_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    file = source / "file"
    file.write_text("data")

    def swap(root: Path, **options: Any) -> str | None:
        result = walk(root, **options)
        assert root == source and options == {"hashed": False, "check_writable": False}
        file.unlink()
        os.mkfifo(file)
        return result

    monkeypatch.setattr(sources, "walk", swap)
    with pytest.raises(sources.SourceRefused) as raised:
        install_data(tmp_path / "pool", source)
    assert raised.value.problem.code == "data_mount_special_file"
    assert list((tmp_path / "pool").iterdir()) == []


def test_install_data_digests_the_copy_when_the_source_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source"
    source.mkdir()
    file = source / "file"
    file.write_text("before the walk")

    def change(root: Path, **options: Any) -> str | None:
        result = walk(root, **options)
        if root == source:
            file.write_text("after the walk")
        return result

    monkeypatch.setattr(sources, "walk", change)
    digest, entry, _ = install_data(tmp_path / "pool", source)
    assert (entry / "file").read_text() == "after the walk"
    assert walk(entry, check_writable=False) == digest


def test_planned_profile_has_the_framework_bound_data_map(
    tmp_path: Path,
    store: Store,
    image: str,
) -> None:
    import json

    data = tmp_path / "data"
    data.mkdir()
    sealed(data)
    document = with_image(image)
    bindings = path_mount(data)
    lock, manifests = lock_of(
        document, "L2", {"environment": {"AWERE_DATA_MOUNTS": "ignored"}}, bindings
    )
    contained = plan_containment(
        lock,
        manifests,
        SandboxRequest(),
        tmp_path / "run",
        images=store,
        backends=(Stand,),
    )
    manifest = manifests[lock.instances["x"].component.manifest]
    profile = planning.planned_profile(
        contained.instances["x"], lock.instances["x"].launch, manifest
    )
    assert json.loads(profile.environment["AWERE_DATA_MOUNTS"]) == {"x": "/data/x"}


def test_unreadable_child_refuses_every_data_walk(
    tmp_path: Path, store: Store, image: str
) -> None:
    root = tmp_path / "source"
    child = root / "child"
    child.mkdir(parents=True)
    (child / "known").write_text("one")
    child.chmod(0o111)
    root.chmod(0o555)
    try:
        if os.access(child, os.R_OK):
            pytest.skip("user bypasses read permissions")
        for read in (sources.tree_nodes, sources.walk):
            with pytest.raises(OSError):
                read(root)
        with pytest.raises(Refused) as error:
            plan_of(
                tmp_path, store, with_image(image), bindings={"x": {"path": str(root)}}
            )
        assert codes(error) == ["data_unavailable"]
    finally:
        root.chmod(0o755)
        child.chmod(0o755)


@pytest.mark.parametrize(
    "lost",
    [
        "",
        "suite/ran",
        "filesystem/interrupted",
        "process/control: child",
        "process/the declared connection reaches the framework",
    ],
)
def test_incomplete_preflight_is_never_waived(
    tmp_path: Path,
    store: Store,
    image: str,
    probe_results: list[ProbeResult],
    lost: str,
) -> None:
    outcome = "error" if lost == "filesystem/interrupted" else "lost"
    probe_results[:] = [ProbeResult(lost, "ran", outcome)] if lost else []
    with pytest.raises(Refused, match="probe_failed"):
        plan_of(
            tmp_path,
            store,
            with_image(image),
            request=SandboxRequest(accept_probe_failure=(lost,)),
        )
    assert not (tmp_path / "probe-pass").exists()


def test_limits_rechecked_before_cache(
    tmp_path: Path,
    store: Store,
    image: str,
    probe_results: list[ProbeResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe_results[:] = [ProbeResult("process/test", "ok", "ok")]
    plan_of(tmp_path, store, with_image(image))
    monkeypatch.setattr(
        planning.resource,
        "getrlimit",
        lambda kind: (
            (1024, 1024)
            if kind == resource.RLIMIT_NOFILE
            else (resource.RLIM_INFINITY, resource.RLIM_INFINITY)
        ),
    )
    with pytest.raises(Refused, match="NOFILE"):
        plan_of(tmp_path, store, with_image(image))


def test_no_boot_id_disables_cache(
    tmp_path: Path,
    store: Store,
    image: str,
    probe_results: list[ProbeResult],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(planning, "_boot_id", lambda: "")
    probe_results[:] = [ProbeResult("process/test", "ok", "ok")]
    plan_of(tmp_path, store, with_image(image))
    assert not (tmp_path / "probe-pass").exists()


def test_lost_sibling_is_incomplete(tmp_path: Path) -> None:
    output = tmp_path / "out"
    output.write_text('{"accepted":0}')
    sibling: Any = SimpleNamespace(
        out=output,
        stop=lambda: None,
        framework_end=SimpleNamespace(sendall=lambda data: None),
        process=SimpleNamespace(returncode=0),
    )
    with pytest.raises(ValueError):
        probes._accepted(sibling)
    output.write_text('{"accepted":0,"stopped":true}')
    assert probes._accepted(sibling) == 0


def test_planned_profile_includes_launch_bindings(
    tmp_path: Path, store: Store, image: str
) -> None:
    lock, manifests = lock_of(with_image(image), "L2")
    plan = plan_of(tmp_path, store, with_image(image)).instances["x"]
    profile = planning.planned_profile(
        plan, lock.instances["x"].launch, next(iter(manifests.values()))
    )
    assert profile.environment["AWERE_NETWORK_BINDINGS"] == "{}"


def test_routed_launch_matches_plan_and_rejects_drift(
    tmp_path: Path, store: Store, image: str
) -> None:
    from dataclasses import replace

    from awere.launch.local import launch_profile
    from awere.localrun.hosts import _sandbox
    from awere.localrun.network import route_table

    lock, manifests = lock_of(with_image(image), "L2")
    use = replace(
        lock.instances["x"],
        network=("test.example",),
        network_bindings={"api": "test.example"},
    )
    lock = replace(
        lock,
        instances={"x": use},
        network={
            "routes": {"test.example": {"scheme": "https", "base": {"port": 8033}}}
        },
    )
    result = plan_containment(
        lock,
        manifests,
        SandboxRequest(),
        tmp_path,
        images=store,
        backends=(Stand,),
        network=route_table(lock, manifests),
    )
    plan = result.instances["x"]
    sandbox = _sandbox(plan, next(iter(manifests.values())), tmp_path)
    assert sandbox is not None
    spec: Any = SimpleNamespace(
        listeners=(18080, 8033),
        environment={
            **use.launch.environment,
            "AWERE_DATA_MOUNTS": "{}",
            "AWERE_NETWORK_BINDINGS": '{"api":"test.example"}',
        },
        memory_mib=use.launch.memory_mib,
        gpu=use.launch.gpu,
    )
    command = (str(tmp_path / use.launch.host[0]), *use.launch.host[1:])
    actual = launch_profile(
        spec, sandbox, tmp_path, tmp_path, command, 7, handover=8, trust="/host/ca"
    )
    document: Any = result.document
    assert actual.digest() == document["instances"]["x"]["profile"]
    assert actual.environment["HTTPS_PROXY"] and len(actual.descriptors) == 2
    spec.listeners = (18080,)
    with pytest.raises(CommandRefused, match="profile"):
        launch_profile(
            spec, sandbox, tmp_path, tmp_path, command, 7, handover=8, trust="/host/ca"
        )


@pytest.mark.parametrize(
    "result",
    [
        '{"probes":[]}',
        '{"probes":[{}]}',
        '{"probes":[{"id":"process/test","expected":"a","observed":"a"}]}',
    ],
)
def test_unfinished_probe_output_is_incomplete(tmp_path: Path, result: str) -> None:
    output = tmp_path / "result"
    output.write_text(result)
    probe: Any = SimpleNamespace(
        out=output,
        err=tmp_path / "err",
        process=SimpleNamespace(returncode=0),
        gpu_devices=None,
    )
    assert probes._read(probe, "token")[0].id == "suite/ran"


def test_complete_results_require_success_and_every_requested_group() -> None:
    raw = b'{"token":"","completed":["package"],"probes":[{"id":"package/test","expected":"a","observed":"a","detail":""}]}'
    assert probes.completed_results(raw, 0, "", ("package",))[0].passed
    with pytest.raises(ValueError):
        probes.completed_results(raw, 1, "", ("package",))
    with pytest.raises(ValueError):
        probes.completed_results(raw, 0, "", ("package", "routes"))


@pytest.mark.parametrize("listening", [False, True])
def test_sibling_waits_for_stop_and_checks_listeners(
    listening: bool, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from unittest.mock import Mock

    from awere.sandbox import probe_program

    channel = Mock()
    channel.recv.side_effect = [TimeoutError, TimeoutError, b"s"]
    tcp, unix = Mock(), Mock()
    for handle in (tcp, unix):
        handle.accept.side_effect = BlockingIOError
        handle.getsockopt.return_value = True
    unix.getsockopt.return_value = listening
    monkeypatch.setattr(
        probe_program,
        "config",
        {"sibling_tcp4": 1, "sibling_abstract": "test", "declared": 2},
    )
    monkeypatch.setattr(socket, "socket", Mock(side_effect=[tcp, unix, channel]))
    if listening:
        probe_program.listen()
        assert '"stopped": true' in capsys.readouterr().out
    else:
        with pytest.raises(RuntimeError, match="lost sibling listener"):
            probe_program.listen()
    assert channel.recv.call_count == 3


def test_held_launch_refuses_lower_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    from unittest.mock import Mock

    from awere.sandbox.backend import limit_process

    prlimit = Mock(return_value=(1024, 1024))
    monkeypatch.setattr(resource, "prlimit", prlimit)
    with pytest.raises(OSError, match="NOFILE"):
        limit_process(99, {"nofile": 65536})
    prlimit.assert_called_once_with(99, resource.RLIMIT_NOFILE)


@pytest.mark.parametrize("scheme", ["https", "http"])
def test_component_check_declarations_use_the_admitted_route_profile(
    tmp_path: Path,
    store: Store,
    image: str,
    monkeypatch: pytest.MonkeyPatch,
    scheme: str,
) -> None:
    import asyncio
    from dataclasses import replace
    from unittest.mock import AsyncMock, Mock

    from awere.component_conformance import checks
    from awere.component_conformance.report import ComponentReport
    from awere.launch.local import launch_profile
    from awere.localrun import run as local_run
    from awere.localrun.network import NetworkTesting, route_table
    from awere.localrun.options import AttemptOptions

    lock, manifests = lock_of(with_image(image), "L2")
    use = replace(lock.instances["x"], network=("secure.test",))
    lock = replace(
        lock,
        instances={"x": use},
        network={
            "routes": {
                "secure.test": {
                    "scheme": scheme,
                    "target": "real",
                    "base": {"port": 8033},
                }
            }
        },
    )
    settings = checks.Settings(
        ("x",),
        frozenset({"declarations"}),
        {},
        1,
        tmp_path,
        network=NetworkTesting(
            {"secure.test": ("127.0.0.1", 9443)}, "upstream test CA"
        ),
    )
    suite = checks._Suite(
        {},
        Mock(
            data_pool=Mock(return_value=None),
            network_package=None,
            manifest=manifests.__getitem__,
        ),
        settings,
        ComponentReport(("x",)),
    )
    suite.lock, suite.manifests = lock, manifests
    suite.policy = checks.run_policy(lock, manifests)
    suite.containment = plan_containment(
        lock,
        manifests,
        SandboxRequest(),
        tmp_path,
        images=store,
        backends=(Stand,),
        network=route_table(lock, manifests),
    )
    ca = "mediator CA" if scheme == "https" else ""

    async def start(network):
        assert network.mediator.trust is None and network.pin_ports == ()
        network.mediator.ca = ca

    monkeypatch.setattr("awere.network.attempt.NetworkAttempt.start", start)
    monkeypatch.setattr("awere.network.attempt.NetworkAttempt.shutdown", AsyncMock())
    listener = Mock()
    listen = AsyncMock()
    monkeypatch.setattr("awere.network.attempt.NetworkAttempt.listen", listen)
    observed = []

    async def launch(pool, launched):
        manifest = next(iter(manifests.values()))
        spec = pool._launch_spec(launched, use.launch, manifest, tmp_path, tmp_path, {})
        command = (str(tmp_path / use.launch.host[0]), *use.launch.host[1:])
        actual = launch_profile(
            spec,
            spec.sandbox,
            tmp_path,
            tmp_path,
            command,
            7,
            handover=8 if spec.listeners else -1,
            trust="/host/ca" if spec.trust else "",
        )
        assert spec.trust == ca
        assert actual.ports == (18080, 8033)
        observed.append(actual.digest())
        return Mock(listeners={18080: listener})

    monkeypatch.setattr(checks.ConformanceHosts, "launch", launch)
    monkeypatch.setattr(checks.ConformanceHosts, "close", AsyncMock())
    asyncio.run(suite.declarations())
    profile = suite.containment.instances["x"].profile
    assert profile is not None
    assert observed == [profile.digest()]
    listen.assert_awaited_once()
    listener.close.assert_called_once()

    # For live launches the resolved mediator configuration includes the test
    # options. Only its listener layout and CA binding belong in the host profile.
    admitted = []

    def admit(*args, **kwargs):
        admitted.append(kwargs["network"])
        return planning.prepare_containment(
            *args, **kwargs, images=store, backends=(Stand,)
        )

    monkeypatch.setattr(local_run, "prepare_containment", admit)
    monkeypatch.setattr(local_run, "resolved_schemas", lambda *args: [])
    monkeypatch.setattr("awere.localrun.network.check_upstream_trust", Mock())
    prepared = local_run.prepare_local(
        lock,
        suite.resolver,
        tmp_path,
        AttemptOptions(network_testing=settings.network),
        manifests,
        checks.scheduler_spec(lock),
        operation="run",
        policy=local_run.run_policy(lock, manifests),
        notices=(),
    )
    prepared.begin(tmp_path)
    hosts, live = prepared.hosts, prepared.planned.network
    assert live is not None and admitted[0] is live.table
    assert live.mediator.trust == "upstream test CA"
    assert live.table.routes[0].address == ("127.0.0.1", 9443)
    assert live.pin_ports == (9443,)
    assert hosts.containment is not None
    assert hosts.containment.instances["x"].profile == profile


def test_scratch_link_checks_both_parent_and_target(tmp_path, monkeypatch):
    from awere.directories.verification import _unprotected_directory

    target = tmp_path / "target"
    target.mkdir(mode=0o700)
    holder = tmp_path / "holder"
    holder.mkdir(mode=0o700)
    link = holder / "link"
    link.symlink_to(target)
    scratch = link / "scratch"
    scratch.mkdir(mode=0o700)
    assert _unprotected_directory(scratch) is None
    # The test runner may itself use a private directory above tmp_path.
    lstat = Path.lstat

    def visible(path):
        info = lstat(path)
        if path in tmp_path.parents or path == tmp_path:
            return os.stat_result((stat.S_IFDIR | 0o755, *info[1:]))
        return info

    monkeypatch.setattr(Path, "lstat", visible)
    holder.chmod(0o775)
    assert _unprotected_directory(scratch) == holder
    holder.chmod(0o700)
    target.chmod(0o775)
    assert _unprotected_directory(scratch) == target


def test_a_private_temporary_directory_under_a_group_writable_parent_is_refused(
    tmp_path, store, monkeypatch
):
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("original")
    with tempfile.TemporaryDirectory(prefix="awere-scratch-test-", dir="/tmp") as name:
        parent = Path(name)
        parent.chmod(0o775)
        scratch = parent / "private"
        scratch.mkdir(mode=0o700)
        pool = parent / "pool"
        digest, _, _ = install_data(pool, data)
        monkeypatch.setenv("TMPDIR", str(scratch))
        monkeypatch.setattr(tempfile, "tempdir", None)
        with pytest.raises(Refused) as error:
            plan_of(
                tmp_path,
                store,
                manifest(),
                level="debug",
                bindings={"x": {"digest": digest}},
                data_pool=pool,
            )
        assert not list(scratch.iterdir())
    assert codes(error) == ["data_unavailable"]
    (problem,) = error.value.refusals
    assert problem.why.startswith(f"other users can change {parent}, ")
    assert "group-writable" in problem.why and "chmod g-w" in problem.fix
    assert "TMPDIR" in problem.fix and "every directory above" in problem.fix
    assert "sticky directory such as /tmp" in problem.fix


@pytest.mark.parametrize("level", ["debug", "L2"])
def test_shared_pool_is_checked_and_mounted_from_a_private_copy(
    tmp_path, store, image, level
):
    data = tmp_path / "data"
    data.mkdir()
    (data / "file").write_text("original")
    pool = tmp_path / "shared"
    digest, entry, _ = install_data(pool, data)
    pool.chmod(0o775)
    component = with_image(image) if level == "L2" else manifest()
    plan = plan_of(
        tmp_path,
        store,
        component,
        level=level,
        bindings={"x": {"digest": digest}},
        data_pool=pool,
    )
    instance = plan.instances["x"]
    checked = Path(instance.data_mounts["x"])
    entry.rename(tmp_path / "moved")
    assert (checked / "file").read_text() == "original"
    assert instance.read_only[0].source == str(checked)
    if instance.profile:
        assert str(checked) in {bind.source for bind in instance.profile.binds}
    (tmp_path / "moved").rename(entry)
    (entry / "extra").touch()
    with pytest.raises(Refused, match="data_modified"):
        plan_of(
            tmp_path,
            store,
            component,
            level=level,
            bindings={"x": {"digest": digest}},
            data_pool=pool,
        )


@pytest.mark.parametrize("count", [1, 2])
def test_device_record_follows_the_grant_and_its_cached_check(
    tmp_path: Path,
    store: Store,
    image: str,
    monkeypatch: pytest.MonkeyPatch,
    probe_results: list[ProbeResult],
    count: int,
) -> None:
    from awere.base.digest import canonical_digest
    from awere.cli.output import _containment_lines
    from awere.sandbox import apptainer, check
    from tests.unit.test_sandbox_apptainer import program, uuid

    monkeypatch.setenv("AWERE_IMAGE_STORE", str(store.root))
    monkeypatch.setattr(planning, "_boot_id", lambda: "test-boot")
    driver = tmp_path / "module-version"
    driver.write_text("99.7.1\n")
    monkeypatch.setattr(apptainer, "DRIVER_VERSION_PATH", driver)
    pci = tmp_path / "pci"
    monkeypatch.setattr(apptainer, "PCI_DEVICES", pci)
    gpus = tuple(
        apptainer.Gpu(uuid(i), i, f"0000:0{i}:00.0", f"Board {i}") for i in (0, 1)
    )
    for gpu in gpus:
        place = pci / gpu.bus
        place.mkdir(parents=True)
        (place / "vendor").write_text("0xAbCd\n")
        (place / "device").write_text(f"0xAB0{gpu.minor}\n")
    backend = apptainer.Apptainer(program(tmp_path / "site", "exit 64"), gpus=gpus)
    paths = ("/opt/driver/example", "/dev/nvidia1", "/opt/driver/example")
    if count == 2:
        paths += ("/dev/nvidia0",)
    probe_results[:] = [ProbeResult("filesystem/test", "ok", "ok", gpu_mounts=paths)]

    def planned() -> planning.ContainmentPlan:
        return plan_of(
            tmp_path,
            store,
            with_image(image),
            backends=(lambda: backend,),
            launch={
                "resources": {"gpu": count},
                "environment": {"CUDA_VISIBLE_DEVICES": f"{uuid(1)},{uuid(0)}"},
            },
        )

    # A pass without an inventory cannot supply the digest.
    (tmp_path / "probe-pass").write_text("1\n")
    plan = planned()
    profile = plan.instances["x"].profile
    report = check.containment_report(backend, "L2", profile, None, probe_results)
    expected = [
        {
            "kind": "gpu",
            "driver": "nvidia",
            "driver_version": "99.7.1",
            "model": f"Board {i}",
            "pci": f"abcd:ab0{i}",
        }
        for i in (1, 0)
    ][:count]
    record: Any = plan.document
    row = record["instances"]["x"]
    assert row["devices"] == expected
    assert row["gpu_mounts_digest"] == canonical_digest(report["gpu_mounts"])
    monkeypatch.setattr(
        planning, "run_suite", lambda *args: pytest.fail("expected cache hit")
    )
    assert planned().document == plan.document
    line = _containment_lines(cast(Any, SimpleNamespace(containment=record)))[0]
    assert "Board 1" in line and "99.7.1" in line
    if count == 2:
        assert line.index("Board 1") < line.index("Board 0")


def test_device_record_omits_unavailable_facts(
    tmp_path: Path,
    store: Store,
    image: str,
    monkeypatch: pytest.MonkeyPatch,
    probe_results: list[ProbeResult],
) -> None:
    from awere.sandbox import apptainer
    from tests.unit.test_sandbox_apptainer import program, uuid

    monkeypatch.setenv("AWERE_IMAGE_STORE", str(store.root))
    monkeypatch.delenv("CUDA_VISIBLE_DEVICES", raising=False)
    monkeypatch.setattr(apptainer, "DRIVER_VERSION_PATH", tmp_path / "missing")
    monkeypatch.setattr(apptainer, "NVRM_VERSION_PATH", tmp_path / "missing")
    monkeypatch.setattr(apptainer, "PCI_DEVICES", tmp_path)
    gpu = apptainer.Gpu(uuid(0), 0, "0000:01:00.0")
    (tmp_path / gpu.bus).mkdir()
    (tmp_path / gpu.bus / "vendor").write_text("0x1234")
    (tmp_path / gpu.bus / "device").write_text("bad")
    backend = apptainer.Apptainer(program(tmp_path / "site", "exit 64"), gpus=(gpu,))
    probe_results[:] = [
        ProbeResult("filesystem/test", "ok", "ok", gpu_mounts=("/dev/nvidia0",))
    ]
    plan = plan_of(
        tmp_path,
        store,
        with_image(image),
        backends=(lambda: backend,),
        launch={"resources": {"gpu": 1}},
    )
    record: Any = plan.document
    assert record["instances"]["x"]["devices"] == [{"kind": "gpu", "driver": "nvidia"}]


def test_debug_does_not_record_requested_devices(tmp_path: Path, store: Store) -> None:
    plan = plan_of(
        tmp_path, store, manifest(version=1), "debug", launch={"resources": {"gpu": 1}}
    )
    assert plan.document["instances"] == {"x": {"level": "debug"}}


def test_a_different_gpu_selection_cannot_reuse_the_mount_digest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.sandbox.check import reference_profile
    from awere.sandbox.proberoot import ProbeRoot

    monkeypatch.setenv("AWERE_IMAGE_STORE", str(tmp_path / "images"))
    profile = reference_profile(ProbeRoot(tmp_path, "sha256:" + "a" * 64), {"gpu": 1})
    backend = Stand("apptainer", gpu=True)
    first, second = (
        planning._probe_cache(backend, profile, profile.image, "boot", (path,))
        for path in ("/dev/nvidia0", "/dev/nvidia1")
    )
    assert first != second


def test_unrepresentable_memory_request_is_refused_before_probing(
    tmp_path: Path, store: Store, image: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from awere.sandbox import check
    from awere.sandbox.proberoot import ProbeRoot

    monkeypatch.setattr(check, "probe_root", lambda: ProbeRoot(tmp_path, image))
    monkeypatch.setattr(check, "run_suite", lambda *a, **k: pytest.fail("cannot probe"))
    resources = {"memory_mib": 1 << 44}
    with pytest.raises(Refused, match="memory_mib") as error:
        check.run_check(resources=resources, backends=(Stand,))
    assert codes(error) == ["isolation_unavailable"]
    with pytest.raises(Refused, match="memory_mib") as error:
        plan_of(tmp_path, store, with_image(image), launch={"resources": resources})
    assert codes(error) == ["isolation_unavailable"]
