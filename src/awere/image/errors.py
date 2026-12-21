"""The refusals of the image store (S9 9.4.9); every one is an
engineering refusal with a stable code."""

from __future__ import annotations

from typing import NoReturn

from awere.base.refusing import refuse

CODES = (
    "image_digest_invalid",
    "image_index_digest",
    "image_digest_mismatch",
    "image_unavailable",
    "image_manifest_invalid",
    "image_unsupported",
    "image_environment_unsupported",
    "image_too_large",
    "image_layer_unsafe",
    "image_layer_malformed",
    "image_not_found",
    "image_source_invalid",
    "image_store_unwritable",
)
"""Every code this package refuses with."""

IMPORT_FIX = "obtain the image as a file (`docker save`, `skopeo copy` to an OCI layout) and run `awere install FILE`"


class ImageUsageError(ValueError):
    """Import options that do not apply to the supplied source."""


def fail(code: str, stopped: str, why: str, fix: str) -> NoReturn:
    """Refuse with `code` (one of `CODES`), stating what stopped, why and the fix."""
    assert code in CODES, code
    refuse(code, stopped, why, fix)
