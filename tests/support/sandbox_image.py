"""An image for sandbox tests, made from this machine: a test must not need a registry.

It holds the interpreter that runs the tests, without its site packages, the shell and
`dirname` that the SDK's launcher uses, a few tools, and their libraries. It reaches the
store as any image does, as an OCI layout through `awere install`.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path

import pytest

from awere.image.operations import import_file
from awere.image.store import Store
from awere.sandbox import planning
from awere.sandbox.apptainer import Apptainer
from awere.sandbox.backend import Backend
from awere.sandbox.bubblewrap import Bubblewrap
from tests.support.image_fixtures import OCI_CONFIG, Image, build_image, digest

PYTHON_ROOT = "/opt/python"
TOOLS = ("sh", "dirname", "cat", "ls", "id", "sleep", "touch")
CLIENTS = ("curl", "wget")
"""Clients of the network tests: in the image where this machine has them."""
BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
"""A system bundle with no certificate in it: a sandbox with a CA has the CA over it."""
OPENSSL_LINKS = {
    "/usr/lib/ssl/cert.pem": BUNDLE,
    "/usr/lib/ssl/certs": "/etc/ssl/certs",
}
"""OpenSSL's default verify paths on Debian and Ubuntu, as links to the bundle."""
SKIPPED = {"test", "ensurepip", "idlelib", "tkinter", "site-packages", "__pycache__"}
SKIPPED_SUFFIXES = (".a", ".pyc", ".o")

needs_bubblewrap = pytest.mark.skipif(
    shutil.which("bwrap") is None, reason="bubblewrap is not installed here"
)


BACKEND = os.environ.get("AWERE_TEST_BACKEND", "bubblewrap")
"""The backend the network integration tests run on: `bubblewrap` (the default) or
`apptainer`, which `tools/apptainer_verify.sh` sets on an Apptainer host."""
_EXECUTABLES = {"bubblewrap": "bwrap", "apptainer": "apptainer"}
HOST_PROCESS = _EXECUTABLES.get(BACKEND, BACKEND)
"""The name of the process that a sandbox runs as on `BACKEND`, for a test that kills it."""

needs_network_backend = pytest.mark.skipif(
    BACKEND not in _EXECUTABLES or shutil.which(HOST_PROCESS) is None,
    reason=f"the backend {BACKEND} is not usable here ({HOST_PROCESS} is not installed)",
)


def sandbox_backend() -> Backend:
    """A new backend of `BACKEND`."""
    return Apptainer() if BACKEND == "apptainer" else Bubblewrap()


@pytest.fixture(autouse=True)
def network_backend(monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan on `BACKEND` alone: a machine with both would else choose bubblewrap."""
    monkeypatch.setattr(planning, "BACKENDS", (sandbox_backend,))


def _libraries(program: str) -> list[str]:
    listed = subprocess.run(["ldd", program], capture_output=True, text=True).stdout
    return [
        word for line in listed.splitlines() for word in line.split() if word[0] == "/"
    ]


def _add(
    archive: tarfile.TarFile, source: str, name: str, *, mode: int = 0o755
) -> None:
    info = tarfile.TarInfo(name.lstrip("/"))
    info.size = os.path.getsize(source)
    info.mode = mode
    with open(source, "rb") as stream:
        archive.addfile(info, stream)


def _link(archive: tarfile.TarFile, name: str, target: str) -> None:
    info = tarfile.TarInfo(name.lstrip("/"))
    info.type = tarfile.SYMTYPE
    info.linkname = target
    info.mode = 0o777
    archive.addfile(info)


def _directories(archive: tarfile.TarFile, names: list[str]) -> None:
    made: set[str] = set()
    for name in names:
        parts = name.strip("/").split("/")[:-1]
        for depth in range(1, len(parts) + 1):
            path = "/".join(parts[:depth])
            if path not in made:
                made.add(path)
                info = tarfile.TarInfo(path)
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                archive.addfile(info)


def host_layer(bundle: bool = False) -> bytes:
    """One layer: the interpreter below `PYTHON_ROOT`, tools in `/bin`, libraries at
    their paths."""
    prefix = Path(sys.base_prefix)
    version = f"python{sys.version_info.major}.{sys.version_info.minor}"
    executable = os.path.realpath(prefix / "bin" / version)
    files: dict[str, str] = {
        f"{PYTHON_ROOT}/bin/{version}": executable,
    }
    programs = [executable]
    for directory, inner, names in os.walk(prefix / "lib" / version):
        inner[:] = [name for name in inner if name not in SKIPPED]
        relative = Path(directory).relative_to(prefix)
        for name in names:
            if not name.endswith(SKIPPED_SUFFIXES):
                source = os.path.join(directory, name)
                files[f"{PYTHON_ROOT}/{relative}/{name}"] = source
                # Hosted Python can link libraries such as SQLite only in extensions.
                if name.endswith(".so") and "lib-dynload" in relative.parts:
                    programs.append(source)
    for tool in TOOLS:
        found = shutil.which(tool)
        assert found is not None, tool
        files[f"/bin/{tool}"] = os.path.realpath(found)
        programs.append(os.path.realpath(found))
    for tool in CLIENTS:
        found = shutil.which(tool)
        if found is not None:
            files[f"/usr/bin/{tool}"] = os.path.realpath(found)
            programs.append(os.path.realpath(found))
    for program in programs:
        for library in _libraries(program):
            files[library] = os.path.realpath(library)
    for name in os.listdir(prefix / "lib"):
        if name.startswith("libpython") and ".so" in name:
            files[f"{PYTHON_ROOT}/lib/{name}"] = str(prefix / "lib" / name)
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w", format=tarfile.PAX_FORMAT) as archive:
        _directories(
            archive,
            [*files, "/usr/bin/x", *([BUNDLE, *OPENSSL_LINKS] if bundle else [])],
        )
        for name, source in sorted(files.items()):
            _add(archive, source, name)
        _link(archive, "/usr/bin/python3", f"{PYTHON_ROOT}/bin/{version}")
        if bundle:
            info = tarfile.TarInfo(BUNDLE.lstrip("/"))
            info.mode = 0o644
            archive.addfile(info)
            for name, target in OPENSSL_LINKS.items():
                _link(archive, name, target)
    return buffer.getvalue()


def _layout(image: Image, target: Path) -> None:
    (target / "blobs" / "sha256").mkdir(parents=True)
    (target / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    for name, data in {
        **image.blobs,
        image.manifest_digest: image.manifest_raw,
    }.items():
        (target / "blobs" / "sha256" / name.removeprefix("sha256:")).write_bytes(data)
    index = {
        "schemaVersion": 2,
        "manifests": [
            {
                "mediaType": OCI_CONFIG.replace("config", "manifest"),
                "digest": image.manifest_digest,
                "size": len(image.manifest_raw),
            }
        ],
    }
    (target / "index.json").write_text(json.dumps(index))


def write_host_image(layout: Path, *, bundle: bool = False) -> str:
    """Write an importable OCI layout containing the host interpreter."""
    image = build_image(
        [host_layer(bundle)], env=["PATH=/usr/bin:/bin", "IMAGE_VARIABLE=1"]
    )
    _layout(image, layout)
    return digest(image.manifest_raw)


def install_host_image(store: Store, work: Path, *, bundle: bool = False) -> str:
    """Put the image in `store`; its digest."""
    work.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="layout-", dir=work) as directory:
        layout = Path(directory)
        expected = write_host_image(layout, bundle=bundle)
        info, _ = import_file(store, layout)
    assert info.digest == expected
    return info.digest
