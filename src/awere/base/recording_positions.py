"""Portable consumption positions of ordered reply lists and caches (S7B 7B.5)."""

type ListPosition = int | list[int]
"""A consumed prefix length, optionally followed by the served indices beyond it."""


def read_position(value: object) -> ListPosition:
    """Read the canonical consumed prefix and any later served indices."""
    if type(value) is int and value >= 0:
        return value
    if (
        isinstance(value, list)
        and len(value) >= 2
        and all(type(index) is int and index >= 0 for index in value)
        and all(a < b for a, b in zip(value, value[1:], strict=False))
    ):
        return list(value)
    raise ValueError("invalid recording position")


def advance_position(value: ListPosition, index: int) -> ListPosition:
    prefix, served = (value, []) if isinstance(value, int) else (value[0], value[1:])
    if index < prefix or index in served:
        raise ValueError("invalid recording selection")
    if index > prefix:
        return [prefix, *sorted([*served, index])]
    prefix += 1
    consumed = set(served)
    while prefix in consumed:
        prefix += 1
    remaining = [index for index in served if index >= prefix]
    return [prefix, *remaining] if remaining else prefix
