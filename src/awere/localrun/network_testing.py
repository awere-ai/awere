"""Invocation-only network overrides for the check's live runs (S11 11.3)."""

from __future__ import annotations

import ipaddress
import ssl
from collections.abc import Mapping
from pathlib import Path

from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.localrun.network import NetworkTesting
from awere.network.table import PROXY_PORT


def _unusable(why: str) -> Refused:
    return Refused(
        Refusal(
            "conformance_unusable",
            "the check's network test options",
            why,
            "use --pin ROUTE=ADDRESS:PORT on a live route of a run-spec scenario,"
            " with a loopback address and an unused port; --test-ca names a PEM"
            " certificate file",
            RefusalClass.ENGINEERING,
        )
    )


def prepare_network(
    pins: Mapping[str, tuple[str, int]], test_ca: Path | None
) -> NetworkTesting:
    """Read the CA once, validating it before starting any hosts."""
    trust = None
    if test_ca is not None:
        try:
            trust = test_ca.read_text(encoding="utf-8")
            context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
            context.load_verify_locations(cadata=trust)
            if context.cert_store_stats()["x509"] == 0:
                raise ValueError("no certificate")
        except (OSError, UnicodeError, ValueError) as error:
            raise _unusable(f"--test-ca {test_ca} cannot be used: {error}") from None
    return NetworkTesting(dict(pins), trust)


def check_pins(network: Mapping[str, object], testing: NetworkTesting) -> None:
    """Check against the planned routes without changing the spec or lock."""
    routes = network.get("routes", {})
    assert isinstance(routes, Mapping)
    reserved = {PROXY_PORT}
    for route in routes.values():
        assert isinstance(route, Mapping)
        base = route.get("base")
        if isinstance(base, Mapping):
            reserved.add(base["port"])
    for key, (address, port) in testing.addresses.items():
        route = routes.get(key)
        if key == "*" or not isinstance(route, Mapping):
            raise _unusable(
                f"--pin {key}: name a route of the check's run, other than *"
            )
        if route.get("target") != "real":
            raise _unusable(
                f"--pin {key}: the route cannot go live; use a run-spec scenario"
                " with a live route"
            )
        try:
            parsed = ipaddress.ip_address(address)
        except ValueError:
            raise _unusable(f"--pin {key}: {address} is no loopback address") from None
        if (
            not parsed.is_loopback
            or "%" in address
            or (
                isinstance(parsed, ipaddress.IPv6Address)
                and parsed.ipv4_mapped is not None
            )
        ):
            raise _unusable(f"--pin {key}: {address} is no loopback address")
        if type(port) is not int or not 1 <= port <= 65535:
            raise _unusable(f"--pin {key}: the port must be from 1 to 65535")
        if port in reserved:
            raise _unusable(
                f"--pin {key}: port {port} is the proxy or a route's base port"
            )
