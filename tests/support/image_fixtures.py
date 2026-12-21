"""Hostile and ordinary image material for the image store tests: tar archives built
header by header, OCI layouts, docker-save archives and a fake registry on loopback."""

from __future__ import annotations

import gzip
import hashlib
import http.server
import io
import json
import tarfile
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

OCI_MANIFEST = "application/vnd.oci.image.manifest.v1+json"
OCI_INDEX = "application/vnd.oci.image.index.v1+json"
OCI_CONFIG = "application/vnd.oci.image.config.v1+json"
LAYER_TAR = "application/vnd.oci.image.layer.v1.tar"
LAYER_GZIP = "application/vnd.oci.image.layer.v1.tar+gzip"


def digest(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


@dataclass
class M:
    """One tar member."""

    name: str
    type: bytes = tarfile.REGTYPE
    data: bytes = b""
    link: str = ""
    mode: int = 0o644
    mtime: int = 1_700_000_000
    uid: int = 0
    gid: int = 0


def file(name: str, data: bytes = b"x", mode: int = 0o644, **more) -> M:
    return M(name, tarfile.REGTYPE, data, mode=mode, **more)


def directory(name: str, mode: int = 0o755) -> M:
    return M(name, tarfile.DIRTYPE, mode=mode)


def symlink(name: str, target: str) -> M:
    return M(name, tarfile.SYMTYPE, link=target, mode=0o777)


def hardlink(name: str, target: str) -> M:
    return M(name, tarfile.LNKTYPE, link=target)


def tar_bytes(members: list[M], *, fmt: int = tarfile.PAX_FORMAT) -> bytes:
    """A tar of `members`, exactly as given (names are not checked or cleaned)."""
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=fmt) as archive:
        for m in members:
            info = tarfile.TarInfo(m.name)
            info.type = m.type
            info.mode = m.mode
            info.mtime = m.mtime
            info.uid = m.uid
            info.gid = m.gid
            info.linkname = m.link
            if m.type == tarfile.REGTYPE:
                info.size = len(m.data)
                archive.addfile(info, io.BytesIO(m.data))
            else:
                if m.type in (tarfile.CHRTYPE, tarfile.BLKTYPE):
                    info.devmajor, info.devminor = 1, 3
                archive.addfile(info)
    return out.getvalue()


def raw_header(
    name: bytes,
    kind: bytes = b"0",
    size: int = 0,
    mode: int = 0o644,
    linkname: bytes = b"",
    checksum_ok: bool = True,
) -> bytes:
    """One 512-byte ustar header written by hand, for cases `tarfile` will not write."""
    block = bytearray(512)
    block[0 : len(name)] = name[:100]
    block[100:108] = b"%07o\0" % mode
    block[108:116] = b"0000000\0"
    block[116:124] = b"0000000\0"
    block[124:136] = b"%011o\0" % size
    block[136:148] = b"%011o\0" % 0
    block[148:156] = b" " * 8
    block[156:157] = kind
    block[157 : 157 + len(linkname)] = linkname[:100]
    block[257:265] = b"ustar\x0000"
    total = sum(block) if checksum_ok else 1
    block[148:156] = b"%06o\0 " % total
    return bytes(block)


def pad(data: bytes) -> bytes:
    return data + bytes(-len(data) % 512)


def end() -> bytes:
    return bytes(1024)


def pax_path(name: bytes, real: bytes = b"x") -> bytes:
    """A regular file whose pax `path` record is `name` (raw bytes, NUL allowed)."""
    record = b" path=" + name + b"\n"
    length = len(record)
    while len(b"%d" % length) + len(record) != length:
        length = len(b"%d" % length) + len(record)
    body = b"%d" % length + record
    return (
        raw_header(b"PaxHeader", b"x", len(body)) + pad(body) + raw_header(real) + end()
    )


def gz(data: bytes) -> bytes:
    return gzip.compress(data, mtime=0)


# -- images ---------------------------------------------------------------------------


@dataclass
class Image:
    """A built image: blobs by digest and its manifest."""

    manifest_raw: bytes
    manifest_digest: str
    blobs: dict[str, bytes]
    config_raw: bytes
    layer_digests: list[str]


def build_image(
    layers: list[bytes],
    *,
    compress: bool = False,
    os_name: str = "linux",
    diff_ids: list[str] | None = None,
    env: list[str] | None = None,
) -> Image:
    """An OCI image of the layer tars `layers`."""
    blobs: dict[str, bytes] = {}
    descriptors = []
    for layer in layers:
        data = gz(layer) if compress else layer
        blobs[digest(data)] = data
        descriptors.append(
            {
                "mediaType": LAYER_GZIP if compress else LAYER_TAR,
                "digest": digest(data),
                "size": len(data),
            }
        )
    config = {
        "architecture": "amd64",
        "os": os_name,
        "created": "2026-01-01T00:00:00Z",
        "config": {"Env": ["PATH=/usr/bin"] if env is None else env},
        "rootfs": {
            "type": "layers",
            "diff_ids": diff_ids
            if diff_ids is not None
            else [digest(x) for x in layers],
        },
    }
    config_raw = json.dumps(config, sort_keys=True).encode()
    blobs[digest(config_raw)] = config_raw
    manifest = {
        "schemaVersion": 2,
        "mediaType": OCI_MANIFEST,
        "config": {
            "mediaType": OCI_CONFIG,
            "digest": digest(config_raw),
            "size": len(config_raw),
        },
        "layers": descriptors,
    }
    manifest_raw = json.dumps(manifest, sort_keys=True).encode()
    return Image(
        manifest_raw,
        digest(manifest_raw),
        blobs,
        config_raw,
        [str(d["digest"]) for d in descriptors],
    )


def build_index(images: list[Image], platforms: list[str]) -> tuple[bytes, str]:
    index = {
        "schemaVersion": 2,
        "mediaType": OCI_INDEX,
        "manifests": [
            {
                "mediaType": OCI_MANIFEST,
                "digest": image.manifest_digest,
                "size": len(image.manifest_raw),
                "platform": {"os": "linux", "architecture": arch},
            }
            for image, arch in zip(images, platforms, strict=True)
        ],
    }
    raw = json.dumps(index, sort_keys=True).encode()
    return raw, digest(raw)


def write_layout(
    directory_: Path, images: list[Image], *, nested: bool = False
) -> Path:
    """An OCI image layout in `directory_`; its index.json lists every image (or, with
    `nested`, one index that lists them, as containerd writes it)."""
    blobs_dir = directory_ / "blobs" / "sha256"
    blobs_dir.mkdir(parents=True)
    (directory_ / "oci-layout").write_text('{"imageLayoutVersion":"1.0.0"}')
    listed = []
    for image in images:
        for key, data in {
            **image.blobs,
            image.manifest_digest: image.manifest_raw,
        }.items():
            (blobs_dir / key.split(":")[1]).write_bytes(data)
        listed.append(
            {
                "mediaType": OCI_MANIFEST,
                "digest": image.manifest_digest,
                "size": len(image.manifest_raw),
                "platform": {"os": "linux", "architecture": "amd64"},
            }
        )
    if nested:
        raw, index_digest = build_index(images, ["amd64"] * len(images))
        (blobs_dir / index_digest.split(":")[1]).write_bytes(raw)
        listed = [{"mediaType": OCI_INDEX, "digest": index_digest, "size": len(raw)}]
    (directory_ / "index.json").write_text(
        json.dumps({"schemaVersion": 2, "manifests": listed})
    )
    return directory_


def tar_of_directory(source: Path, target: Path) -> Path:
    with tarfile.open(target, "w") as archive:
        for path in sorted(source.rglob("*")):
            archive.add(path, arcname=str(path.relative_to(source)), recursive=False)
    return target


def docker_save(target: Path, layers: list[bytes], *, links: bool = False) -> Path:
    """A legacy `docker save` archive: manifest.json and one layer.tar per layer."""
    config = json.dumps(
        {
            "architecture": "amd64",
            "os": "linux",
            "rootfs": {"type": "layers", "diff_ids": [digest(x) for x in layers]},
        }
    ).encode()
    names = [f"{i:02x}/layer.tar" for i in range(len(layers))]
    members = [file("config.json", config)]
    manifest = [{"Config": "config.json", "RepoTags": ["x:1"], "Layers": names}]
    if links:
        members += [file(f"blobs/sha256/{digest(x)[7:]}", x) for x in layers]
        members += [
            symlink(name, f"../blobs/sha256/{digest(x)[7:]}")
            for name, x in zip(names, layers, strict=True)
        ]
    else:
        members += [file(name, x) for name, x in zip(names, layers, strict=True)]
    members.append(file("manifest.json", json.dumps(manifest).encode()))
    target.write_bytes(tar_bytes(members))
    return target


# -- a registry -----------------------------------------------------------------------


class Registry:
    """A registry v2 on 127.0.0.1 serving `images` by digest. Options change what it does
    wrong or how it authenticates; `requests` records every request with its headers."""

    def __init__(self, images: list[Image], repository: str = "team/app") -> None:
        self.repository = repository
        self.manifests: dict[str, tuple[bytes, str]] = {}
        self.blobs: dict[str, bytes] = {}
        for image in images:
            self.manifests[image.manifest_digest] = (image.manifest_raw, OCI_MANIFEST)
            self.blobs.update(image.blobs)
        self.token: str | None = None
        self.basic = False
        self.redirect_blobs_to: str | None = None
        self.corrupt: Callable[[str, bytes], bytes] | None = None
        self.requests: list[tuple[str, dict[str, str]]] = []
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), self._handler())
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)

    @property
    def host(self) -> str:
        return f"127.0.0.1:{self.port}"

    def reference(self, digest_: str) -> str:
        return f"{self.host}/{self.repository}@{digest_}"

    def add_index(self, raw: bytes) -> str:
        self.manifests[digest(raw)] = (raw, OCI_INDEX)
        return digest(raw)

    def _handler(self):
        registry = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, format, *args):  # silence
                pass

            def _send(self, code, body=b"", headers=None):
                self.send_response(code)
                for key, value in (headers or {}).items():
                    self.send_header(key, value)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_GET(self):
                registry.requests.append((self.path, dict(self.headers)))
                if self.path.startswith("/token"):
                    return self._send(
                        200, json.dumps({"token": registry.token}).encode()
                    )
                if self.path.startswith("/cdn/"):
                    return self._send(200, registry.blobs[self.path[5:]])
                if registry.basic:
                    return self._send(
                        401, headers={"WWW-Authenticate": 'Basic realm="x"'}
                    )
                if registry.token is not None:
                    if self.headers.get("Authorization") != f"Bearer {registry.token}":
                        challenge = (
                            f'Bearer realm="http://{registry.host}/token",'
                            'service="fake"'
                        )
                        return self._send(401, headers={"WWW-Authenticate": challenge})
                prefix = f"/v2/{registry.repository}/"
                if not self.path.startswith(prefix):
                    return self._send(404)
                kind, _, name = self.path[len(prefix) :].partition("/")
                if kind == "manifests" and name in registry.manifests:
                    raw, media = registry.manifests[name]
                    if registry.corrupt:
                        raw = registry.corrupt(name, raw)
                    return self._send(200, raw, {"Content-Type": media})
                if kind == "blobs" and name in registry.blobs:
                    if registry.redirect_blobs_to:
                        return self._send(
                            307,
                            headers={
                                "Location": f"{registry.redirect_blobs_to}/cdn/{name}"
                            },
                        )
                    body = registry.blobs[name]
                    if registry.corrupt:
                        body = registry.corrupt(name, body)
                    return self._send(200, body)
                return self._send(404)

        return Handler


@contextmanager
def registry(images: list[Image], **options) -> Iterator[Registry]:
    server = Registry(images)
    for key, value in options.items():
        setattr(server, key, value)
    server.thread.start()
    try:
        yield server
    finally:
        server.server.shutdown()
        server.server.server_close()
