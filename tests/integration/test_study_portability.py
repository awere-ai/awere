"""The 0.9 clone and exported-study workflows through the installed CLI."""

from __future__ import annotations

import errno
import json
import os
import shutil
import socket
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest

from awere import runs
from awere.attempt.records import ATTEMPT_STARTED
from awere.attempt.store import RunStore
from awere.export.experiment_export import ExperimentExport
from awere.sandbox.bubblewrap import Bubblewrap
from tests.support.cli_documents import check
from tests.support.packing import pack_sdk
from tests.support.releases import write_release
from tests.support.sandbox_image import write_host_image
from tests.support.sdk_schemas import SCHEMAS

RELEASE = "test.portability"
VERSION = "0.1.0"
DATA = "portable sample"

READER = """
import awere_sdk as sdk

@sdk.schema(id="example.config", version="1.0")
class Config(sdk.Struct):
    name: str = "agent"

class Reader(sdk.Component[Config, int]):
    deterministic = True
    IMAGE_DECLARATION
    corpus = sdk.Data(mount="/data/corpus", mode="ro", bound=True)
    tick = sdk.Timer()

    def initialize(self, ctx, config):
        ctx.set_timer(self.tick, after=1)
        return 0

    @tick.handler
    def on_tick(self, ctx, event):
        ctx.evidence({"sample": (self.corpus.path / "file").read_text()})
        self.state += 1
        ctx.set_timer(self.tick, after=1)
"""

# L2 also isolates each host's network namespace. This guard catches an unintended
# registry lookup or internet connection by the framework process itself.
OFFLINE_CLI = """
import runpy
import socket
import sys

def offline(event, args):
    if event in ("socket.connect", "socket.sendto", "socket.sendmsg") and args[0].family in (
        socket.AF_INET, socket.AF_INET6
    ):
        raise AssertionError("unexpected network connection in the offline CLI")
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        raise AssertionError("unexpected network name lookup in the offline CLI")

sys.addaudithook(offline)
runpy.run_module("awere", run_name="__main__")
"""


class Account:
    def __init__(self, home: Path, *, offline: bool = False) -> None:
        home.mkdir()
        runtime = home / "run"
        runtime.mkdir(mode=0o700)
        scratch = home / "tmp"
        scratch.mkdir()
        self.home = home
        self.environment = {
            "PATH": os.environ["PATH"],
            "HOME": str(home),
            "XDG_CACHE_HOME": str(home / "cache"),
            "XDG_CONFIG_HOME": str(home / "config"),
            "XDG_CONFIG_DIRS": str(home / "config-dirs"),
            "XDG_DATA_HOME": str(home / "data"),
            "XDG_DATA_DIRS": str(home / "data-dirs"),
            "XDG_STATE_HOME": str(home / "state"),
            "XDG_RUNTIME_DIR": str(runtime),
            "TMPDIR": str(scratch),
            "PYTHONDONTWRITEBYTECODE": "1",
            "GIT_CONFIG_NOSYSTEM": "1",
        }
        self.command = [
            sys.executable,
            *(("-c", OFFLINE_CLI) if offline else ("-m", "awere")),
        ]

    def cli(
        self, *args: str | Path, cwd: Path | None = None, status: int = 0
    ) -> dict[str, Any]:
        finished = subprocess.run(
            [*self.command, *map(str, args), "--json"],
            cwd=cwd or self.home,
            env=self.environment,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=120,
        )
        assert finished.returncode == status, (args, finished.stdout, finished.stderr)
        for line in finished.stderr.splitlines():
            if line.startswith("{"):
                check(json.loads(line))
        document = json.loads(finished.stdout)
        check(document)
        return document

    def git(self, *args: str | Path, data: bytes | None = None) -> None:
        finished = subprocess.run(
            ["git", *map(str, args)],
            env=self.environment,
            input=data,
            capture_output=True,
            timeout=30,
        )
        assert finished.returncode == 0, finished.stderr.decode()


def _need_sockets(*, l2: bool = False) -> None:
    """Probe the local transports before any run, so CLI failures remain failures."""
    try:
        sender, receiver = socket.socketpair()
        with sender, receiver:
            sender.sendall(b".")
            assert receiver.recv(1) == b"."
        with (
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as listener,
            socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client,
        ):
            listener.bind(b"\0awere-portability-" + os.urandom(16).hex().encode())
            listener.listen()
            client.connect(listener.getsockname())
            peer, _ = listener.accept()
            peer.close()
        if l2:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as tcp:
                tcp.bind(("127.0.0.1", 0))
    except OSError as error:
        if error.errno not in (errno.EPERM, errno.EACCES, errno.EAFNOSUPPORT):
            raise
        pytest.skip(f"local Unix sockets are unavailable: {error}")


@dataclass(frozen=True)
class Study:
    account: Account
    project: Path
    release: Path
    dataset: Path


def _study(
    base: Path, *, image: str | None = None, layout: Path | None = None
) -> Study:
    account = Account(base / "author", offline=image is not None)
    if layout is not None:
        account.cli("install", layout)
    code = base / "code"
    code.mkdir()
    (code / "reader.py").write_text(
        READER.replace(
            "IMAGE_DECLARATION",
            "" if image is None else f"image = sdk.Image({image!r})",
        )
    )
    config = cast("dict[str, Any]", SCHEMAS["example.config", "1.0"])
    source = write_release(base / "release-source", RELEASE, [config])
    pack_sdk(code, source / "components" / "reader")
    release = base / "release"
    account.cli("release", "pack", source, "-o", release)
    dataset = base / "dataset"
    dataset.mkdir()
    (dataset / "file").write_text(DATA)
    project = base / "project"
    account.cli("init", project)
    account.cli("install", release, cwd=project)
    account.cli("install", "--data", dataset, "--name", "corpus", cwd=project)
    spec = base / "baseline.json"
    spec.write_text(
        json.dumps(
            {
                "format": "awere.run-spec",
                "version": 1,
                "components": {
                    f"{RELEASE}.reader": VERSION,
                },
                "instances": {
                    "reader": {
                        "component": f"{RELEASE}.reader",
                        "data_bindings": {"corpus": {"name": "corpus"}},
                    },
                },
                "options": {
                    "isolation": "debug" if image is None else "L2",
                    "end": {"logical_end": "3"},
                    "checkpoints": ["1"],
                },
            }
        )
    )
    account.cli("add", "spec", "baseline", spec, cwd=project)
    return Study(account, project, release, dataset)


def _archive_roots(archive: Path) -> dict[str, str]:
    with ExperimentExport(archive) as opened:
        return {run.run_id: run.content_root for run in opened.verified.runs}


def _run_id(document: dict[str, Any]) -> str:
    assert document["state"] == "succeeded"
    return document["run_id"]


@pytest.mark.parametrize("isolation", ["debug", "L2"])
def test_clean_account_continues_exported_study(tmp_path: Path, isolation: str) -> None:
    l2 = isolation == "L2"
    _need_sockets(l2=l2)
    if l2:
        availability = Bubblewrap().availability()
        if not availability.available:
            pytest.skip(f"L2 bubblewrap unavailable: {availability.reason}")
    layout = tmp_path / "oci" if l2 else None
    image = write_host_image(layout) if layout is not None else None
    backend = ["--backend", "bubblewrap"] if l2 else []
    study = _study(tmp_path, image=image, layout=layout)
    baseline = _run_id(
        study.account.cli("run", "baseline", "--seed", "7", *backend, cwd=study.project)
    )
    (checkpoint,) = study.account.cli(
        "read", "checkpoints", baseline, cwd=study.project
    )["checkpoints"]
    archive = tmp_path / "study.awere-exp"
    original = study.account.cli(
        "export", "experiment", "--data", "-o", archive, cwd=study.project
    )
    assert [row["state"] for row in original["inventory"]["data"]] == ["carried"]
    if l2:
        assert [row["digest"] for row in original["inventory"]["images"]] == [image]

    recipient = Account(tmp_path / "recipient", offline=l2)
    cache = Path(recipient.environment["XDG_CACHE_HOME"])
    assert not cache.exists()
    if layout is not None:
        recipient.cli("install", layout)
        assert {item.name for item in (cache / "awere").iterdir()} == {"images"}
        layout.rename(layout.with_suffix(".offline"))
    # The recipient can only use the archive and its own pre-imported image.
    for path in (study.account.home, study.project, study.release, study.dataset):
        path.rename(path.with_suffix(".offline"))
    loaded = tmp_path / "loaded"
    recipient.cli("init", loaded, "--from", archive)
    if not l2:
        refusal = recipient.cli("rerun", baseline, cwd=loaded, status=2)
        assert refusal["refusals"][0]["code"] == "sandbox_required"
        backend = ["--allow-no-sandbox"]
    rerun = _run_id(
        recipient.cli("rerun", baseline, "--name", "repeat", *backend, cwd=loaded)
    )
    derived = _run_id(
        recipient.cli(
            "derive",
            baseline,
            checkpoint["name"],
            "--name",
            "branch",
            *backend,
            cwd=loaded,
        )
    )
    for run_id in (rerun, derived):
        directory = loaded / ".awere" / "runs" / run_id
        with runs.open_run(directory) as run:
            assert run.protect_data is False
        if l2:
            with RunStore(directory / "store", read_only=True) as store:
                ((attempt, _),) = store.attempts()
                started = next(
                    record.payload
                    for _, record in store.iterate(attempt)
                    if record.record_type == ATTEMPT_STARTED
                )
            containment = cast("dict[str, Any]", started["containment"])
            assert containment["instances"]["reader"]["level"] == "L2"
        evidence = subprocess.run(
            [*recipient.command, "read", "evidence", run_id, "--jsonl"],
            cwd=loaded,
            env=recipient.environment,
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        documents = [json.loads(line) for line in evidence.stdout.splitlines()]
        assert documents and all(doc["record"]["sample"] == DATA for doc in documents)
        for document in documents:
            check(document)

    exported = tmp_path / "baseline.awere-run"
    result = recipient.cli("export", "run", baseline, "-o", exported, cwd=loaded)
    with runs.open_run(exported) as run:
        assert (
            run.content_root
            == result["content_root"]
            == _archive_roots(archive)[baseline]
        )

    if not l2:
        descriptor = loaded / ".awere/experiment.json"
        project = json.loads(descriptor.read_bytes())
        descriptor.write_text(json.dumps({**project, "protect_data": True}))
        protected = _run_id(
            recipient.cli(
                "rerun",
                baseline,
                "--name",
                "protected",
                "--allow-no-sandbox",
                cwd=loaded,
            )
        )
        summary = recipient.cli("read", "summary", protected, cwd=loaded)
        assert summary["protect_data"] is True


def _track_project(study: Study) -> None:
    """Publish only the Git-visible project metadata in a temporary repository."""
    if shutil.which("git") is None:
        pytest.skip("Git is required to exercise a fresh clone")
    git = ["-C", study.project]
    study.account.git(*git, "init", "-q", "--initial-branch=main")
    listed = subprocess.check_output(
        [
            "git",
            *map(str, git),
            "ls-files",
            "-z",
            "--others",
            "--exclude-standard",
            ".awere",
        ],
        env=study.account.environment,
        timeout=30,
    )
    tracked = sorted(os.fsdecode(path) for path in listed.split(b"\0") if path)
    assert tracked == [
        ".awere/.gitignore",
        ".awere/experiment.json",
        ".awere/index.json",
        ".awere/specs/baseline.json",
    ]
    stream = b"commit refs/heads/main\ncommitter AWERE <awere@example.test> 0 +0000\ndata 5\nStudy\n"
    for path in tracked:
        content = (study.project / path).read_bytes()
        stream += (
            f"M 100644 inline {path}\ndata {len(content)}\n".encode() + content + b"\n"
        )
    study.account.git(*git, "fast-import", "--quiet", data=stream + b"\ndone\n")


def _clone_snapshot(project: Path) -> dict[str, bytes | None]:
    return {
        str(path.relative_to(project)): None if path.is_dir() else path.read_bytes()
        for path in project.rglob("*")
    }


@pytest.fixture
def fresh_clone(tmp_path: Path) -> tuple[Study, Account, Path]:
    study = _study(tmp_path)
    _track_project(study)
    recipient = Account(tmp_path / "recipient")
    clone = recipient.home / "clone"
    recipient.git("clone", "--quiet", "--", study.project, clone)
    return study, recipient, clone


def _check_clone_before_install(recipient: Account, clone: Path, output: Path) -> None:
    before = _clone_snapshot(recipient.home)
    (data,) = recipient.cli("list", "data", cwd=clone)["entries"]
    assert data["names"] == ["corpus"] and data["state"] == "absent"
    assert _clone_snapshot(recipient.home) == before

    exported = recipient.cli("export", "experiment", "-o", output, cwd=clone)
    assert exported["inventory"]["packages_missing"]
    assert exported["inventory"]["data"] == [
        {
            "digest": data["digest"],
            "state": "missing",
            "names": ["corpus"],
        }
    ]
    assert _clone_snapshot(recipient.home) == before


def test_fresh_git_clone_reads_without_creating_files(
    fresh_clone: tuple[Study, Account, Path], tmp_path: Path
) -> None:
    _, recipient, clone = fresh_clone
    _check_clone_before_install(recipient, clone, tmp_path / "metadata")


def test_fresh_git_clone_installs_runs_and_round_trips_study(
    fresh_clone: tuple[Study, Account, Path], tmp_path: Path
) -> None:
    study, recipient, clone = fresh_clone
    _check_clone_before_install(recipient, clone, tmp_path / "metadata")
    index_path = clone / ".awere" / "index.json"
    index_bytes = index_path.read_bytes()
    index = json.loads(index_bytes)
    (component,) = index["components"]
    (tree,) = index["data"]
    assert (
        recipient.cli("install", study.release, cwd=clone)["components"][0]["digest"]
        == component["digest"]
    )
    assert (
        recipient.cli("install", "--data", study.dataset, cwd=clone)["digest"]
        == tree["digest"]
    )
    assert index_path.read_bytes() == index_bytes
    recipient.cli("run", "--plan", "baseline", "--seed", "7", cwd=clone)
    _need_sockets()

    run_id = _run_id(recipient.cli("run", "baseline", "--seed", "7", cwd=clone))
    archive = tmp_path / "clone.awere-exp"
    first = recipient.cli(
        "export", "experiment", "--complete", "-o", archive, cwd=clone
    )
    loaded = tmp_path / "reloaded"
    recipient.cli("init", loaded, "--from", archive)
    second = tmp_path / "clone-again.awere-exp"
    again = recipient.cli(
        "export", "experiment", "--complete", "-o", second, cwd=loaded
    )
    assert first["inventory"] == again["inventory"]
    assert _archive_roots(archive) == _archive_roots(second)
    assert set(_archive_roots(second)) == {run_id}
    assert (loaded / ".awere" / "index.json").read_bytes() == index_bytes


def test_experiment_discovery_refuses_unsupported_descriptor_version(
    tmp_path: Path,
) -> None:
    account = Account(tmp_path / "recipient")
    project = tmp_path / "old"
    project.mkdir()
    (project / "experiment.json").write_text(
        '{"format":"awere.experiment","version":0}'
    )
    (refusal,) = account.cli("list", "data", cwd=project, status=2)["refusals"]
    assert refusal["code"] == "version_unsupported"
    assert refusal["why"].endswith(
        "version 0 of awere.experiment; this release reads version 1."
    )
    assert "write awere.experiment version 1 as described in S7 7.4.1" in refusal["fix"]
