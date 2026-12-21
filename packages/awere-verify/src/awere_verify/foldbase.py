"""What the parts of the fold share: the refusal, the record-type sets of S7B 7B.1 and
7B.4, and pure helpers for positions (S4 4.1, 4.4.1), same-instant order (S4 4.7.2)
and state digests (S7B 7B.5 rule 3)."""

import copy
import hashlib

from . import canonical
from .interfaces import Document, Position

CONSEQUENCES = {"run.dropped", "run.dynamic_instance", "run.pending_end", "run.ended"}


CONTROL = {
    "run.recording_selected",
    "run.checkpoint_published",
    "run.failed",
    "run.retried",
    "run.caught_up",
    "run.network",
    "run.evidence",
    "run.held",
    "run.hold_expired",
    "run.paused",
    "run.resumed",
    "run.attempt_ended",
    "run.host_started",
    "run.outputs_captured",
}


# Causal and consequence types are decoded strictly before they are applied (S7B 7B.1).
DECODED = {
    "run." + t
    for t in "initialized called committed rejected violation instance_initialized "
    "framework_event stopped".split()
}


END_ORDER = (
    "end",
    "max_messages",
    "component_max_messages",
    "max_microsteps_per_instant",
    "end_time",
)


ENDING = {"quiescence", "end_time", "all_ended"}


TRACE_KINDS = ("outputs", "inputs", "drops", "component_ends", "dynamic_instances")


class Refused(Exception):
    """A record that does not match the fold (S7 7.8.2 item 3); ``check`` is the check
    id it fails.
    """

    def __init__(self, message: str, check: str = "fold") -> None:
        super().__init__(message)
        self.check = check


def lb(position: Position, floor: int) -> Position:
    """S4 4.4.1 item 4."""
    return [position[0], position[1] + 1] if floor == position[0] else [floor, 0]


def pmin(*positions: Position | None) -> Position | None:
    """The least of positions; None stands for infinity."""
    positions = [position for position in positions if position is not None]
    return min(positions) if positions else None


def base(execution: str) -> str:
    """The base execution id, without `/retry-k` (S7B 7B.1)."""
    return execution.split("/retry-")[0]


def state_digest(state: Document, full: bool = True) -> str:
    """S7B 7B.5 rule 3: under digest recording the values of pending, held, parked and
    feed are digests.
    """
    if full:
        return canonical.digest(state)
    recorded = copy.deepcopy(state)
    messages = list(recorded["feed"])
    for component in recorded["components"].values():
        for list_name in ("pending", "held", "parked"):
            messages += component.get(list_name, [])
    for message in messages:
        if "value" in message:
            message["value_digest"] = canonical.digest(message.pop("value"))
    return canonical.digest(recorded)


def shuffle_key(seed: int, receiver: str, position: Position, sender: str) -> bytes:
    """The key k_s of S4 4.7.2 item 3."""
    return hashlib.sha256(
        canonical.encode([seed, receiver, position[0], position[1], sender])
    ).digest()


def order_senders(
    order: Document, receiver: str, pos: Position, senders: list[str]
) -> list[str]:
    """S4 4.7.2 item 3: the batch order of the senders of one tie group."""
    first = (
        [sender for sender in order.get("senders", []) if sender in senders]
        if order["kind"] == "priority"
        else []
    )
    rest = sorted(set(senders) - set(first))
    return first + sorted(
        rest, key=lambda sender: shuffle_key(order["seed"], receiver, pos, sender)
    )


def pmax(a: Position | None, b: Position | None) -> Position | None:
    """The greater of two positions; None is absent."""
    return b if a is None else a if b is None else max(a, b)


def wake_text(w: Document | None) -> str:
    """The `wake_on` text of a scheduling Cut (S7B 7B.3 Cut)."""
    if w is None:
        return None
    return "timers" if w["kind"] == "timers" else "replies:" + ",".join(w["ids"])


def split_position(position):
    """Split the consumed prefix and the later served indices."""
    return (
        (position, set()) if type(position) is int else (position[0], set(position[1:]))
    )
