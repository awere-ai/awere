"""Check sealed export vectors and reading a sealed run with its key."""

import json
import os

import pytest
from conftest import EXPORTS, VECTORS

from awere_verify import report, sealed
from awere_verify.cli import main
from awere_verify.container import Unreadable

pytest.importorskip("cryptography")
SEALED = json.loads((VECTORS / "sealed-export-1.json").read_text())
FIXTURE = EXPORTS / "sealed-run-export-1.awere-run"


@pytest.mark.parametrize(
    "suite", SEALED["suites"], ids=[s["suite"] for s in SEALED["suites"]]
)
def test_sealed_construction(suite):
    master, salt, dk = (
        bytes.fromhex(suite[k]) for k in ("master_key", "salt", "data_key")
    )
    assert (
        sealed.key_id(master) == suite["key_id"]
        and sealed.unwrap(master, suite["option"]) == dk
    )
    kwk = sealed.hkdf(
        master, salt, b"awere-seal/1 key-wrap " + suite["suite"].encode(), 32
    )
    assert kwk.hex() == suite["key_wrapping_key"]
    assert (
        sealed.hkdf(dk, salt, b"awere-seal/1 object-name", 32).hex()
        == suite["object_name_key"]
    )
    for o in suite["objects"]:
        assert sealed.object_name(dk, salt, o["path"]) == o["stored_name"]
    for m in suite["members"]:
        key = sealed.hkdf(dk, salt, b"awere-seal/1 member\x00" + m["path"].encode(), 32)
        assert key.hex() == m["member_key"]
        assert (b"awere-seal/1 chunk\x00" + salt + m["path"].encode()).hex() == m[
            "associated_data"
        ]
        plain = (
            bytes.fromhex(m["plaintext"])
            if "plaintext" in m
            else bytes(i % 251 for i in range(m["plaintext_pattern_length"]))
        )
        parts = [
            plain[i : i + sealed.CHUNK] for i in range(0, len(plain), sealed.CHUNK)
        ] or [b""]
        nonces = [
            i.to_bytes(11, "big") + (b"\x01" if i == len(parts) - 1 else b"\x00")
            for i in range(len(parts))
        ]
        stored = b"".join(
            sealed._cipher(suite["suite"], key).encrypt(
                n, p, bytes.fromhex(m["associated_data"])
            )
            for n, p in zip(nonces, parts)
        )
        if "sealed" in m:
            assert stored.hex() == m["sealed"]
        else:
            assert (
                len(stored) == m["sealed_size"]
                and sealed.canonical.digest_bytes(stored) == m["sealed_sha256"]
            )
            ends = [sum(len(p) + 16 for p in parts[: i + 1]) for i in range(len(parts))]
            chunks = [
                {"nonce": n.hex(), "tag": stored[e - 16 : e].hex()}
                for n, e in zip(nonces, ends)
            ]
            assert chunks == m["chunks"]
        assert sealed.open_member(suite["suite"], dk, salt, m["path"], stored) == plain
        assert sealed.plaintext_size(len(stored)) == len(plain)


def test_hkdf_rfc5869():
    for h in SEALED["hkdf"]:
        okm = sealed.hkdf(
            *(bytes.fromhex(h[k]) for k in ("ikm", "salt", "info")), h["length"]
        )
        assert okm.hex() == h["okm"]


def test_the_sealed_fixture_reads_with_its_key():
    rep = report.verify(FIXTURE, key=bytes.fromhex("5e" * 32))
    got = {x["id"]: x["status"] for x in rep["checks"]}
    assert (
        all(got[k] == "pass" for k in ("container", "chain", "objects"))
        and rep["input"]["kind"] == "sealed-run-export"
    )
    assert rep["input"]["key_id"] == "115c9323368a3f3df2d2e313e8315598"
    plain = report.verify(EXPORTS / "run-export-1.awere-run")
    assert rep["trajectory_digest"] == plain["trajectory_digest"]


@pytest.mark.parametrize("key", [None, bytes(32)], ids=["no-key", "another-key"])
def test_the_sealed_fixture_needs_its_key(key):
    with pytest.raises(Unreadable):
        report.verify(FIXTURE, key=key)


def test_the_cli_reads_the_key_from_the_environment(monkeypatch, capsys):
    monkeypatch.setitem(os.environ, "AWERE_TEST_KEY", "5e" * 32)
    assert main([str(FIXTURE), "--key", "AWERE_TEST_KEY", "--json"]) == 0
    assert (
        json.loads(capsys.readouterr().out)["input"]["key_id"]
        == "115c9323368a3f3df2d2e313e8315598"
    )
    assert main([str(FIXTURE), "--key", "AWERE_UNSET_KEY"]) == 2
