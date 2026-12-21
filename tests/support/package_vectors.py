"""The package vectors (`spec/vectors/package-1.json`): how they are made.

`python -m tests.support.package_vectors` writes the file. The expected digests are
computed here independently of the framework's code (`framing_digest`), from the
framing that S2 2.3 states; the tar bytes of the reader cases are written with the
standard library's `tarfile` in several formats. `tests/unit/test_package_vectors.py`
checks the framework against the file.
"""

from __future__ import annotations

import base64
import gzip
import hashlib
import io
import json
import sys
import tarfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
VECTORS = ROOT / "spec" / "vectors" / "package-1.json"

type Files = list[tuple[str, bool, bytes]]


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode("ascii")


def _files(files: Files) -> list[dict[str, object]]:
    return [
        {"path": path, "executable": executable, "data": _b64(data)}
        for path, executable, data in files
    ]


def _frame(digest: Any, path: str, executable: bool, data: bytes) -> None:
    name = path.encode("utf-8")
    digest.update(len(name).to_bytes(8, "big"))
    digest.update(name)
    digest.update(b"\x01" if executable else b"\x00")
    digest.update(len(data).to_bytes(8, "big"))
    digest.update(data)


def framing_digest(
    manifest: bytes,
    bundle: Files,
    data: dict[str, Files],
    scenario: bytes | None,
    objects: Files,
) -> str:
    """The package digest by the framing of S2 2.3, written from the specification."""
    digest = hashlib.sha256()
    digest.update(len(manifest).to_bytes(8, "big"))
    digest.update(manifest)
    for path, executable, content in sorted(bundle):
        _frame(digest, path, executable, content)
    for name in sorted(data):
        for path, executable, content in sorted(data[name]):
            _frame(digest, f"/data/{name}/{path}", executable, content)
    if scenario is not None:
        _frame(digest, "/conformance.json", False, scenario)
        for path, executable, content in sorted(objects):
            _frame(digest, f"/conformance-objects/{path}", executable, content)
    return "sha256:" + digest.hexdigest()


MANIFEST = (
    json.dumps(
        {
            "format": "awere.manifest",
            "version": 1,
            "entry": "echo",
            "host": {"command": ["bin/host"]},
            "ports": [],
            "config_schema": {"id": "t.config", "version": "1.0"},
            "protocol": {"versions": {"1": {"minor_min": 0, "minor_max": 0}}},
        },
        indent=2,
    ).encode()
    + b"\n"
)
HOST = b"#!/bin/sh\nexec true\n"
SCENARIO = (
    b'{"format": "awere.conformance-scenario", "version": 1, "config": {},'
    b' "end": "1"}\n'
)
PIXEL = b"\x89PNG\r\n\x1a\n-pixel"


def _digest_case(
    name: str,
    manifest: bytes,
    bundle: Files,
    data: dict[str, Files] | None = None,
    scenario: bytes | None = None,
    objects: Files | None = None,
) -> dict[str, object]:
    data = data or {}
    objects = objects or []
    document: dict[str, object] = {"manifest": _b64(manifest), "bundle": _files(bundle)}
    if data:
        document["data"] = {key: _files(value) for key, value in sorted(data.items())}
    if scenario is not None:
        document["scenario"] = _b64(scenario)
        if objects:
            document["objects"] = _files(objects)
    return {
        "name": name,
        "input": document,
        "expected": {
            "digest": framing_digest(manifest, bundle, data, scenario, objects)
        },
    }


DEVELOPMENT_SCENARIO = (
    b'{"format": "awere.conformance-scenario", "version": 1, "config": {},'
    b' "end": "3", "requests": [{"at": "0", "port": "ask",'
    b' "value": {"caption": "one", "image": null},'
    b' "objects": [{"pointer": "/image", "file": "conformance-objects/pixel.png",'
    b' "media_type": "image/png"}]}]}\n'
)


def _canonical(value: object) -> bytes:
    """awere-json-1 (S1) for a value of ASCII strings, integers, lists and maps:
    members sorted, no whitespace."""
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _convert_case(name: str) -> dict[str, object]:
    """A development directory whose scenario names its request object by file: pack
    writes the scenario in the package form as canonical JSON (S2 2.13 item 4), and
    both forms have the digest of that package."""
    pixel = "sha256:" + hashlib.sha256(PIXEL).hexdigest()
    document = json.loads(DEVELOPMENT_SCENARIO)
    (request,) = document["requests"]
    del request["objects"]
    request["value"]["image"] = {
        "digest": pixel,
        "media_type": "image/png",
        "size": len(PIXEL),
    }
    request["object_pointers"] = ["/image"]
    scenario = _canonical(document)
    bundle: Files = [("bin/host", True, HOST)]
    objects: Files = [("sha256-" + pixel.removeprefix("sha256:"), False, PIXEL)]
    return {
        "name": name,
        "input": {
            "manifest": _b64(MANIFEST),
            "bundle": _files(bundle),
            "scenario": _b64(DEVELOPMENT_SCENARIO),
            "objects": _files([("pixel.png", False, PIXEL)]),
        },
        "expected": {
            "scenario": _b64(scenario),
            "digest": framing_digest(MANIFEST, bundle, {}, scenario, objects),
        },
    }


def _manifest_with_data(names: list[str]) -> bytes:
    document = json.loads(MANIFEST)
    document["data"] = {name: {"mount": f"data/{name}"} for name in names}
    return json.dumps(document, indent=2).encode() + b"\n"


def _info(path: str, kind: bytes, mode: int, size: int = 0) -> tarfile.TarInfo:
    info = tarfile.TarInfo(path)
    info.type, info.mode, info.size = kind, mode, size
    info.mtime, info.uid, info.gid, info.uname, info.gname = 0, 0, 0, "", ""
    return info


def _tar(
    entries: list[tuple[str, bytes, int, bytes]],
    form: int = tarfile.PAX_FORMAT,
    *,
    owners: bool = False,
) -> bytes:
    """A tar of `(path, kind, mode, bytes)` entries in this order."""
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w", format=form) as archive:
        for path, kind, mode, data in entries:
            info = _info(path, kind, mode, len(data))
            if owners:
                info.mtime, info.uid, info.gid = 1_700_000_000, 1000, 1000
                info.uname, info.gname = "author", "staff"
            if kind == tarfile.SYMTYPE:
                info.linkname = "elsewhere"
                info.size = 0
                archive.addfile(info)
            elif kind == tarfile.REGTYPE:
                archive.addfile(info, io.BytesIO(data))
            else:
                archive.addfile(info)
    return stream.getvalue()


D, F, L = tarfile.DIRTYPE, tarfile.REGTYPE, tarfile.SYMTYPE
GOOD = [
    ("bin", D, 0o755, b""),
    ("bin/host", F, 0o755, HOST),
    ("lib", D, 0o755, b""),
    ("lib/naïve.txt", F, 0o644, b"caf\xc3\xa9\n"),
]
GOOD_FILES = [
    {"path": "bin/host", "executable": True, "size": len(HOST)},
    {"path": "lib/naïve.txt", "executable": False, "size": 6},
]


def _reader_case(
    name: str, tar: bytes, expected: object, *, compressed: bool = False
) -> dict[str, object]:
    return {
        "name": name,
        "input": {"tar": _b64(tar), "compressed": compressed},
        "expected": expected,
    }


def cases() -> list[dict[str, object]]:
    bundle: Files = [("bin/host", True, HOST)]
    nested: Files = [
        ("bin/host", True, HOST),
        ("lib/deep/naïve.txt", False, "café\n".encode()),
        ("readme.md", False, b"# echo\n"),
    ]
    found: list[dict[str, object]] = [
        _digest_case("digest-manifest-and-host", MANIFEST, bundle),
        _digest_case(
            "digest-nested-non-ascii-and-scenario",
            MANIFEST,
            nested,
            scenario=SCENARIO,
            objects=[("sha256-" + hashlib.sha256(PIXEL).hexdigest(), False, PIXEL)],
        ),
        _digest_case(
            "digest-data-parts",
            _manifest_with_data(["example", "more-data"]),
            bundle,
            data={
                "more-data": [("table.csv", False, b"a,b\n1,2\n")],
                "example": [
                    ("README.md", False, b"# example\n"),
                    ("tools/run", True, b"#!/bin/sh\n"),
                ],
            },
        ),
        _digest_case("digest-empty-file", MANIFEST, [*bundle, ("empty", False, b"")]),
        _convert_case("convert-development-scenario"),
        _reader_case("reader-writer-form", _tar(GOOD), {"files": GOOD_FILES}),
        _reader_case(
            "reader-ustar-other-order-times-and-owners",
            _tar(list(reversed(GOOD)), tarfile.USTAR_FORMAT, owners=True),
            {"files": GOOD_FILES},
        ),
        _reader_case(
            "reader-gnu-without-directory-entries",
            _tar([entry for entry in GOOD if entry[1] == F], tarfile.GNU_FORMAT),
            {"files": GOOD_FILES},
        ),
        _reader_case(
            "reader-gzip",
            gzip.compress(_tar(GOOD), mtime=0),
            {"files": GOOD_FILES},
            compressed=True,
        ),
        _reader_case(
            "reader-directory-mode-0644",
            _tar([("bin", D, 0o644, b""), ("bin/host", F, 0o755, HOST)]),
            {"error": "bundle_entry_invalid"},
        ),
        _reader_case(
            "reader-file-mode-0600",
            _tar([("host", F, 0o600, HOST)]),
            {"error": "bundle_entry_invalid"},
        ),
        _reader_case(
            "reader-symbolic-link",
            _tar([("host", F, 0o755, HOST), ("link", L, 0o777, b"")]),
            {"error": "bundle_entry_invalid"},
        ),
        _reader_case(
            "reader-duplicate-path",
            _tar([("host", F, 0o755, HOST), ("host", F, 0o755, HOST)]),
            {"error": "bundle_entry_invalid"},
        ),
        _reader_case(
            "reader-parent-segment",
            _tar([("../host", F, 0o755, HOST)]),
            {"error": "bundle_entry_invalid"},
        ),
        _reader_case(
            "reader-absolute-path",
            _tar([("/host", F, 0o755, HOST)]),
            {"error": "bundle_entry_invalid"},
        ),
        _reader_case(
            "reader-empty-directory",
            _tar([("host", F, 0o755, HOST), ("empty", D, 0o755, b"")]),
            {"error": "bundle_entry_invalid"},
        ),
        _reader_case(
            "reader-file-below-file",
            _tar([("host", F, 0o755, HOST), ("host/inner", F, 0o644, b"x")]),
            {"error": "bundle_entry_invalid"},
        ),
        _reader_case(
            "reader-not-a-tar", b"not a tar\n" * 60, {"error": "bundle_unreadable"}
        ),
    ]
    return found


def document() -> dict[str, object]:
    return {
        "description": (
            "Component package vectors (S2 2.3): the package digest over a package's"
            " content, and the strict reader of the tar form of a bundle, a data part"
            " and conformance-objects.tar. The digests are computed from the"
            " framing, independently of the framework."
        ),
        "layout": {
            "digest": (
                "input: manifest (base64 bytes), bundle (files), data (files by entry"
                " name, optional), scenario (base64 bytes, optional) and objects"
                " (files, optional), each file {path, executable, data (base64)};"
                " expected: {digest}. Both forms of the component have it: a package"
                " (the tars written in any order or format) and a development"
                " directory."
            ),
            "convert": (
                "input: a development directory: manifest, bundle, scenario (base64"
                " bytes, in the development form: request objects name files) and"
                " objects (the files below conformance-objects/); expected: scenario"
                " (base64 bytes of the scenario in the package form as pack writes"
                " it: canonical JSON, awere-json-1) and digest (of the development"
                " directory and of the package that pack writes)."
            ),
            "reader": (
                "input: tar (base64 bytes) and compressed (gzip); expected: {files:"
                " [{path, executable, size}] sorted by path} when the reader accepts"
                " it, or {error: code} when it refuses it (bundle_entry_invalid,"
                " bundle_unreadable)."
            ),
        },
        "cases": cases(),
    }


def main() -> int:
    VECTORS.write_text(
        json.dumps(document(), indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
    )
    print(f"wrote {VECTORS.relative_to(ROOT)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
