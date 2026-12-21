"""Size limits that several layers share."""

from contextvars import ContextVar

EXPORT_STRUCTURAL_LIMIT = 64 * 1024 * 1024
"""The S7A 7A.1 bound in bytes on a decoded root or structural JSONL line."""

DEFAULT_MAX_BYTES = 8 << 30
"""Default decoded-byte allowance for a package or export load."""

max_decoded_bytes = ContextVar("max_decoded_bytes", default=DEFAULT_MAX_BYTES)
"""The CLI invocation's size allowance, inherited by its launch tasks."""

SIZE_FIX = "raise the limit with `--max-size BYTES` for trusted input"


def size_limit_reason(what: str, limit: int) -> str:
    return f"{what} exceed {limit} bytes"
