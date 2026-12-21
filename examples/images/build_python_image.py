"""Build an OCI layout from a Python 3.12 install-only archive on Linux x86-64."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from typing import Any

INDEX = "application/vnd.oci.image.index.v1+json"
MANIFEST = "application/vnd.oci.image.manifest.v1+json"
CONFIG = "application/vnd.oci.image.config.v1+json"
LAYER = "application/vnd.oci.image.layer.v1.tar"
PLATFORM = {"os": "linux", "architecture": "amd64"}


def libraries(binary: Path, *, python_lib: Path | None = None) -> list[Path]:
    """Read every dependency reported by the host loader through ldd."""
    environment = {"LC_ALL": "C", "PATH": os.environ.get("PATH", os.defpath)}
    if python_lib is not None:
        # Extensions can rely on the interpreter's rpath ($ORIGIN/../lib).
        environment["LD_LIBRARY_PATH"] = str(python_lib)
    result = subprocess.run(
        ["ldd", str(binary)],
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    output = (result.stdout + result.stderr).strip()
    if output in ("statically linked", "not a dynamic executable"):
        return []
    found = []
    missing = []
    for line in output.splitlines():
        entry = line.strip()
        if entry.startswith("linux-vdso."):
            continue  # supplied by the kernel
        name, arrow, target = entry.partition(" => ")
        resolved = (target if arrow else name).rsplit(" (", 1)[0]
        path = Path(resolved)
        if path.is_absolute() and path.is_file():
            found.append(path)
        else:
            missing.append(entry)
    if result.returncode or missing or not found:
        raise ValueError(
            f"{binary.name}: ldd could not resolve every library\n{output}"
        )
    return found


def is_elf(path: Path) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    with path.open("rb") as source:
        return source.read(4) == b"\x7fELF"


def populate(
    root: Path, archive: Path, busybox: Path, site_packages: Path | None
) -> None:
    opt = root / "opt"
    opt.mkdir(parents=True)
    with tarfile.open(archive) as source:
        source.extractall(opt, filter="data")
    python = opt / "python"
    interpreter = python / "bin/python3.12"
    stdlib = python / "lib/python3.12"
    if not is_elf(interpreter.resolve()) or not stdlib.is_dir():
        raise ValueError("use a Linux x86-64 Python 3.12 install-only archive")
    if not is_elf(busybox.resolve()) or libraries(busybox.resolve()):
        raise ValueError("use a statically linked BusyBox")

    installed = stdlib / "site-packages"
    if site_packages is not None:
        shutil.copytree(site_packages, installed, dirs_exist_ok=True)
    if (installed / "awere_sdk").exists():
        raise ValueError(
            "leave awere_sdk out of site-packages. AWERE supplies it in the bundle."
        )
    for path in [installed / "pip", *installed.glob("pip-*.dist-info")]:
        if path.is_dir():
            shutil.rmtree(path)
    for path in (python / "bin").glob("pip*"):
        path.unlink()

    for path in (root / "bin", root / "usr/bin", root / "tmp", root / "var/tmp"):
        path.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(busybox, root / "bin/busybox").chmod(0o755)
    for applet in ("sh", "dirname"):
        (root / "bin" / applet).symlink_to("busybox")
    (root / "usr/bin/python3").symlink_to("../../opt/python/bin/python3.12")

    # ldd follows transitive dependencies as well. Check every ELF file before
    # copying so that extensions imported later are covered, including wheels.
    needed = sorted(
        {
            library
            for binary in python.rglob("*")
            if is_elf(binary)
            for library in libraries(binary, python_lib=python / "lib")
        }
    )
    for library in needed:
        if library.resolve().is_relative_to(root):
            continue  # already part of the relocatable Python tree
        destination = root / library.relative_to("/")
        destination.parent.mkdir(parents=True, exist_ok=True)
        # The ELF interpreter is among these paths and must stay executable.
        shutil.copy(library, destination)


def normalise(info: tarfile.TarInfo) -> tarfile.TarInfo | None:
    if "__pycache__" in PurePosixPath(info.name).parts or info.name.endswith(
        (".pyc", ".pyo")
    ):
        return None
    info.uid = info.gid = info.mtime = 0
    info.uname = info.gname = ""
    if info.name in ("./tmp", "./var/tmp"):
        info.mode = 0o1777
    else:
        info.mode = 0o755 if info.isdir() or info.mode & 0o111 else 0o644
    return info


def json_bytes(value: dict[str, Any]) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("utf-8")


def json_blob(blobs: Path, media_type: str, value: dict[str, Any]) -> dict[str, Any]:
    data = json_bytes(value)
    digest = hashlib.sha256(data).hexdigest()
    (blobs / digest).write_bytes(data)
    return {"mediaType": media_type, "digest": f"sha256:{digest}", "size": len(data)}


def write_layout(root: Path, layout: Path) -> str:
    blobs = layout / "blobs/sha256"
    blobs.mkdir(parents=True)
    layer_file = layout / "layer.tar"
    with tarfile.open(layer_file, "w") as layer:
        # tarfile adds directory children in sorted order.
        layer.add(root, arcname=".", filter=normalise)
    with layer_file.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    layer = {
        "mediaType": LAYER,
        "digest": f"sha256:{digest}",
        "size": layer_file.stat().st_size,
    }
    layer_file.rename(blobs / digest)
    config = json_blob(
        blobs,
        CONFIG,
        {
            **PLATFORM,
            "config": {"Env": ["PATH=/usr/bin:/bin"]},
            "rootfs": {"type": "layers", "diff_ids": [layer["digest"]]},
        },
    )
    manifest = json_blob(
        blobs,
        MANIFEST,
        {
            "schemaVersion": 2,
            "mediaType": MANIFEST,
            "config": config,
            "layers": [layer],
        },
    )
    (layout / "index.json").write_bytes(
        json_bytes(
            {
                "schemaVersion": 2,
                "mediaType": INDEX,
                "manifests": [{**manifest, "platform": PLATFORM}],
            }
        )
    )
    (layout / "oci-layout").write_bytes(json_bytes({"imageLayoutVersion": "1.0.0"}))
    return manifest["digest"]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "archive",
        type=Path,
        help="local python-build-standalone install-only tar archive",
    )
    parser.add_argument("layout", type=Path, help="new OCI layout directory")
    parser.add_argument(
        "--busybox", type=Path, required=True, help="path to a static BusyBox"
    )
    parser.add_argument(
        "--site-packages", type=Path, help="directory of installed Python dependencies"
    )
    options = parser.parse_args()
    if (platform.system(), platform.machine()) != ("Linux", "x86_64"):
        parser.error("build this example on Linux x86-64")
    if options.layout.exists() or options.layout.is_symlink():
        parser.error("the layout directory must be new")
    try:
        with tempfile.TemporaryDirectory(
            prefix=".python-image-", dir=options.layout.parent
        ) as work:
            root = Path(work) / "rootfs"
            layout = Path(work) / "layout"
            populate(root, options.archive, options.busybox, options.site_packages)
            digest = write_layout(root, layout)
            layout.rename(options.layout)
    except (OSError, ValueError, tarfile.TarError) as error:
        parser.exit(1, f"{parser.prog}: {error}\n")
    print(digest)


if __name__ == "__main__":
    main()
