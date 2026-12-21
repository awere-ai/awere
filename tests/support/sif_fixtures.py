"""Small SIF 01 files, following the published packed little-endian Go structures.

The helper deliberately does not import the production reader's structs. See
sylabs/sif and apptainer/sif pkg/sif/{sif,descriptor,arch}.go.
"""

from __future__ import annotations

import shutil
import struct
import subprocess
from pathlib import Path

import pytest

needs_squashfs = pytest.mark.skipif(
    not shutil.which("mksquashfs") or not shutil.which("unsquashfs"),
    reason="mksquashfs and unsquashfs are needed",
)


def write_sif(
    path: Path,
    squashfs: bytes = b"",
    *,
    partitions: tuple[tuple[int, int], ...] = ((1, 2),),
    arch: bytes = b"02\0",
    stamp: int = 1,
) -> Path:
    """Write a primary partition (fs=1, type=2) plus two unused descriptor slots."""
    total = len(partitions) + 2
    descriptor_size = 585
    data_offset = 4096
    data = squashfs * len(partitions)
    header = struct.pack(
        "<32s10s3s3s16sqqqqqqqq",
        b"#!/usr/bin/env run-singularity\n",
        b"SIF_MAGIC\0",
        b"01\0",
        arch,
        stamp.to_bytes(16),
        stamp,
        stamp,
        2,
        total,
        128,
        total * descriptor_size,
        data_offset,
        len(data),
    )
    descriptors = bytearray()
    for index, (fs, kind) in enumerate(partitions):
        extra = struct.pack("<ii3s", fs, kind, arch).ljust(384, b"\0")
        descriptors += struct.pack(
            "<i?IIIqqqqqqq128s384s",
            0x4004,
            True,
            index + 1,
            0xF0000001,
            0,
            data_offset + index * len(squashfs),
            len(squashfs),
            len(squashfs),
            stamp,
            stamp,
            1000,
            1000,
            b"rootfs",
            extra,
        )
    descriptors += bytes(2 * descriptor_size)
    path.write_bytes((header + descriptors).ljust(data_offset, b"\0") + data)
    return path


def build_sif(root: Path, path: Path, *, stamp: int = 1, xattrs: bool = False) -> Path:
    """Squash a root with fixed inode times, but variable SIF metadata and build time."""
    squash = path.with_suffix(".squashfs")
    subprocess.run(
        [
            "mksquashfs",
            str(root),
            str(squash),
            "-noappend",
            "-no-progress",
            "-processors",
            "1",
            "-all-time",
            "1234567890",
            "-mkfs-time",
            str(stamp),
            *([] if xattrs else ["-no-xattrs"]),
        ],
        check=True,
        capture_output=True,
    )
    try:
        return write_sif(path, squash.read_bytes(), stamp=stamp)
    finally:
        squash.unlink()


def environment(root: Path, text: str, name: str = "10-docker2singularity.sh") -> None:
    """Add one Apptainer environment script."""
    directory = root / ".singularity.d" / "env"
    directory.mkdir(parents=True, exist_ok=True)
    (directory / name).write_text(text)
    for parent in (root / ".singularity.d", directory):
        parent.chmod(0o755)
    (directory / name).chmod(0o644)


# Apptainer 1.5.5 internal/pkg/build/sources/*.sh, byte for byte. A sample SIF
# built by Apptainer 1.5.4 carries the same files. An image without
# SCIF apps has an empty 94-appsbase.sh (internal/pkg/build/apps/apps.go).
RUNTIME_SCRIPTS = Path(__file__).with_name("apptainer_env")


def runtime_scripts(root: Path) -> None:
    """Add the runtime scripts Apptainer's build writes into every image's env/."""
    for script in sorted(RUNTIME_SCRIPTS.iterdir()):
        environment(root, script.read_text(), script.name)
