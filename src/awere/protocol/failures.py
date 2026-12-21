"""Failure records (spec S5 5.12)."""

from __future__ import annotations

from awere.base.generated import host_protocol_1 as wire
from awere.base.protocol.errors import ProtocolViolation

HOST_CLASSES = frozenset({"component_error", "protocol_violation"})
"""The classes a host may send, with finder `host` (5.12 item 1). The others are
recorded by the framework or the launcher."""


def check_host_failure(body: wire.FailureBody) -> None:
    """Refuse a failure that a host may not send."""
    if body.finder != "host" or body.class_ not in HOST_CLASSES:
        raise ProtocolViolation(
            "failure_class_invalid",
            "a host reports only finder=host with class component_error or "
            "protocol_violation (5.12)",
        )
