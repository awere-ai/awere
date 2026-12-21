"""Read SIF 01 and convert its primary Squashfs partition to an OCI layout (S9 9.4.9 and S11 11.3.5).

On-disk fields follow sylabs/sif and apptainer/sif pkg/sif/{sif,descriptor,arch}.go.
Pseudo-file output preserves inode metadata even for an unprivileged caller. No
filesystem entries from the image are ever created or followed during conversion.
"""

from __future__ import annotations

import json
import os
import posixpath
import re
import shutil
import struct
import subprocess
import tarfile
from dataclasses import dataclass, replace
from pathlib import Path
from typing import BinaryIO, NoReturn

from awere.base.digest import sha256_text, stream_digest
from awere.image.errors import fail
from awere.image.stream import CHUNK, Budget
from awere.image.unpack import normalise

MAGIC = b"SIF_MAGIC\0"
_HEADER = struct.Struct("<32s10s3s3s16s8q")
_DESCRIPTOR = struct.Struct("<iBIII7q128s384s")
_ARCHES = (
    "unknown",
    "386",
    "amd64",
    "arm",
    "arm64",
    "ppc64",
    "ppc64le",
    "mips",
    "mipsle",
    "mips64",
    "mips64le",
    "s390x",
    "riscv64",
    "loong64",
)
_LAYER = "application/vnd.oci.image.layer.v1.tar"
_CONFIG = "application/vnd.oci.image.config.v1+json"
_MANIFEST = "application/vnd.oci.image.manifest.v1+json"


def _invalid(why: str) -> NoReturn:
    fail(
        "image_source_invalid",
        "reading a SIF image",
        why,
        "use a complete SIF 01 image with one primary Squashfs system partition",
    )


def _unsupported(why: str) -> NoReturn:
    fail(
        "image_unsupported",
        "converting a SIF image",
        why,
        "use an unencrypted SIF with one primary Squashfs system partition; "
        "install squashfs-tools 4.5.1 or later on PATH",
    )


def partition(path: Path) -> tuple[int, str]:
    """Validate the packed header/table and return the partition offset and platform."""
    with path.open("rb") as stream:
        size = os.fstat(stream.fileno()).st_size
        raw = stream.read(_HEADER.size)
        if len(raw) != _HEADER.size:
            _invalid("the global header is truncated")
        _, magic, version, _, _, _, _, free, total, offset, length, data, data_size = (
            _HEADER.unpack(raw)
        )
        if magic != MAGIC or version != b"01\0":
            _invalid("the magic or SIF specification version is invalid")
        if (
            not 0 <= free <= total
            or offset < _HEADER.size
            or length != total * _DESCRIPTOR.size
            or offset + length > size
            or data < offset + length
            or data_size < 0
            or data + data_size > size
        ):
            _invalid("the descriptor table or data region is outside the file")
        stream.seek(offset)
        primary: list[tuple[int, int, bytes]] = []
        systems = 0
        used = 0
        for _ in range(total):
            kind, active, _, _, _, start, count, _, _, _, _, _, _, extra = (
                _DESCRIPTOR.unpack(stream.read(_DESCRIPTOR.size))
            )
            if active not in (0, 1):
                _invalid("a descriptor has an invalid used flag")
            if not active:
                continue
            used += 1
            if start < data or count < 0 or start + count > data + data_size:
                _invalid("an object is outside the data region")
            if kind != 0x4004:
                continue
            fs, part, arch = struct.unpack_from("<ii3s", extra)
            if fs != 1 or part == 4:
                _unsupported(
                    "encrypted, non-Squashfs or overlay partitions are unsupported"
                )
            if part in (1, 2):
                systems += 1
            if part == 2:
                primary.append((start, count, arch))
        if used != total - free:
            _invalid("the descriptor count disagrees with the used flags")
        if len(primary) != 1 or systems != 1:
            _invalid(
                "there must be exactly one primary system partition and no other system partition"
            )
        start, count, arch = primary[0]
        for number, name in enumerate(_ARCHES[1:], 1):
            if arch == f"{number:02d}\0".encode():
                # The decompressor sees the whole SIF, so ensure that the Squashfs
                # filesystem itself does not extend into another SIF object.
                stream.seek(start)
                superblock = stream.read(min(count, 96))
                if len(superblock) != 96 or superblock[:4] != b"hsqs":
                    _invalid("the primary partition has no Squashfs v4 superblock")
                used_bytes = struct.unpack_from("<Q", superblock, 40)[0]
                if not 96 <= used_bytes <= count:
                    _invalid("the Squashfs filesystem extends outside its partition")
                return start, name
        _unsupported(f"the partition architecture {arch!r} is unknown")


def _tool() -> tuple[str, tuple[int, ...]]:
    tool = shutil.which("unsquashfs")
    if tool is None:
        _unsupported("unsquashfs is missing from PATH")
    tool = os.path.abspath(tool)
    try:
        result = subprocess.run(
            [tool, "-version"],
            capture_output=True,
            check=False,
            env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C"},
        )
    except OSError:
        _unsupported("unsquashfs cannot be started")
    match = re.search(
        rb"unsquashfs version (\d+)\.(\d+)(?:\.(\d+))?", result.stdout + result.stderr
    )
    if match is None:
        _unsupported("the unsquashfs version could not be identified")
    version = tuple(int(part or b"0") for part in match.groups())
    if version < (4, 5, 1):
        _unsupported("unsquashfs is older than 4.5.1 (CVE-2021-40153, CVE-2021-41072)")
    return tool, version


@dataclass(frozen=True)
class _Entry:
    name: bytes
    kind: bytes
    mtime: int = 0
    mode: int = 0
    size: int = 0
    offset: int = 0
    target: bytes = b""


def _word(data: bytes) -> tuple[bytes, bytes]:
    """A pseudo filename: backslash quotes the following byte, including whitespace."""
    word = bytearray()
    i = 0
    while i < len(data):
        if data[i] == 32:
            return bytes(word), data[i + 1 :]
        if data[i] == 92:
            i += 1
            if i == len(data):
                _invalid("an incomplete quoted pseudo filename")
        word.append(data[i])
        i += 1
    return bytes(word), b""


def _listing(stream: BinaryIO, budget: Budget) -> tuple[list[_Entry], int]:
    entries: dict[bytes, _Entry] = {}
    while True:
        line = stream.readline(32769)
        # Escaped newlines are part of a filename, not record delimiters.
        while (
            line.endswith(b"\n") and (len(line[:-1]) - len(line[:-1].rstrip(b"\\"))) % 2
        ):
            line += stream.readline(32769)
            if len(line) > 32768:
                _invalid("a pseudo record is too long")
        if line == b"#\n":
            if (
                stream.read(len(b"# START OF DATA - DO NOT MODIFY\n#\n"))
                != b"# START OF DATA - DO NOT MODIFY\n#\n"
            ):
                _invalid("the pseudo data marker is invalid")
            break
        if not line.endswith(b"\n") or len(line) > 32768:
            _invalid("a pseudo record is truncated or too long")
        budget.take_entry()
        name, record = _word(line[:-1])
        # Only '/' denotes the root. Refuse traversal rather than silently aliasing it.
        parts = normalise(name)
        if name != b"/" and (not parts or b"/".join(parts) != name):
            _invalid("a Squashfs entry has a noncanonical path")
        if name in entries:
            _invalid("duplicate Squashfs entry name")
        kind, _, fields = record.partition(b" ")
        if kind == b"L":
            target, rest = _word(fields)
            original = entries.get(target)
            if rest or original is None:
                _invalid("a pseudo hard link has no preceding target")
            entries[name] = replace(original, name=name)
            continue
        values = fields.split(b" ", 4)
        if len(values) < 4:
            _invalid("a pseudo inode has incomplete metadata")
        try:
            mtime, mode = int(values[0]), int(values[1], 8)
            tail = values[4] if len(values) == 5 else b""
            size = offset = 0
            if kind == b"S" and (not tail or b"\0" in tail):
                _invalid("a symbolic link has an empty or NUL target")
            if kind == b"R":
                size_text, offset_text, sparse = tail.split(b" ")
                size, offset = int(size_text), int(offset_text)
                if min(size, offset) < 0 or sparse not in (b"0", b"1"):
                    raise ValueError
            elif kind not in (b"D", b"S", b"B", b"C", b"I"):
                raise ValueError
            entries[name] = _Entry(
                name, kind, mtime, mode, size, offset, tail if kind == b"S" else b""
            )
        except ValueError:
            _invalid("invalid pseudo inode metadata")
    # Each retained hard link becomes an independent file in the layer.
    for entry in entries.values():
        if entry.kind == b"R" and not _apptainer_file(entry):
            budget.take_bytes(entry.size)
    return sorted(
        entries.values(), key=lambda entry: b"" if entry.name == b"/" else entry.name
    ), stream.tell()


_KEY = r"[A-Za-z_][A-Za-z0-9_]*"
_EXPORT = re.compile(rf"export ({_KEY})=(.*)")
_DEFAULT = re.compile(rf'"\$\{{({_KEY}):-((?:"[^"$`\\]*")|[^"$`\\]*)\}}"')


def _value(key: str, raw: str) -> str | None:
    if match := _DEFAULT.fullmatch(raw):
        if match[1] != key:
            return None
        return match[2].removeprefix('"').removesuffix('"')
    if raw.startswith('"') and raw.endswith('"'):
        text = raw[1:-1]
        # Double-quoted shell escapes, without expansion or execution.
        value: list[str] = []
        i = 0
        while i < len(text):
            character = text[i]
            if character in '"$`':
                return None
            if character == "\\" and i + 1 < len(text) and text[i + 1] in '"$`\\':
                i += 1
                character = text[i]
            elif character == "\\" and i + 1 == len(text):
                return None
            value.append(character)
            i += 1
        return "".join(value)
    if re.fullmatch(r"[^\s\"'`$\\;&|<>()]*", raw):
        return raw
    return None


# The image's own environment: Docker ENV and %environment. Apptainer's build writes
# the runtime scripts below into every image (apptainer internal/pkg/build/sources/
# base_environment.go and build/apps/apps.go); they set SCIF app variables, PS1,
# LD_LIBRARY_PATH to /.singularity.d/libs and runtime PATH overrides, and a sandbox
# never runs them. Any other script there could hold environment, so it refuses.
_IMAGE_SCRIPTS = (b"10-docker2singularity.sh", b"90-environment.sh")
_RUNTIME_SCRIPTS = (
    b"01-base.sh",
    b"94-appsbase.sh",
    b"95-apps.sh",
    b"99-base.sh",
    b"99-runtimevars.sh",
)


def _environment(entries: list[_Entry], stream: BinaryIO, data: int) -> dict[str, str]:
    env: dict[str, str] = {}
    prefix = b".singularity.d/env/"
    for entry in entries:
        name = entry.name[len(prefix) :]
        if not (
            entry.name.startswith(prefix) and name.endswith(b".sh") and b"/" not in name
        ):
            continue
        if name in _RUNTIME_SCRIPTS:
            continue
        where = os.fsdecode(b"/" + entry.name)
        if name not in _IMAGE_SCRIPTS:
            _environment_error(where, None)
        if entry.kind != b"R" or entry.size > 1 << 20:
            _environment_error(where, 1)
        stream.seek(data + entry.offset)
        try:
            text = stream.read(entry.size).decode("utf-8")
        except UnicodeError:
            _environment_error(where, 1)
        for number, line in enumerate(text.splitlines(), 1):
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            match = _EXPORT.fullmatch(line)
            value = _value(match[1], match[2]) if match else None
            if match is None or value is None or "\0" in value:
                _environment_error(where, number)
            env[match[1]] = value
    return env


def _environment_error(path: str, line: int | None) -> NoReturn:
    fail(
        "image_environment_unsupported",
        "reading the SIF environment",
        f"{path}: this script is neither Docker ENV, %environment nor an Apptainer "
        "runtime script"
        if line is None
        else f"{path}:{line}: this line is not a plain supported export",
        "put plain exports in %environment and rebuild, or give --env KEY=VALUE; "
        "use --no-image-environment with --env to skip the scripts",
    )


def _apptainer_file(entry: _Entry) -> bool:
    """Files consumed by import or Apptainer startup, omitted from the OCI root.

    The six root aliases are removed only when their target lexically names the
    discarded directory. Never follow a link while deciding what to keep.
    """
    if entry.name == b".singularity.d" or entry.name.startswith(b".singularity.d/"):
        return True
    if entry.kind != b"S" or entry.name not in (
        b".exec",
        b".run",
        b".shell",
        b".test",
        b"environment",
        b"singularity",
    ):
        return False
    target = posixpath.normpath(b"/" + entry.target.lstrip(b"/"))
    return target == b"/.singularity.d" or target.startswith(b"/.singularity.d/")


def convert(
    path: Path,
    work: Path,
    *,
    environment: tuple[str, ...],
    no_image_environment: bool,
    max_bytes: int,
    max_entries: int,
) -> Path:
    """Make an OCI layout without extracting any image entries. `work` is private."""
    offset, architecture = partition(path)
    tool, version = _tool()
    pseudo = work / "root.pseudo"
    # 4.5.1 has -pf but predates the '-' spelling; /dev/stdout is equivalent.
    output = "-" if version >= (4, 6, 0) else "/dev/stdout"
    with (
        pseudo.open("w+b") as stream,
        (work / "unsquashfs.stderr").open("w+b") as errors,
    ):
        try:
            with subprocess.Popen(
                [
                    tool,
                    "-quiet",
                    "-no-progress",
                    "-no-xattrs",
                    "-processors",
                    "1",
                    "-offset",
                    str(offset),
                    "-pf",
                    output,
                    str(path.resolve()),
                ],
                stdout=subprocess.PIPE,
                stdin=subprocess.DEVNULL,
                stderr=errors,
                cwd=work,
                env={"PATH": os.environ.get("PATH", ""), "LC_ALL": "C"},
            ) as process:
                assert process.stdout is not None
                try:
                    # Bounded spool: metadata is limited too; it cannot fill the disk unchecked.
                    total = 0
                    limit = max_bytes + min(max_entries * 32768, 64 << 20)
                    while chunk := process.stdout.read(CHUNK):
                        total += len(chunk)
                        if total > limit:
                            fail(
                                "image_too_large",
                                "converting a SIF image",
                                "the Squashfs output exceeds the import limit",
                                "raise --max-size only for a trusted image",
                            )
                        stream.write(chunk)
                except BaseException:
                    process.kill()
                    raise
                if process.wait() != 0:
                    _invalid("unsquashfs could not read the partition")
        except OSError as error:
            _unsupported(f"unsquashfs could not run: {error.strerror}")
        stream.seek(0)
        entries, data = _listing(stream, Budget(max_bytes, max_entries))
        for entry in entries:
            if entry.kind == b"R" and data + entry.offset + entry.size > total:
                _invalid("a pseudo file's data is truncated")
        env = {} if no_image_environment else _environment(entries, stream, data)
        for item in environment:
            key, _, value = item.partition("=")
            env[key] = value
        layout = work / "oci"
        blobs = layout / "blobs" / "sha256"
        blobs.mkdir(parents=True)
        layer = layout / "layer.tar"
        with (
            layer.open("wb") as output_stream,
            tarfile.open(
                fileobj=output_stream, mode="w", format=tarfile.PAX_FORMAT
            ) as archive,
        ):
            for entry in entries:
                if _apptainer_file(entry) or entry.kind not in (b"D", b"R", b"S"):
                    continue
                info = tarfile.TarInfo(
                    os.fsdecode(entry.name) if entry.name != b"/" else "."
                )
                info.mode, info.mtime = entry.mode, entry.mtime
                if entry.kind == b"D":
                    info.type = tarfile.DIRTYPE
                elif entry.kind == b"S":
                    info.type, info.linkname = (
                        tarfile.SYMTYPE,
                        os.fsdecode(entry.target),
                    )
                else:
                    info.size = entry.size
                    stream.seek(data + entry.offset)
                archive.addfile(info, stream if entry.kind == b"R" else None)
        with layer.open("rb") as layer_stream:
            layer_digest, layer_size = stream_digest(layer_stream)
        layer.rename(blobs / layer_digest[7:])

        def blob(document: object, media: str) -> dict[str, object]:
            raw = json.dumps(
                document, sort_keys=True, separators=(",", ":"), ensure_ascii=True
            ).encode()
            digest = sha256_text(raw)
            (blobs / digest[7:]).write_bytes(raw)
            return {"mediaType": media, "digest": digest, "size": len(raw)}

        config = blob(
            {
                "architecture": architecture,
                "os": "linux",
                "rootfs": {"type": "layers", "diff_ids": [layer_digest]},
                "config": {
                    "Env": [f"{key}={value}" for key, value in sorted(env.items())]
                },
            },
            _CONFIG,
        )
        manifest = blob(
            {
                "schemaVersion": 2,
                "mediaType": _MANIFEST,
                "config": config,
                "layers": [
                    {"mediaType": _LAYER, "digest": layer_digest, "size": layer_size}
                ],
            },
            _MANIFEST,
        )
        (layout / "index.json").write_text(
            json.dumps({"schemaVersion": 2, "manifests": [manifest]})
        )
        (layout / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
        return layout
