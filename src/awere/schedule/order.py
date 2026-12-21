"""Same-instant order within a batch, and deterministic ids (S4 4.7.2, S5 5.7.2).

S4 4.7.2 item 3 defines the sender order within a tie group. Sort senders by SHA-256 over the `awere-json-1` encoding of
``[seed, receiver, t, m, sender]``.
"""

from __future__ import annotations

import hashlib
from collections.abc import Callable, Iterable

from awere.base.canonical import canonical_bytes
from awere.logical_time.position import Position
from awere.schedule.model import Priority, SameInstantOrder, SeededShuffle


def shuffle_key(seed: int, receiver: str, position: Position, sender: str) -> bytes:
    """The sort key k_s of one sender of a tie group (S4 4.7.2 item 3)."""
    encoded = canonical_bytes(
        [seed, receiver, position.t_ticks, position.microstep, sender]
    )
    return hashlib.sha256(encoded).digest()


def shuffled(
    seed: int, receiver: str, position: Position, senders: Iterable[str]
) -> list[str]:
    """The distinct `senders` in seeded-shuffle order."""
    group = sorted(set(senders))
    return sorted(group, key=lambda name: shuffle_key(seed, receiver, position, name))


def sender_order(
    setting: SameInstantOrder, receiver: str, position: Position, senders: Iterable[str]
) -> list[str]:
    """The order of the distinct senders of one tie group under `setting`."""
    present = set(senders)
    match setting:
        case SeededShuffle(seed=seed):
            return shuffled(seed, receiver, position, present)
        case Priority(senders=listed, seed=seed):
            first = [name for name in dict.fromkeys(listed) if name in present]
            rest = shuffled(seed, receiver, position, present - set(first))
            return first + rest


def order_inputs[T](
    items: Iterable[T],
    *,
    setting: SameInstantOrder,
    receiver: str,
    origin: Callable[[T], Position],
    sender: Callable[[T], str],
    emission: Callable[[T], tuple[int, ...]],
) -> list[T]:
    """Order the inputs of one batch (S4 4.7.2).

    Inputs are ordered by original position first. Within one original position
    (a tie group) the senders follow `sender_order`, and each sender's inputs keep
    their emission order.
    """

    def framework_order(item: T) -> tuple[int, ...]:
        # S7B 7B.5 keeps the original tags in checkpoint and journal bytes.
        kind, index = emission(item)
        return (0, 2, 1)[kind], index

    groups: dict[Position, list[T]] = {}
    for item in items:
        groups.setdefault(origin(item), []).append(item)
    result: list[T] = []
    for position in sorted(groups):
        group = groups[position]
        by_sender: dict[str, list[T]] = {}
        for item in group:
            by_sender.setdefault(sender(item), []).append(item)
        for name in sender_order(setting, receiver, position, by_sender):
            key = framework_order if name == "awere" else emission
            result.extend(sorted(by_sender[name], key=key))
    return result


def position_text(position: Position) -> str:
    """``t.m`` with the time in ticks, as used inside ids."""
    return f"{position.t_ticks}.{position.microstep}"


def input_id(
    origin: Position, sender: str, emission: str | int, receiver: str, port: str
) -> str:
    """The deterministic input id (S5 5.7.2).

    It is derived from the output position, the sender, the emission index, the
    receiving instance and port, and never from commit order. The run and attempt
    prefix is added by the runtime.
    """
    return f"in:{position_text(origin)}:{sender}:{emission}:{receiver}:{port}"


def execution_id(component: str, batch: Position) -> str:
    """The execution id of a call with a batch (S5 5.7.2), without the attempt."""
    return f"exec:{component}:{position_text(batch)}"


def eager_execution_id(component: str, tau: Position, number: int) -> str:
    """The execution id of the `number`-th eager call made from `tau`."""
    return f"exec:{component}:eager:{position_text(tau)}:{number}"
