"""Repack the full experiment and A3 export specimens with fixed release provenance.

Run `python -m tests.support.export_audit_vectors DIRECTORY` from the repository root.
DIRECTORY receives the archives under `exports/` and `experiment-export-1.json`
with the matching roots. The checked-in archives supply the specimen payloads
and deliberate faults. Refresh the annex fixtures with `export_fixtures` first
to regenerate the two sealed audit cases from the sealed run example. Pass
`spec/vectors` to refresh the audit vectors in place.
"""

from __future__ import annotations

import argparse
import io
import json
import warnings
import zipfile
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from awere.base.canonical import canonical_bytes, sha256_text
from awere.export import sealing
from awere.export.container import write_bytes
from awere.storage.repositories.history_index import chain_link, chain_start
from awere.values.common import FrozenMap
from awere.values.keys import ExportKey, LocalKeyBindings
from tests.support.vectors import VECTOR_DIRECTORY

RELEASE = "0.9.0"
SDK_HOST = "awere-python-sdk"
EXPERIMENT = "experiment-export.json"
CHECKPOINT = "checkpoint-file.json"
RUN = "run-export.json"
LOCAL_CASE = "local-name.awere-run"
MANIFEST = "experiment-export-1.json"
SOURCE_KEY = ExportKey("source", LocalKeyBindings({"source": lambda: "27" * 32}))
SEALED_RUN = "sealed-run-export-1.awere-run"
SEALED_AUDITS = {"sealed-damaged-tag.awere-run", "sealed-deflated.awere-run"}
RUN_SPECIMENS = (
    "run-export-dynamic-digest.awere-run",
    "run-export-finalized-retry.awere-run",
    "run-export-interrupted-retry.awere-run",
)


def _needs_release(version: object) -> bool:
    return isinstance(version, str) and version != RELEASE


def _set_release(payload: dict[str, Any]) -> bool:
    """Name the release as the framework and as the SDK host of a record."""
    changed = False
    if _needs_release(payload.get("framework_version")):
        payload["framework_version"] = RELEASE
        changed = True
    host = payload.get("implementation")
    if (
        isinstance(host, dict)
        and host.get("name") == SDK_HOST
        and _needs_release(host.get("version"))
    ):
        host["version"] = RELEASE
        changed = True
    return changed


def _jsonl(data: bytes) -> list[dict[str, Any]]:
    return [json.loads(line) for line in data.splitlines()]


def _encode_lines(rows: list[dict[str, Any]]) -> bytes:
    return b"".join(canonical_bytes(row) + b"\n" for row in rows)


def _row_bytes(row: dict[str, Any], before: bytes, after: bytes) -> None:
    """Follow a changed member while preserving deliberate digest and size faults."""
    if row["digest"] == sha256_text(before):
        row["digest"] = sha256_text(after)
    if row["size"] == len(before):
        row["size"] = len(after)


def _journal_head(stream: str, rows: list[dict[str, Any]]) -> str:
    head = chain_start(stream).value
    for row in rows:
        head = chain_link(
            head,
            row["stream_id"],
            row["sequence"],
            row["record_type"],
            row["record_version"],
            row["payload_digest"],
        ).value
    return head


def _run_members(root: dict[str, Any], members: dict[str, bytes]) -> None:
    original = members.copy()
    run = root["content"]["run"]
    for path, data in original.items():
        if path != "run/metadata.jsonl" and not path.startswith("run/journals/"):
            continue
        rows = _jsonl(data)
        for row in rows:
            payload = row["payload"]
            before = sha256_text(canonical_bytes(payload))
            if _set_release(payload) and row["payload_digest"] == before:
                row["payload_digest"] = sha256_text(canonical_bytes(payload))
        members[path] = _encode_lines(rows)
    for segment in run["journal_streams"]["segments"]:
        path = segment["path"]
        streams = _jsonl(original[path])
        for stream in streams:
            journal = stream["path"]
            if original[journal] == members[journal]:
                continue
            before = _journal_head(stream["stream_id"], _jsonl(original[journal]))
            if stream["journal_digest"] == before:
                stream["journal_digest"] = _journal_head(
                    stream["stream_id"], _jsonl(members[journal])
                )
        members[path] = _encode_lines(streams)
        _row_bytes(segment, original[path], members[path])
    for segment in run["entries"]["segments"]:
        path = segment["path"]
        entries = _jsonl(original[path])
        for entry in entries:
            member = entry["path"]
            if member in original:
                _row_bytes(entry, original[member], members[member])
        members[path] = _encode_lines(entries)
        _row_bytes(segment, original[path], members[path])


def _experiment_members(root: dict[str, Any], members: dict[str, bytes]) -> None:
    for group in ("sources", "runs"):
        for row in root["content"][group]:
            path = row["path"]
            if path not in members:
                continue
            before = members[path]
            after, old_root, new_root = _repack(before, Path(path).name)
            members[path] = after
            _row_bytes(row, before, after)
            if old_root is not None and row.get("content_root") == old_root:
                row["content_root"] = new_root


class _FixtureName(zipfile.ZipInfo):
    """Keep the original filename bytes in the ZIP name refusal specimens."""

    def _encodeFilenameFlags(self) -> tuple[bytes, int]:
        return self.orig_filename.encode("cp437"), self.flag_bits


def _sealed_checkpoint(
    source: zipfile.ZipFile, data: bytes
) -> tuple[bytes, str | None, str | None]:
    envelope = json.loads(source.read("envelope.json"))
    if envelope["container"]["format"] != "awere.checkpoint-file":
        return data, None, None
    protection = envelope["protection"]
    option = FrozenMap(protection["encryption"])
    reader = sealing.SealedReader(
        source, sealing.open_seal(option, SOURCE_KEY, ValueError)
    )
    root = json.loads(reader.read(CHECKPOINT))
    old_root = root["content_root"]
    if not _needs_release(root["creation"]["producer_version"]):
        return data, old_root, old_root
    root["creation"].update(created_at_unix_ns=0, producer_version=RELEASE)
    content = root["content"]
    payloads = {
        row["path"]: reader.read(row["path"])
        for row in content["objects"] + content["schemas"]
    }
    # The published key protects only this test specimen. Derive new fixture
    # material from its updated root and member digests for a reproducible seal.
    seed = canonical_bytes(root)
    material = iter(
        sha256(purpose + seed).digest()
        for purpose in (b"awere vector salt\0", b"awere vector data key\0")
    )
    with patch.object(sealing, "os", SimpleNamespace(urandom=lambda _: next(material))):
        seal = sealing.new_seal(
            SOURCE_KEY, protection["encryption"]["suite"], ValueError
        )
    protection["encryption"] = dict(seal.option)
    content["protection"] = protection
    root["content_root"] = sha256_text(canonical_bytes(content))
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w") as archive:
        write_bytes(archive, "envelope.json", canonical_bytes(envelope))
        writer = seal.writer(archive)
        payloads[CHECKPOINT] = canonical_bytes(root)
        for path, payload in sorted(payloads.items()):
            write_bytes(writer, path, payload)
    return out.getvalue(), old_root, root["content_root"]


def _repack(data: bytes, name: str) -> tuple[bytes, str | None, str | None]:
    # The local-name specimen has a differently cased local header.
    readable = (
        data.replace(b"Run-export.json", b"run-export.json", 1)
        if name == LOCAL_CASE
        else data
    )
    out = io.BytesIO()
    with (
        zipfile.ZipFile(io.BytesIO(readable)) as source,
        zipfile.ZipFile(out, "w") as target,
    ):
        infos = source.infolist()
        if "envelope.json" in source.namelist():
            return _sealed_checkpoint(source, data)
        records = [(info, source.read(info)) for info in infos]
        original_members = {info.filename: payload for info, payload in records}
        members = original_members.copy()
        root_name = next(
            key
            for key in (EXPERIMENT, CHECKPOINT, RUN, "rün-export.json")
            if key in members
        )
        root = json.loads(members[root_name])
        old_root = root.get("content_root")
        root_matches_content = old_root == sha256_text(canonical_bytes(root["content"]))
        creation = root["creation"]
        if _needs_release(creation["producer_version"]):
            creation.update(created_at_unix_ns=0, producer_version=RELEASE)
        if root_name in {RUN, "rün-export.json"}:
            _run_members(root, members)
        elif root_name == EXPERIMENT:
            _experiment_members(root, members)
        if root_matches_content:
            root["content_root"] = sha256_text(canonical_bytes(root["content"]))
        members[root_name] = canonical_bytes(root)
        new_root = root.get("content_root")
        if members == original_members:
            return data, old_root, new_root

        with warnings.catch_warnings():
            warnings.filterwarnings("ignore", "Duplicate name:", UserWarning)
            for info, original in records:
                # Duplicate entries carry their own bytes. Refresh both copies
                # of the root when the duplicate is itself the root.
                payload = (
                    members[info.filename]
                    if original == original_members[info.filename]
                    or info.filename == root_name
                    else original
                )
                name_type = (
                    _FixtureName
                    if info.orig_filename != info.filename
                    or info.filename == "rün-export.json"
                    else zipfile.ZipInfo
                )
                entry = name_type(info.orig_filename, info.date_time)
                entry.compress_type = info.compress_type
                entry.create_system = info.create_system
                entry.external_attr = info.external_attr
                entry.internal_attr = info.internal_attr
                entry.extra = info.extra
                entry.comment = info.comment
                target.writestr(entry, payload)
        target.comment = source.comment
    result = out.getvalue()
    if name == LOCAL_CASE:
        result = result.replace(b"run-export.json", b"Run-export.json", 1)
    return result, old_root, new_root


def _sealed_audit(path: Path, name: str) -> bytes:
    """Write a compression refusal or a journal authentication failure."""
    out = io.BytesIO()
    with zipfile.ZipFile(path) as source, zipfile.ZipFile(out, "w") as target:
        for info in source.infolist():
            payload = source.read(info)
            if name == "sealed-deflated.awere-run" and info.filename != "envelope.json":
                info.compress_type = zipfile.ZIP_DEFLATED
            if (
                name == "sealed-damaged-tag.awere-run"
                and info.filename == "run/journals/000001.jsonl"
            ):
                payload = payload[:-1] + bytes([payload[-1] ^ 1])
            target.writestr(info, payload)
    return out.getvalue()


def write(directory: Path) -> None:
    source = VECTOR_DIRECTORY / "exports"
    expectations = json.loads((VECTOR_DIRECTORY / MANIFEST).read_bytes())
    archives = [
        *source.glob("experiment-export-1*.awere-exp"),
        *(source / "experiment-export-1-invalid").glob("*.awere-exp"),
        *(source / "run-export-a3").glob("*.awere-run"),
        *(source / name for name in RUN_SPECIMENS),
    ]
    for path in sorted(archives):
        original = path.read_bytes()
        if path.name in SEALED_AUDITS:
            repacked = _sealed_audit(source / SEALED_RUN, path.name)
            old_root = new_root = None
        else:
            repacked, old_root, new_root = _repack(original, path.name)
        if path.name in expectations["archives"]:
            expectations["archives"][path.name]["input"]["content_root"] = new_root
        destination = directory / "exports" / path.relative_to(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if not destination.exists() or destination.read_bytes() != repacked:
            destination.write_bytes(repacked)
        if repacked != original:
            print(f"{path.relative_to(source)} {old_root} {new_root}")
    (directory / MANIFEST).write_text(
        json.dumps(expectations, indent=2) + "\n", encoding="utf-8"
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    write(parser.parse_args().directory)
