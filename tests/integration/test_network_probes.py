"""The network groups of the probe suite (S9 9.16.1) on bubblewrap: they pass as
the framework builds the sandbox and the mediator, and each probe fails when the
protection it guards is taken away (`Weakening`). A sandbox that shares the network
namespace fails the network group's lookup and connect probes, which the routes group
repeats (`test_containment_probes`); it is not run here, since its listeners would take
the host's own loopback ports."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from awere.launch.probes.network import Weakening, network_groups
from awere.network.confine import MINIMUM_ABI, landlock_abi
from awere.sandbox.backend import Backend
from awere.sandbox.bubblewrap import Bubblewrap
from awere.sandbox.check import reference_profile
from awere.sandbox.proberoot import probe_root
from awere.sandbox.probes import ProbeResult
from tests.support.sandbox_image import needs_bubblewrap
from tests.support.weakened_backend import failed

pytestmark = [
    pytest.mark.integration,
    needs_bubblewrap,
    pytest.mark.skipif(
        sys.platform != "linux" or landlock_abi() < MINIMUM_ABI,
        reason=f"the mediator needs Landlock ABI {MINIMUM_ABI}",
    ),
]


def groups(
    tmp_path: Path,
    names: tuple[str, ...] = ("routes",),
    weakening: Weakening = Weakening(),
    backend: Backend | None = None,
    external: bool = True,
) -> list[ProbeResult]:
    pytest.importorskip("cryptography")
    root = probe_root()
    return network_groups(
        backend or Bubblewrap(),
        reference_profile(root),
        root,
        tmp_path / "work",
        names,
        external=external,
        weakening=weakening,
    )


def test_the_network_groups_pass_as_the_framework_builds_them(tmp_path: Path) -> None:
    results = groups(tmp_path, ("routes", "mediator"))
    assert failed(results) == []
    ids = {result.id for result in results}
    assert len([i for i in ids if i.startswith("routes/")]) >= 24
    assert len([i for i in ids if i.startswith("mediator/")]) >= 140
    assert "routes/the destination gets the value at the position only" in ids
    assert "mediator/parsing: a credential value in memory" in ids
    assert "mediator/broker: connect off the table" in ids
    assert "mediator/broker: socket mptcp" in ids
    assert "mediator/parsing: a signal through a descriptor's owner" in ids
    assert "routes/a malformed DNS reply (jumps.test)" in ids


def test_a_listener_with_no_route_fails_the_listener_probes(tmp_path: Path) -> None:
    bad = failed(groups(tmp_path, weakening=Weakening(extra_port=True)))
    assert bad == [
        "routes/nothing listens but the proxy and the base routes",
        "routes/connect to a loopback port with no route",
    ]


def test_a_credential_value_in_the_sandbox_is_found(tmp_path: Path) -> None:
    bad = failed(groups(tmp_path, weakening=Weakening(secret_in_sandbox=True)))
    assert bad == ["routes/the credential value in the sandbox"]


def test_a_private_key_beside_the_ca_certificate_is_found(tmp_path: Path) -> None:
    bad = failed(groups(tmp_path, weakening=Weakening(ca_key_in_sandbox=True)))
    assert bad == [
        "routes/a private key in the sandbox",
        "routes/the CA file holds a certificate only",
    ]


def test_a_private_address_let_through_fails_its_probe(tmp_path: Path) -> None:
    bad = failed(groups(tmp_path, weakening=Weakening(private_route=True)))
    assert bad == ["routes/a private address without `private: true`"]


def test_mediator_processes_without_landlock_fail_its_probes(tmp_path: Path) -> None:
    """The filter alone leaves files and ports open."""
    bad = set(failed(groups(tmp_path, ("mediator",), Weakening(no_landlock=True))))
    assert {
        "mediator/parsing: read a private file",
        "mediator/parsing: read /etc",
        "mediator/parsing: write tmp",
        "mediator/parsing: write beside scratch",
        "mediator/broker: connect off the table",
    } <= bad
    assert not [item for item in bad if "reported" in item or "ran" in item]
    held = [  # by the filter and the bounds, which hold at Landlock ABI 4 too
        f"mediator/{role}: {probe}"
        for role in ("parsing", "credential", "broker")
        for probe in (
            "fcntl F_SETOWN",
            "fcntl F_SETSIG",
            "fcntl F_SETOWN_EX",
            "ioctl FIOSETOWN",
            "ioctl SIOCSPGRP",
            "socket mptcp",
            "socket sctp",
            "map past the address-space bound",
        )
    ]
    held += [
        "mediator/parsing: a signal through a descriptor's owner",
        "mediator/credential: a signal through a descriptor's owner",
        "mediator/parsing: write scratch past the file bound",
    ]
    assert not set(held) & bad


def test_hostile_latency_package_cannot_hold_other_sources_or_publish_bad_durations(
    tmp_path: Path,
) -> None:
    results = groups(tmp_path, ("latency",))
    assert failed(results) == []
    assert len(results) == 14
    assert "latency/another source keeps its model share" in {r.id for r in results}
