"""The master key of encrypted run exports, as the public API takes it: 64 hex digits."""

from __future__ import annotations

import re

from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.values.keys import ExportKey, LocalKeyBindings

_KEY_TEXT = re.compile(r"[0-9a-fA-F]{64}\Z")
KEY_SLOT = "export-key"


def export_key(key: str | None) -> ExportKey | None:
    """The key given as 64 hexadecimal digits, or None for no key.

    Raises:
        Refused: `key_invalid`, the key is not 64 hexadecimal digits.
    """
    if key is None:
        return None
    if not isinstance(key, str) or _KEY_TEXT.fullmatch(key) is None:
        raise Refused(
            Refusal(
                "key_invalid",
                "use of a run export key",
                "a key is a 256-bit value written as 64 hexadecimal digits",
                "give the key as 64 hexadecimal digits (on the command line, `--key ENV`"
                " reads them from the environment variable ENV)",
                RefusalClass.ENGINEERING,
            )
        )
    return ExportKey(KEY_SLOT, LocalKeyBindings({KEY_SLOT: lambda: key}))
