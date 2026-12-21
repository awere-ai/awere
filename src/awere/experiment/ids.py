"""Run ids, which AWERE mints (S7 7.3.2).

A run id is `<UTC time YYYYMMDDTHHMMSS>-<8 lowercase Crockford base32 characters>`,
optionally followed by `-<name>`, where the name is 1 to 64 characters of
`[a-z0-9._-]`, starting with `[a-z0-9]`; for example
`20261023T220658-k3v9q2m7-baseline`. The time comes first, so an experiment's `.awere/runs/` lists in creation order; the random part (40 bits)
keeps ids distinct across users in practice; the name is for reading only. The id is
the run directory's name and cannot be chosen or renamed.
"""

from __future__ import annotations

import re
import secrets
from datetime import UTC, datetime

from awere.base.run_ids import RUN_ID_PATTERN as RUN_ID_PATTERN
from awere.base.run_ids import is_run_id as is_run_id

CROCKFORD = "0123456789abcdefghjkmnpqrstvwxyz"
"""Crockford's base32 alphabet, lowercase (no i, l, o or u)."""
NAME_LIMIT = 64
NAME_PATTERN = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


class RunIdError(ValueError):
    """A run id or run name is malformed."""


def check_name(name: str) -> str:
    """`name` if it is a valid run name.

    Raises:
        RunIdError: it is empty, longer than 64 characters, or has a character
            outside `[a-z0-9._-]`, or does not start with `[a-z0-9]`.
    """
    if NAME_PATTERN.fullmatch(name) is None:
        raise RunIdError(
            f"{name!r} is not a run name: use 1 to {NAME_LIMIT} characters of "
            "a-z, 0-9, '.', '_' and '-', starting with a-z or 0-9"
        )
    return name


def check_run_id(text: str) -> str:
    """`text` if it is a run id.

    Raises:
        RunIdError: it does not have the form of a minted run id.
    """
    if not is_run_id(text):
        raise RunIdError(
            f"{text!r} is not a run id: AWERE mints ids of the form "
            "YYYYMMDDTHHMMSS-<8 base32 characters>[-name]"
        )
    return text


def mint_run_id(name: str | None = None, *, now: datetime | None = None) -> str:
    """A new run id, with the optional run `name` appended.

    Raises:
        RunIdError: `name` is not a valid run name.
    """
    if name is not None:
        check_name(name)
    moment = (now or datetime.now(UTC)).astimezone(UTC)
    random = "".join(secrets.choice(CROCKFORD) for _ in range(8))
    minted = f"{moment:%Y%m%dT%H%M%S}-{random}"
    return minted if name is None else f"{minted}-{name}"
