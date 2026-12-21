"""Route keys and canonical authority hosts (S9 9.6.2)."""

import ipaddress
import re

_LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?")
_PRIVATE = tuple(
    ipaddress.ip_network(space)
    for space in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
)


def canonical_host(key: str) -> str:
    return key.lower().rstrip(".")


def valid_name(host: str) -> bool:
    """Check a canonical host name, excluding address literals."""
    labels = host.split(".")
    return (
        len(host) <= 253
        and not labels[-1].isdigit()
        and all(map(_LABEL.fullmatch, labels))
    )


def route_host_problem(key: str, private: bool) -> str | None:
    try:
        address = ipaddress.ip_address(key)
    except ValueError:
        if private:
            return "private is set on a name, and only an address is private"
        if key != "*" and not valid_name(canonical_host(key)):
            return "invalid route host name"
        return None
    if str(address) != key or "%" in key:
        return "the address is not in canonical unscoped text"
    if not private:
        return "an address route is one private address, with private: true"
    if key == "fd00:ec2::254" or not any(address in space for space in _PRIVATE):
        return "the address lies outside RFC 1918 space and fc00::/7, or is a metadata address"
    return None
