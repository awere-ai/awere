"""Verification of an owned-object closure (S7 7.11.5).

Closure is by role (`awere.storage.record_roles`): the roles of a record name its
documents and objects, and an owned document's roles name further objects. No
stored object declares edges of its own any more: an object's pages are the
object store's internal layer, which `ObjectStore.verify` checks. This module
verifies the objects that the roles found, reusing what this process already
verified while each object's files are unchanged.
"""

from __future__ import annotations

from awere.values.common import CitedObjectReference
from awere.values.errors import ObjectIntegrityError
from awere.values.storage import ObjectStore, VerificationMemo, VerifiedObject

MAX_CLOSURE_OBJECTS = 1_000_000
"""Bound of the objects of one closure."""


def reachable_objects(
    objects: ObjectStore,
    roots: tuple[CitedObjectReference, ...],
    *,
    reuse_verified: bool = False,
) -> tuple[CitedObjectReference, ...]:
    """Verify each owned object once; return them without repeats.

    A completed walk is remembered by a store that is a `VerificationMemo` (the local
    object store), with each object's file stamp taken before it was verified. With ``reuse_verified``, an object
    that this store already verified is trusted only while its current stamp
    still equals the recorded one. Routine checkpoint publication uses this so
    that only new or changed content is verified.

    Raises:
        ObjectIntegrityError: an object differs from its digest, two references
            name one digest with different sizes, or the closure is too large.
        ObjectNotFoundError: an object is missing.
    """
    memo = objects if isinstance(objects, VerificationMemo) else None
    result: dict[tuple[str | None, str | None], CitedObjectReference] = {}
    walked: dict[str, VerifiedObject] = {}
    for ref in roots:
        identity = (ref.digest, ref.media_type)
        if identity in result:
            if result[identity].size != ref.size:
                raise ObjectIntegrityError("dependency sizes conflict")
            continue
        if len(result) >= MAX_CLOSURE_OBJECTS:
            raise ObjectIntegrityError("object closure exceeds its bound")
        recorded = memo.trusted(ref) if memo is not None and reuse_verified else None
        if recorded is None:
            before = memo.closure_stamp(ref) if memo is not None else None
            objects.verify(ref)
            recorded = VerifiedObject(ref, before)
        walked[str(ref.digest)] = recorded
        result[identity] = ref
    if memo is not None:
        memo.remember(walked)
    return tuple(result.values())


__all__ = ["MAX_CLOSURE_OBJECTS", "reachable_objects"]
