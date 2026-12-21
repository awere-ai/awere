"""Trust identities cover loaded certificates, including eagerly loaded directories."""

from __future__ import annotations

import ssl
from pathlib import Path

import pytest

from awere.attempt.records import ATTEMPT_STARTED, Record, written_version
from awere.base.canonical import canonical_bytes, sha256_text
from awere.localrun.network import framework_verify
from awere.network import upstream
from awere.storage.record_roles import require_version
from tests.support.network_servers import Authority


@pytest.fixture
def roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> tuple[str, str]:
    paths = ssl.get_default_verify_paths()
    missing = str(tmp_path / "missing")
    monkeypatch.setattr(
        ssl,
        "get_default_verify_paths",
        lambda: paths._replace(
            cafile=missing,
            openssl_cafile=missing,
            capath=missing,
            openssl_capath=missing,
        ),
    )
    monkeypatch.setattr(upstream, "SYSTEM_BUNDLES", ())
    monkeypatch.setattr(upstream, "SYSTEM_CAPATHS", ())
    return Authority(tmp_path).pem, Authority(tmp_path).pem


def test_identity_is_sorted_distinct_der_digests(roots: tuple[str, str]) -> None:
    first, second = roots
    context = upstream.tls_context(first + second + first)
    digest, snapshot = upstream.trust_snapshot(context)
    expected = sorted(
        sha256_text(ssl.PEM_cert_to_DER_cert(pem)) for pem in (first, second)
    )
    assert digest == sha256_text(canonical_bytes(expected))
    assert upstream.trust_snapshot(upstream.tls_context(second + first))[0] == digest
    assert upstream.trust_snapshot(upstream.tls_context(first))[0] != digest
    assert upstream.trust_snapshot(upstream.tls_context(roots=snapshot)) == (
        digest,
        snapshot,
    )
    assert context.verify_mode is ssl.CERT_REQUIRED and context.check_hostname


def test_invoker_file_directory_and_test_roots_are_loaded_once(
    roots: tuple[str, str], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    first, second = roots
    bundle = tmp_path / "bundle.pem"
    bundle.write_text(first)
    directory = tmp_path / "hashed"
    directory.mkdir()
    (directory / "1234abcd.0").write_text(second)
    (directory / "1234abcd.1").write_text(second)  # duplicate
    (directory / "deadbeef.0").write_text("not a certificate")
    (directory / "ignored.pem").write_text(Authority(tmp_path).pem)
    monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
    monkeypatch.setenv("SSL_CERT_DIR", str(directory))
    context = upstream.tls_context(first, framework_verify())
    digest, snapshot = upstream.trust_snapshot(context)
    assert len(context.get_ca_certs()) == 2
    assert upstream.trust_roots(framework_verify(), first) == 2
    assert digest == upstream.trust_snapshot(upstream.tls_context(first + second))[0]
    # Both confined processes use this snapshot, even if the invoker's files move.
    bundle.unlink()
    (directory / "1234abcd.0").unlink()
    monkeypatch.setattr(
        upstream, "load_trust", lambda *a, **kw: pytest.fail("reloaded")
    )
    for _ in range(2):
        assert (
            upstream.trust_snapshot(upstream.tls_context(roots=snapshot))[0] == digest
        )


def test_empty_and_unreadable_directory_files_add_no_roots(
    roots: tuple[str, str], tmp_path: Path
) -> None:
    (tmp_path / "1234abcd.0").symlink_to(tmp_path / "absent")
    context = upstream.tls_context(verify=(None, str(tmp_path)))
    assert upstream.trust_snapshot(context) == (sha256_text(canonical_bytes([])), "")
    assert upstream.trust_snapshot(upstream.tls_context(roots=""))[1] == ""


def test_attempt_start_uses_one_version_with_and_without_trust_identity() -> None:
    for network in (None, {"route": "proxy"}):
        record = Record(ATTEMPT_STARTED, {"containment": {"network": network}})
        assert written_version(record) == 1
    record = Record(
        ATTEMPT_STARTED,
        {
            "containment": {
                "network": {"route": "proxy", "upstream_trust": "sha256:" + "a" * 64}
            }
        },
    )
    assert written_version(record) == 1
    require_version(ATTEMPT_STARTED, 1)
    with pytest.raises(ValueError, match="version 2"):
        require_version(ATTEMPT_STARTED, 2)
    with pytest.raises(ValueError, match="version 0"):
        require_version(ATTEMPT_STARTED, 0)
    with pytest.raises(ValueError, match="version 4"):
        require_version(ATTEMPT_STARTED, 4)
