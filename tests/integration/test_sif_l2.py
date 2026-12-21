"""Imported SIF roots run components at L2 on bubblewrap and Apptainer.

AWERE_TEST_BACKEND=apptainer selects the Apptainer backend. AWERE_TEST_SIF is an optional read-only
site image; it is always imported into a scratch store.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from awere.image.operations import import_file
from awere.image.store import Store
from awere.localrun.run import run_local
from awere.sandbox import planning
from tests.integration.test_sandbox_l2 import package, reports, spec
from tests.support.run_runs import run
from tests.support.sandbox_image import (
    BACKEND,
    install_host_image,
    needs_network_backend,
    sandbox_backend,
)
from tests.support.sdk_examples import local_resolver
from tests.support.sif_fixtures import build_sif, environment, needs_squashfs

pytestmark = [pytest.mark.integration, needs_network_backend, needs_squashfs]


def _run_component(
    tmp_path: Path, store: Store, digest: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("AWERE_IMAGE_STORE", str(store.root))
    monkeypatch.setattr(planning, "BACKENDS", (sandbox_backend,))
    package(tmp_path, digest)
    result = run(run_local(spec(), local_resolver(tmp_path), tmp_path / "run", seed=1))
    assert result.state == "succeeded", result.failures
    containment, seen, _ = reports(tmp_path / "run")
    entry = containment["instances"]["a"]
    assert (entry["level"], entry["backend"], entry["image"]) == ("L2", BACKEND, digest)
    assert containment["probes"]["profile_results"] == {entry["profile"]: "passed"}
    assert seen and seen[0]["scratch"] == "/awere/work"


def test_component_runs_from_imported_sif_at_l2(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    donor = Store(tmp_path / "donor")
    donor_digest = install_host_image(donor, tmp_path)
    root = donor.rootfs(donor_digest)
    environment(root, 'export PATH="/usr/bin:/bin"\nexport IMAGE_VARIABLE=1\n')
    # Import skips parsing this unsupported script, then drops its whole directory.
    # The execution markers must remain absent, including before Apptainer's stage.
    marker = tmp_path / "script-ran-on-host"
    environment(
        root, f'touch "{marker}"\ntouch /awere/work/script-ran\n', "90-environment.sh"
    )
    assert (root / ".singularity.d/env/90-environment.sh").is_file()
    path = build_sif(root, tmp_path / "environment.sif")
    store = Store(tmp_path / "images")
    info, _ = import_file(
        store,
        path,
        no_image_environment=True,
        environment=("PATH=/usr/bin:/bin", "IMAGE_VARIABLE=1"),
    )
    assert not os.path.lexists(info.path / "rootfs/.singularity.d")
    assert not marker.exists()
    _run_component(tmp_path, store, info.digest, monkeypatch)
    assert not marker.exists()
    assert not list((tmp_path / "run").rglob("script-ran"))


@pytest.mark.skipif(
    not os.environ.get("AWERE_TEST_SIF"),
    reason="AWERE_TEST_SIF must name a read-only site SIF",
)
def test_site_sif_probe_component(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = Path(os.environ["AWERE_TEST_SIF"])
    before = source.stat()
    store = Store(tmp_path / "images")
    info, _ = import_file(store, source)
    _run_component(tmp_path, store, info.digest, monkeypatch)
    after = source.stat()
    assert (after.st_size, after.st_mtime_ns, after.st_ino) == (
        before.st_size,
        before.st_mtime_ns,
        before.st_ino,
    )
