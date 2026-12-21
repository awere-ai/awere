"""Numbers and names fixed by the host protocol chapter (spec S5)."""

from __future__ import annotations

MAJOR = 1
"""The protocol major version."""

SUPPORTED_MINOR_MAX = 0
"""The newest minor version of the schema that this implementation holds."""

PROTOCOL_ID = "awere.host-protocol"
"""The schema id of the host protocol (`spec/schema/awere/schemas/host-protocol-1.0.json`)."""
PROTOCOL_VERSION = f"{MAJOR}.{SUPPORTED_MINOR_MAX}"
"""The newest protocol version this implementation speaks, `major.minor`."""

PRE_WELCOME_FRAME_LIMIT = 1 << 20
"""Largest frame before `welcome` (5.3 item 3): 1 MiB."""

FRAME_LIMIT_FLOOR = 1 << 20
CHUNK_SIZE_FLOOR = 64 << 10
EVIDENCE_WINDOW_FLOOR = 1
"""Floors of the negotiated limits (5.6): frame 1 MiB, chunk 64 KiB, window 1."""

CHUNK_HEADER_SIZE = 1 + 32 + 8
"""Kind byte, raw digest and offset in front of the bytes of a chunk frame (5.3, 5.10.3)."""

DEFAULT_TRANSFER_PROGRESS_SECONDS = 300.0
"""The lock's default transfer-progress limit (5.10.2 item 6)."""

MAX_OBJECT_BYTES = 512 << 30
"""The largest object (S5 5.10.1): 64 index nodes of 1,024 pages of 8 MiB in the store."""

FRAMEWORK_SENDER = "awere"
"""The reserved `from` of inputs that the framework originates (5.7.2)."""

# Named features (5.6.1) -------------------------------------------------------------

FEATURE_SHARED_OBJECT_STORE = "shared_object_store"
"""Reserved for the shared-object file handoff in notes/DEFERRED.md, S5."""
FEATURE_WAKE_ON = "wake_on"
FEATURE_MEASURED = "measured"
FEATURE_REAL_COMPONENT = "real_component"
FEATURE_DIRECTED_DELIVERY = "directed_delivery"
"""An output may name one receiver (5.7.2)."""

KNOWN_FEATURES = frozenset(
    {
        FEATURE_SHARED_OBJECT_STORE,
        FEATURE_WAKE_ON,
        FEATURE_MEASURED,
        FEATURE_REAL_COMPONENT,
        FEATURE_DIRECTED_DELIVERY,
    }
)
FRAMEWORK_FEATURES = frozenset(
    {
        FEATURE_WAKE_ON,
        FEATURE_MEASURED,
        FEATURE_REAL_COMPONENT,
        FEATURE_DIRECTED_DELIVERY,
    }
)
"""The features that this framework implementation offers."""

FEATURE_MINOR: dict[str, int] = {}
"""The features of a later minor version, which a lower one cannot negotiate (5.6.1)."""

CALL_KINDS = frozenset({"initialize", "restore", "advance", "capture", "close"})
"""The lifecycle calls: at most one in flight per instance (5.8 item 1)."""
