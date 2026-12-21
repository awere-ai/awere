"""The broker's name resolution (spec S9 9.6.8 step 9, 9.7.5): pure code, a DNS query
and the addresses of its answer, and which addresses the broker may connect to.

The broker asks the machine's resolvers, which `awere` reads from `/etc/resolv.conf`
before the mediator starts, over TCP with a random identifier, for `A` and then `AAAA`.
An answer counts only if its identifier, flags and question match; its addresses are
those of the name's records, following a CNAME chain inside the answer. A truncated or
failed answer, or one with no address, resolves nothing, and so does a reply out of
bounds, so that a hostile zone's reply costs the broker little: a name over 255 bytes,
a compression pointer that does not point before the part of the name it ends, more than
16 pointers in a name, or more than `MAX_RECORDS` answers.

**Refused addresses.** Only a globally reachable unicast address is connected to: no
private, loopback, link-local (the metadata address 169.254.169.254 among them),
shared, documentation, multicast, reserved or unspecified address, `fd00:ec2::254` as
part of `fc00::/7`, and none of them inside an IPv4-mapped, NAT64 or 6to4 address. A
`private` route connects to its one address, which must lie in RFC 1918 space or
`fc00::/7` (`private_address`).
"""

from __future__ import annotations

import ipaddress
import struct
from collections.abc import Iterable

A, AAAA, CNAME = 1, 28, 5
_HEADER = struct.Struct(">HHHHHH")
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_SIX_TO_FOUR = ipaddress.IPv6Network("2002::/16")
_RFC1918 = tuple(
    ipaddress.IPv4Network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)
_UNIQUE_LOCAL = ipaddress.IPv6Network("fc00::/7")
MAX_CHAIN = 8
MAX_NAME = 255
"""The bytes of a name on the wire (RFC 1035 2.3.4)."""
MAX_JUMPS = 16
MAX_RECORDS = 64
"""Answers in one reply."""


class Unanswered(ValueError):
    """A DNS answer that resolves nothing."""


def _name(host: str) -> bytes:
    out = bytearray()
    for label in host.rstrip(".").split("."):
        raw = label.encode("ascii")
        if not 0 < len(raw) < 64:
            raise ValueError(f"{host!r} is no DNS name")
        out += bytes([len(raw)]) + raw
    return bytes(out + b"\0")


def query(identifier: int, host: str, kind: int) -> bytes:
    """A recursive query for `host`'s records of `kind`."""
    return (
        _HEADER.pack(identifier, 0x0100, 1, 0, 0, 0)
        + _name(host)
        + struct.pack(">HH", kind, 1)
    )


def _read_name(data: bytes, at: int) -> tuple[str, int]:
    """The name at `at` and the offset after it. Each pointer leads before the start of
    the part it ends, so that the offsets read only go back and no name loops."""
    labels: list[str] = []
    end = None
    jumps = 0
    size = 1
    part = at
    while True:
        if at >= len(data):
            raise Unanswered("a name runs past the message")
        length = data[at]
        if length & 0xC0 == 0xC0:
            if at + 1 >= len(data) or jumps >= MAX_JUMPS:
                raise Unanswered("a bad compression pointer")
            if end is None:
                end = at + 2
            target = ((length & 0x3F) << 8) | data[at + 1]
            if target >= part:
                raise Unanswered("a compression pointer that does not lead back")
            at = part = target
            jumps += 1
            continue
        if length & 0xC0:
            raise Unanswered("an invalid length byte")
        if length == 0:
            return ".".join(labels).lower(), end if end is not None else at + 1
        size += 1 + length
        if size > MAX_NAME:
            raise Unanswered("a name longer than 255 bytes")
        label = data[at + 1 : at + 1 + length]
        if len(label) != length:
            raise Unanswered("a name part runs past the message")
        labels.append(label.decode("latin-1"))
        at += 1 + length


def answer(data: bytes, identifier: int, host: str, kind: int) -> list[str]:
    """The addresses of `kind` that answer `host` in `data`.

    Raises:
        Unanswered: the message is not the answer to this query, or holds no address.
    """
    if len(data) < _HEADER.size:
        raise Unanswered("too short")
    number, flags, questions, answers, _, _ = _HEADER.unpack_from(data)
    if number != identifier or not flags & 0x8000 or flags & 0x7800:
        raise Unanswered("not the answer to this query")
    if flags & 0x0200:
        raise Unanswered("truncated")
    if flags & 0x000F:
        raise Unanswered(f"rcode {flags & 0x000F}")
    if questions != 1:
        raise Unanswered("one question is expected")
    if answers > MAX_RECORDS:
        raise Unanswered("too many answers")
    asked, at = _read_name(data, _HEADER.size)
    if asked != host.rstrip(".").lower() or data[at : at + 4] != struct.pack(
        ">HH", kind, 1
    ):
        raise Unanswered("the question differs")
    at += 4
    records: list[tuple[str, int, bytes]] = []
    for _ in range(answers):
        owner, at = _read_name(data, at)
        if at + 10 > len(data):
            raise Unanswered("a record runs past the message")
        rtype, rclass, _, length = struct.unpack_from(">HHIH", data, at)
        at += 10
        rdata_at = at
        rdata = data[at : at + length]
        if len(rdata) != length:
            raise Unanswered("a record runs past the message")
        at += length
        if rclass != 1:
            continue
        if rtype == CNAME:
            target, _ = _read_name(data, rdata_at)
            records.append((owner, CNAME, target.encode()))
        else:
            records.append((owner, rtype, rdata))
    name = asked
    for _ in range(MAX_CHAIN):
        found = [
            r[2]
            for r in records
            if r[0] == name and r[1] == kind and len(r[2]) == (4 if kind == A else 16)
        ]
        if found:
            return [str(ipaddress.ip_address(raw)) for raw in found]
        alias = [r[2].decode() for r in records if r[0] == name and r[1] == CNAME]
        if not alias:
            break
        name = alias[0]
    raise Unanswered("no address")


def _embedded(address: ipaddress.IPv6Address) -> ipaddress.IPv4Address | None:
    if address.ipv4_mapped is not None:
        return address.ipv4_mapped
    if address in _NAT64:
        return ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if address.sixtofour is not None:
        return address.sixtofour
    return None


def public(text: str) -> bool:
    """Whether the broker may connect to the address `text` that a name resolved to."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address):
        inner = _embedded(address)
        if inner is not None:
            return public(str(inner))
    return (
        address.is_global
        and not address.is_multicast
        and not address.is_reserved
        and not address.is_link_local
        and not address.is_loopback
        and not address.is_private
    )


def private(text: str) -> bool:
    """Whether `text` is an address a `private` route may hold: RFC 1918 or
    `fc00::/7`, and not `fd00:ec2::254`."""
    try:
        address = ipaddress.ip_address(text)
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv4Address):
        return any(address in network for network in _RFC1918)
    return address in _UNIQUE_LOCAL and address != ipaddress.IPv6Address(
        "fd00:ec2::254"
    )


def resolvers(text: str) -> list[str]:
    """The `nameserver` addresses of a `resolv.conf`, in order."""
    found: list[str] = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) >= 2 and parts[0] == "nameserver":
            try:
                found.append(str(ipaddress.ip_address(parts[1].split("%")[0])))
            except ValueError:
                continue
    return found


def first_public(addresses: Iterable[str]) -> str | None:
    for item in addresses:
        if public(item):
            return item
    return None
