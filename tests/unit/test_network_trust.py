"""Upstream TLS trust (S9 9.6.8). The mediator can load system bundles, hashed
certificate directories, and explicit trust supplied by the framework when default
paths are unavailable. Planning refuses routes that terminate upstream TLS when
no trust roots resolve. Verification stays strict.
"""

from __future__ import annotations

import ssl
from pathlib import Path

import pytest

from awere.base.refusal import RefusalClass as Class
from awere.base.refusal import Refused
from awere.localrun.network import check_upstream_trust
from awere.network import upstream
from awere.network.table import Route, RouteTable

UBUNTU_BUNDLE = "/etc/ssl/certs/ca-certificates.crt"
HASHED_DIR = "/etc/ssl/certs"
MISSING = "/etc/ssl/cert.pem"
"""The one file python-build-standalone names by default; absent on Ubuntu."""


def _default_points_only_at_missing(monkeypatch: pytest.MonkeyPatch) -> None:
    paths = ssl.get_default_verify_paths()
    monkeypatch.setattr(
        ssl,
        "get_default_verify_paths",
        lambda: paths._replace(
            cafile=MISSING,
            openssl_cafile=MISSING,
            capath=MISSING,
            openssl_capath=MISSING,
        ),
    )


def _https() -> RouteTable:
    return RouteTable((Route(index=0, key="api.test", scheme="https", port=443),))


@pytest.mark.skipif(
    not Path(UBUNTU_BUNDLE).is_file(), reason="no system CA bundle to load"
)
def test_the_context_loads_a_bundle_at_the_ubuntu_path_when_the_default_is_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _default_points_only_at_missing(monkeypatch)
    monkeypatch.setattr(
        upstream, "SYSTEM_CAPATHS", ()
    )  # the bundle file alone resolves
    context = upstream.tls_context()
    assert context.get_ca_certs(), "the Ubuntu bundle file loaded no roots"
    assert context.verify_mode is ssl.CERT_REQUIRED
    assert upstream.trust_roots() > 0


def test_planning_refuses_a_tls_route_when_no_trust_root_resolves(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _default_points_only_at_missing(monkeypatch)
    monkeypatch.setattr(upstream, "SYSTEM_BUNDLES", (str(tmp_path / "absent-bundle"),))
    monkeypatch.setattr(upstream, "SYSTEM_CAPATHS", (str(tmp_path / "absent-dir"),))
    assert upstream.trust_roots() == 0
    with pytest.raises(Refused) as refused:
        check_upstream_trust(_https(), None, (None, None))
    refusal = refused.value.refusals[0]
    assert refusal.code == "network_trust_empty"
    assert refusal.refusal_class is Class.ENGINEERING
    # A plain-only table terminates no upstream TLS, so it needs no trust root.
    plain = RouteTable((Route(index=0, key="p.test", scheme="http", port=80),))
    check_upstream_trust(plain, None, (None, None))


@pytest.mark.skipif(
    not Path(HASHED_DIR).is_dir(), reason="no hashed CA directory to resolve"
)
def test_an_explicit_trust_the_framework_passes_satisfies_the_check(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _default_points_only_at_missing(monkeypatch)
    monkeypatch.setattr(upstream, "SYSTEM_BUNDLES", (str(tmp_path / "absent-bundle"),))
    monkeypatch.setattr(upstream, "SYSTEM_CAPATHS", ())
    with pytest.raises(Refused):  # nothing of the machine's own resolves
        check_upstream_trust(_https(), None, (None, None))
    # SSL_CERT_DIR resolved from the framework's environment to the hashed directory.
    assert upstream.trust_roots((None, HASHED_DIR)) > 0
    check_upstream_trust(_https(), None, (None, HASHED_DIR))
