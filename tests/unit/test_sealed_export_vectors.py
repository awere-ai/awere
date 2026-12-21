"""The sealed-export vectors match the reference implementation and the prose.

``spec/vectors/sealed-export-1.json`` states the construction of S7A 7A.5 byte
for byte so that another implementation can cross-check it. Every vector is
recomputed twice: with the reference implementation (`awere.export.sealing`,
through the same streams the exporter and the reader use) and straight from the
layout prose with the `cryptography` primitives.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import zipfile
from pathlib import Path
from typing import Any, cast

import pytest
from cryptography.hazmat.primitives.ciphers.aead import AESGCM, ChaCha20Poly1305
from cryptography.hazmat.primitives.hashes import SHA256
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

from awere.export import sealing
from awere.values.common import FrozenMap

_VECTORS = json.loads(
    (
        Path(__file__).resolve().parents[2]
        / "spec"
        / "vectors"
        / "sealed-export-1.json"
    ).read_text(encoding="utf-8")
)
_SUITES = cast(list[dict[str, Any]], _VECTORS["suites"])


def _error(message: str) -> Exception:
    return ValueError(message)


def _pattern(length: int) -> bytes:
    return bytes(index % 251 for index in range(length))


def _plaintext(member: dict[str, Any]) -> bytes:
    if "plaintext" in member:
        return bytes.fromhex(member["plaintext"])
    return _pattern(member["plaintext_pattern_length"])


def _seal(vector: dict[str, Any]) -> sealing.Seal:
    return sealing.Seal._from_data_key(
        vector["suite"],
        bytes.fromhex(vector["salt"]),
        FrozenMap(vector["option"]),
        bytes.fromhex(vector["data_key"]),
        _error,
    )


def _check_sealed(member: dict[str, Any], stored: bytes) -> None:
    if "sealed" in member:
        assert stored.hex() == member["sealed"]
        return
    assert len(stored) == member["sealed_size"]
    assert "sha256:" + hashlib.sha256(stored).hexdigest() == member["sealed_sha256"]
    step = sealing.CHUNK_BYTES + sealing.TAG_BYTES
    ends = [min(start + step, len(stored)) for start in range(0, len(stored), step)]
    tags = [stored[end - sealing.TAG_BYTES : end].hex() for end in ends]
    assert tags == [chunk["tag"] for chunk in member["chunks"]]


def test_constants_and_hkdf_match_the_vectors() -> None:
    assert _VECTORS["format"] == sealing.SEALED_EXPORT_FORMAT
    # The version 1 construction.
    assert _VECTORS["version"] == 1
    assert _VECTORS["constants"] == {
        "chunk_bytes": sealing.CHUNK_BYTES,
        "tag_bytes": sealing.TAG_BYTES,
        "nonce_bytes": sealing.NONCE_BYTES,
    }
    assert sorted(vector["suite"] for vector in _SUITES) == sorted(sealing.SUITES)
    for case in _VECTORS["hkdf"]:
        assert (
            sealing.hkdf_sha256(
                bytes.fromhex(case["ikm"]),
                bytes.fromhex(case["salt"]),
                bytes.fromhex(case["info"]),
                case["length"],
            ).hex()
            == case["okm"]
        )


@pytest.mark.parametrize("vector", _SUITES, ids=lambda value: value["suite"])
def test_key_derivation_and_names_need_no_extra(vector: dict[str, Any]) -> None:
    master = bytes.fromhex(vector["master_key"])
    salt = bytes.fromhex(vector["salt"])
    assert sealing.key_fingerprint(master) == vector["key_id"]
    assert (
        sealing._wrapping_key(master, salt, vector["suite"]).hex()
        == vector["key_wrapping_key"]
    )
    seal = _seal(vector)
    assert seal._name_key.hex() == vector["object_name_key"]
    for value in vector["objects"]:
        assert seal.stored_name(value["path"]) == value["stored_name"]
        keyed = hmac.new(
            bytes.fromhex(vector["object_name_key"]),
            ("sha256:" + value["path"].removeprefix("objects/sha256-")).encode("ascii"),
            hashlib.sha256,
        ).hexdigest()
        assert value["stored_name"] == "objects/hmac-sha256/" + keyed
    for member in vector["members"]:
        assert seal.member_key(member["path"]).hex() == member["member_key"]
        assert seal.associated_data(member["path"]).hex() == member["associated_data"]
        expected = sealing.sealed_size(len(_plaintext(member)))
        assert sealing.plain_size(expected) == len(_plaintext(member))
    assert vector["option"] == {
        "kind": "aead",
        "suite": vector["suite"],
        "key_id": vector["key_id"],
        "salt": vector["salt"],
        "wrapped_key": vector["wrapped_key"],
    }


@pytest.mark.parametrize("vector", _SUITES, ids=lambda value: value["suite"])
def test_reference_implementation_reproduces_every_member(
    vector: dict[str, Any],
) -> None:
    seal = _seal(vector)
    master = bytes.fromhex(vector["master_key"])
    wrapping = sealing._wrapping_key(master, seal.salt, vector["suite"])
    assert (
        sealing.aead(vector["suite"], wrapping, _error)
        .decrypt(
            bytes(12), bytes.fromhex(vector["wrapped_key"]), b"awere-seal/1 data-key"
        )
        .hex()
        == vector["data_key"]
    )
    for member in vector["members"]:
        buffer = io.BytesIO()
        data = _plaintext(member)
        with zipfile.ZipFile(buffer, "w") as physical:
            info = zipfile.ZipInfo(member["path"])
            info.create_system = 3
            info.external_attr = 0o100600 << 16
            with seal.writer(physical).open(info, "w") as stream:
                # Uneven writes exercise the chunk boundaries.
                for offset in range(0, len(data), 7000):
                    stream.write(data[offset : offset + 7000])
        with zipfile.ZipFile(buffer, "r") as physical:
            _check_sealed(member, physical.read(seal.stored_name(member["path"]) or ""))
            reader = sealing.SealedReader(physical, seal)
            assert reader.read(member["path"]) == data
            assert reader.getinfo(member["path"]).file_size == len(data)


@pytest.mark.parametrize("vector", _SUITES, ids=lambda value: value["suite"])
def test_layout_prose_reproduces_every_member(vector: dict[str, Any]) -> None:
    cipher = {
        "aes-256-gcm+hkdf-sha256": AESGCM,
        "chacha20-poly1305+hkdf-sha256": ChaCha20Poly1305,
    }[vector["suite"]]

    def derive(ikm: bytes, salt: bytes | None, info: bytes, length: int) -> bytes:
        return HKDF(SHA256(), length, salt, info).derive(ikm)

    master = bytes.fromhex(vector["master_key"])
    salt = bytes.fromhex(vector["salt"])
    data_key = bytes.fromhex(vector["data_key"])
    assert derive(master, None, b"awere-seal/1 key-id", 16).hex() == vector["key_id"]
    wrapping = derive(
        master, salt, b"awere-seal/1 key-wrap " + vector["suite"].encode(), 32
    )
    assert (
        cipher(wrapping).encrypt(bytes(12), data_key, b"awere-seal/1 data-key").hex()
        == vector["wrapped_key"]
    )
    assert (
        derive(data_key, salt, b"awere-seal/1 object-name", 32).hex()
        == vector["object_name_key"]
    )
    for member in vector["members"]:
        path = member["path"].encode()
        key = derive(data_key, salt, b"awere-seal/1 member\x00" + path, 32)
        associated = b"awere-seal/1 chunk\x00" + salt + path
        data = _plaintext(member)
        chunks = [
            data[start : start + _VECTORS["constants"]["chunk_bytes"]]
            for start in range(0, len(data), _VECTORS["constants"]["chunk_bytes"])
        ] or [b""]
        stored = b"".join(
            cipher(key).encrypt(
                index.to_bytes(11, "big")
                + (b"\x01" if index == len(chunks) - 1 else b"\x00"),
                chunk,
                associated,
            )
            for index, chunk in enumerate(chunks)
        )
        _check_sealed(member, stored)
        if "chunks" in member:
            assert [value["nonce"] for value in member["chunks"]] == [
                (
                    index.to_bytes(11, "big")
                    + (b"\x01" if index == len(chunks) - 1 else b"\x00")
                ).hex()
                for index in range(len(chunks))
            ]


def test_reordered_dropped_and_extended_chunks_do_not_authenticate() -> None:
    vector = _SUITES[0]
    seal = _seal(vector)
    path = "runs/000001/journals/000001.jsonl"
    data = _pattern(3 * sealing.CHUNK_BYTES + 11)
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as physical:
        seal.writer(physical).writestr(zipfile.ZipInfo(path), data)
    stored = zipfile.ZipFile(buffer).read(path)
    step = sealing.CHUNK_BYTES + sealing.TAG_BYTES
    chunks = [stored[start : start + step] for start in range(0, len(stored), step)]
    other = _seal({**vector, "salt": "00" * sealing.SALT_BYTES})
    for changed, owner in (
        (chunks[1] + chunks[0] + chunks[2] + chunks[3], seal),  # reordered
        (b"".join(chunks[:3]), seal),  # last chunk dropped at a chunk boundary
        (b"".join(chunks[:1]), seal),  # truncated to one full chunk
        (stored + chunks[1], seal),  # extended by a valid chunk
        (stored, other),  # another export's salt and keys
    ):
        assert sealing.plain_size(len(changed)) is not None
        target = io.BytesIO()
        with zipfile.ZipFile(target, "w") as physical:
            physical.writestr(path, changed)
        reader = sealing.SealedReader(zipfile.ZipFile(target), owner)
        with pytest.raises(ValueError, match="does not authenticate"):
            reader.read(path)
    assert sealing.SealedReader(zipfile.ZipFile(buffer), seal).read(path) == data
    # A stored size that no plaintext produces is refused before decryption.
    assert sealing.plain_size(step + 1) is None
    assert sealing.plain_size(sealing.TAG_BYTES - 1) is None


def test_key_material_is_not_rendered() -> None:
    vector = _SUITES[0]
    seal = _seal(vector)
    rendered = repr(seal)
    for credential in (vector["data_key"], vector["object_name_key"]):
        assert credential not in rendered
        assert repr(bytes.fromhex(credential)) not in rendered


@pytest.mark.parametrize("envelope", [True, False])
def test_sealed_members_must_be_stored(tmp_path: Path, envelope: bool) -> None:
    vector = Path("spec/vectors/exports/sealed-run-export-1.awere-run")
    copy = tmp_path / "copy"
    with zipfile.ZipFile(vector) as source, zipfile.ZipFile(copy, "w") as archive:
        for name in source.namelist():
            archive.writestr(
                source.getinfo(name),
                source.read(name),
                compress_type=zipfile.ZIP_DEFLATED
                if (name == sealing.ENVELOPE_PATH) == envelope
                else zipfile.ZIP_STORED,
            )
    with (
        zipfile.ZipFile(copy) as archive,
        pytest.raises(ValueError, match="compressed"),
    ):
        sealing.read_envelope(
            archive, archive.NameToInfo, "awere.run-export", 1, _error
        )
    from awere.export.identify import export_format
    from awere.export.run_export import RunExportError

    with pytest.raises(RunExportError, match="compressed"):
        export_format(copy)
