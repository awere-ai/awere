"""The hello restatement of a manifest (spec S5 5.6, S2 2.3 item 2).

Host and framework build the `Declarations` of a component from its manifest with
this one function, so an honest host always matches the manifest that the lock
records. The wire carries `lookahead` in ticks of the run's timebase R, which the
bootstrap file states (S5 5.2.2), so the hello states it exactly as the lock does.
"""

from __future__ import annotations

from typing import cast

from awere.base.duration import to_ticks
from awere.base.generated import host_protocol_1 as wire
from awere.base.lock.defaults import resolve_retry
from awere.base.lock.manifest import Manifest


def declarations_from_manifest(manifest: Manifest, timebase: int) -> wire.Declarations:
    """The declarations that a host restates in `hello` for `manifest`, with the
    lookahead in ticks at the run's `timebase` (rounded up, S4 4.2)."""
    return wire.Declarations(
        category=cast(wire.Category, manifest.category),
        driving=cast(wire.Driving, manifest.driving),
        # The wire spells `declared` as `model` (host protocol 1.x); a 1.x host says so.
        duration_source=cast(
            wire.DurationSource,
            "model"
            if manifest.duration_source == "declared"
            else manifest.duration_source,
        ),
        lookahead=to_ticks(manifest.lookahead, timebase).ticks,
        ports=tuple(
            wire.PortDeclaration(
                direction=cast(wire.PortDirection, port.direction),
                name=port.name,
                role=cast(wire.PortRole, port.role),
                schema=wire.SchemaReference(
                    id=port.schema.id, version=str(port.schema.version)
                ),
            )
            for port in manifest.ports
        ),
        deterministic=manifest.deterministic,
        retry=_retry(manifest),
        snapshot=manifest.snapshot,
    )


def _retry(manifest: Manifest) -> wire.Retry:
    return cast(
        wire.Retry,
        resolve_retry(
            deterministic=manifest.deterministic,
            declared=manifest.retry,
            requested=None,
        ),
    )
