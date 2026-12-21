"""The tag of a run with a host outside a sandbox (S9 9.4.1), and the internal launcher."""

from __future__ import annotations

PROXY_PORT = 18080
"""The proxy's port in every sandbox (S9 9.6.4)."""

DEBUG_MODE_TAG = "developer debug mode — no containment"

PEER_LAUNCHER = "peer"
"""The internal launcher runs conformance stand-ins as tasks of the `awere` process.
A lock may name it. A run spec that names it is refused with `launcher_internal`."""

PEER_LEVEL = "peer"
"""What `containment.instances` records for such an instance: it is outside every sandbox,
as the framework is, and the run is not tagged for it."""
