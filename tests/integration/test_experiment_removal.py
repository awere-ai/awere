"""The experiment owner can delete the whole directory with rm."""

from __future__ import annotations

import json
import shutil
import stat
import subprocess
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from awere.attempt.store import RunStore
from awere.base.experiment_layout import STORE
from awere.directories import verification
from awere.experiment.directory import Experiment
from awere.image.store import Store
from awere.release.packing import pack
from awere.sandbox.planning import BACKENDS
from tests.integration.test_cli import call
from tests.support.bound_data import prepare
from tests.support.releases import write_release
from tests.support.sandbox_image import install_host_image
from tests.support.sdk_schemas import SCHEMAS

pytestmark = pytest.mark.integration


@pytest.mark.parametrize("level", ["debug", "L2"])
def test_rm_removes_an_experiment_with_runs_pools_sources_and_exports(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, level: str
) -> None:
    image = None
    backend: list[str] = []
    if level == "L2":
        unavailable = []
        for make_backend in BACKENDS:
            candidate = make_backend()
            if (reason := candidate.availability().reason) is None:
                backend = ["--backend", candidate.name]
                break
            unavailable.append(reason)
        else:
            pytest.skip(". ".join(unavailable))
        store = Store(tmp_path / "images")
        monkeypatch.setenv("AWERE_IMAGE_STORE", str(store.root))
        image = install_host_image(store, tmp_path / "image-build")

    project = tmp_path / "experiment"
    monkeypatch.delenv("AWERE_DATA_CHECK", raising=False)
    monkeypatch.setattr(verification, "_MIN_SIZE", 1)
    monkeypatch.setattr(verification, "_filesystem", lambda _: "ext4")
    monkeypatch.setattr(
        verification,
        "time",
        SimpleNamespace(time_ns=lambda: time.time_ns() + 3 * 10**9),
    )
    assert call("init", project).status == 0
    experiment = Experiment(project)
    document, _, original_data = prepare(tmp_path / "authoring", image=image)
    source = project / "release-source"
    shutil.copytree(
        Path(document["components"]["reader"]["path"]), source / "components/reader"
    )
    schema = SCHEMAS["example.config", "1.0"]
    assert isinstance(schema, dict)
    write_release(source, "example", [schema])
    release = pack(source, project / "release")
    installed = call("install", release.path, "-e", project, "--json")
    assert installed.status == 0, installed.err

    (original_data / "nested").mkdir()
    (original_data / "nested" / "tool").write_text("#!/bin/sh\n")
    (original_data / "nested" / "tool").chmod(0o755)
    data = call("install", "--data", original_data, "-e", project, "--json")
    assert data.status == 0, data.err
    # Exercise removal of a verification record even under a shared umask.
    experiment.data_directory.chmod(0o755)
    digest = data.document["digest"]
    document["components"]["reader"] = {"digest": release.components["reader"].digest}
    document["instances"]["reader"]["data_bindings"]["corpus"] = {"digest": digest}
    spec = project / "run-spec.json"
    spec.write_text(json.dumps(document))
    result = call("run", spec, "-e", project, *backend, "--json")
    assert result.status == 0, result.err or result.out
    run_id = result.document["run_id"]
    source_export = project / "source.awere-run"
    assert (
        call("export", "run", run_id, "-e", project, "--out", source_export).status == 0
    )
    assert call("remove", "run", run_id, "-e", project, "--confirm").status == 0
    imported = call("import", source_export, "-e", project, "--json")
    assert imported.status == 0, imported.err or imported.out
    result = call("run", spec, "-e", project, *backend, "--json")
    assert result.status == 0, result.err or result.out
    assert result.document["state"] == "succeeded"

    document["instances"]["reader"]["config"] = {"name": "fail"}
    spec.write_text(json.dumps(document))
    result = call("run", spec, "-e", project, *backend, "--json")
    assert result.status == 1, result.err or result.out
    assert result.document["state"] == "failed"
    failed = experiment.runs_directory / result.document["run_id"]
    with RunStore(failed / STORE, read_only=True) as recorded:
        assert recorded.attempts()

    archive = project / "experiment.awere-exp"
    exported = call(
        "export",
        "experiment",
        "-e",
        project,
        "--out",
        archive,
        "--data",
        "--allow-unencrypted",
        "--json",
    )
    assert exported.status == 0, exported.err or exported.out

    loaded = tmp_path / "loaded"
    unpacked = call("init", loaded, "--from", archive, "--json")
    assert unpacked.status == 0, unpacked.err or unpacked.out
    for directory in (project, loaded):
        stored = Experiment(directory)
        (source,) = stored.sources_directory.iterdir()
        assert stat.S_IMODE(source.stat().st_mode) == 0o444
        assert any(stored.pool.directory.iterdir())
        assert any(stored.schema_pool.directory.iterdir())
        assert len(list(stored.runs_directory.iterdir())) == 2
        entry = stored.data_directory / digest.replace(":", "-", 1)
        assert verification.verification_record(entry).exists() == (
            directory == project
        )
        assert stat.S_IMODE((entry / "file").stat().st_mode) == 0o444
        assert stat.S_IMODE((entry / "nested" / "tool").stat().st_mode) == 0o555
        assert all(
            path.stat().st_mode & stat.S_IWUSR
            for path in directory.rglob("*")
            if not path.is_symlink() and path.is_dir()
        )
        removed = subprocess.run(
            ["rm", "-rf", directory], capture_output=True, text=True
        )
        assert removed.returncode == 0, removed.stderr
        assert not directory.exists()
