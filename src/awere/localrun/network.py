"""The network of a local attempt (spec S9 9.6.3): the route table made from the lock,
the mediator holding the values of the identities the routes name, and the attempt's
`NetworkAttempt`, on every path to an attempt.

`NetworkTesting` pins route keys to where the broker connects instead of resolving,
and names certificates that upstream TLS trusts besides the machine's store. A run spec can
also pin a route to loopback (`pin`); these test addresses override such pins. The framework's
tests and `component check` set them (`awere.network.table`).
"""

from __future__ import annotations

import os
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import cast

from awere.attempt.hosts import Launch
from awere.attempt.netrecovery import cited_object_from_ref
from awere.attempt.recordings import RecordingObjects, recordings
from awere.base.lock.manifest import Manifest
from awere.base.refusal import Refusal, RefusalClass, Refused
from awere.directories.sources import DataPool
from awere.lock.lock import Lock
from awere.network.attempt import BODY_MEDIA_TYPE, NetworkAttempt, Serving
from awere.network.mediator import Mediator
from awere.network.policy import RequestScrub, substitution_check
from awere.network.replay import (
    NO_IGNORE,
    Body,
    Entry,
    Occurrences,
    entries,
    per_execution,
)
from awere.network.table import RouteTable, from_lock
from awere.network.upstream import Verify, trust_roots
from awere.schedule.model import DurationSource, ScheduleSpec
from awere.values.storage import ObjectStore


@dataclass(frozen=True)
class NetworkTesting:
    addresses: Mapping[str, tuple[str, int]] = field(default_factory=dict)
    trust: str | None = None


def _needs(
    network: Sequence[str],
    credentials: Mapping[str, str],
    manifest: Manifest | None,
    bindings: Mapping[str, str],
) -> dict[str, tuple[object, Sequence[str]]]:
    """By route key, the position of the need on a name that its own route reaches and
    the identity granted to it (S9 9.8)."""
    found: dict[str, tuple[object, Sequence[str]]] = {}
    if manifest is None:
        return found
    for declared in manifest.network:
        key = bindings.get(declared.name) if declared.bound else declared.name
        if key is None or key not in network or key == "*":
            continue
        for credential in declared.credentials:
            identity = credentials.get(cast(str, credential["name"]))
            if identity is not None:
                if key not in found:
                    found[key] = (credential["position"], [])
                identities = cast(list[str], found[key][1])
                if identity not in identities:
                    identities.append(identity)
    return found


def route_table(
    lock: Lock,
    manifests: Mapping[str, Manifest],
    addresses: Mapping[str, tuple[str, int]] | None = None,
    packages: Mapping[str, Sequence[int]] | None = None,
    models: Mapping[str, tuple[str, tuple[int, str, Mapping[str, object]] | None]]
    | None = None,
) -> RouteTable | None:
    """The route table of `lock`, None when no instance or group lists a route.
    `packages` are the declared ports of each selected network package; a package
    that lists routes is a source of its own (S9 9.6.9 item 3)."""
    uses = [
        (
            name,
            instance.network,
            instance.credentials,
            instance.component.manifest,
            instance.network_bindings,
        )
        for name, instance in sorted(lock.instances.items())
    ] + [
        (
            group.id,
            group.network,
            group.credentials,
            group.component.manifest,
            group.network_bindings,
        )
        for group in lock.dynamic_instances
    ]
    grants = {name: list(network) for name, network, _, _, _ in uses if network}
    selected = lock.network.get("packages", {})
    assert isinstance(selected, Mapping)
    for key, selection in sorted(selected.items()):
        listed = cast(Mapping[str, object], selection).get("network", [])
        if listed:
            grants[str(key)] = list(cast(list[str], listed))
    if not grants:
        return None
    return from_lock(
        lock.network,
        grants,
        addresses,
        identities={
            identifier: identity.to_document()
            for identifier, identity in lock.credential_identities.items()
        },
        needs={
            name: _needs(network, credentials, manifests.get(digest), bindings)
            for name, network, credentials, digest, bindings in uses
            if network
        },
        packages=packages,
        models=models,
    )


def table_values(table: RouteTable, values: Mapping[str, str]) -> dict[str, str]:
    """The values that only the credential process holds: those of the identities
    the routes name, credentials and substitutions alike."""
    named = {i for route in table.routes for i in route.identities}
    for route in table.routes:
        named.update(rule.value for rule in route.substitutions if rule.value)
        named.update(rule.key for rule in route.substitutions if rule.key)
    return {key: value for key, value in values.items() if key in named}


def key_checks(table: RouteTable, values: Mapping[str, str]) -> dict[str, str]:
    """The check value of each substitution key that the routes name and the
    invocation supplied (S9 9.8)."""
    named = {rule.key for route in table.routes for rule in route.substitutions}
    return {
        key: substitution_check(values[key])
        for key in sorted(named)
        if key and key in values
    }


def framework_verify() -> Verify:
    """The explicit upstream trust the framework resolves from its own environment,
    for the processes that run with a cleared one: `SSL_CERT_FILE` (a bundle) and
    `SSL_CERT_DIR` (a hashed directory), S9 9.6.8."""
    return (os.environ.get("SSL_CERT_FILE"), os.environ.get("SSL_CERT_DIR"))


def check_upstream_trust(table: RouteTable, trust: str | None, verify: Verify) -> None:
    """Refuse at planning when a route terminates upstream TLS yet no trust root
    resolves (`network_trust_empty`): a standalone Python whose default paths name a
    missing file would fail every HTTPS route with a 502 at runtime instead (S9 9.6.8).

    Raises:
        Refused: `network_trust_empty`.
    """
    if table.terminates() and trust_roots(verify, trust) == 0:
        raise Refused(
            Refusal(
                "network_trust_empty",
                "the upstream trust of a TLS-terminated route",
                "no certificate authority resolves from the machine's trust store,"
                " so every HTTPS upstream would fail its verification",
                "install the system CA certificates, or set SSL_CERT_FILE to a CA"
                " bundle (and SSL_CERT_DIR to a hashed CA directory)",
                RefusalClass.ENGINEERING,
            )
        )


def network_attempt(
    lock: Lock,
    manifests: Mapping[str, Manifest],
    spec: ScheduleSpec,
    values: Mapping[str, str],
    testing: NetworkTesting | None = None,
    scratch: Path | None = None,
    recording_objects: Mapping[str, RecordingObjects] | None = None,
    packages: Mapping[str, Sequence[int]] | None = None,
    models: Mapping[str, tuple[str, tuple[int, str, Mapping[str, object]] | None]]
    | None = None,
    check_trust: bool = True,
) -> NetworkAttempt | None:
    """The network of an attempt of `lock`, None without routes. `values` are the
    credential values the invocation resolved; `scratch` is the directory of the run's
    attempts, where the mediator keeps its certificate scratch. `check_trust` refuses at planning
    when a TLS-terminated upstream route resolves no trust root; a pure replay that
    never goes live (`served_again`) leaves it off."""
    testing = testing or NetworkTesting()
    table = route_table(lock, manifests, testing.addresses, packages, models)
    if table is None:
        return None
    verify = framework_verify()
    if check_trust:
        check_upstream_trust(table, testing.trust, verify)
    measured = frozenset(
        d.name for d in spec.instances if d.duration is DurationSource.MEASURED
    ) | frozenset(
        g.id
        for g in spec.dynamic_instances
        if g.instance.duration is DurationSource.MEASURED
    )
    request_scrubs = {}
    uses = {**lock.instances, **{group.id: group for group in lock.dynamic_instances}}
    for name, use in uses.items():
        if not use.network:
            continue
        plaintext = {
            identity: values[identity]
            for identity in use.credentials.values()
            if identity in values
            and lock.credential_identities[identity].use == "insecure_plaintext"
        }
        if plaintext:
            request_scrubs[name] = RequestScrub(plaintext)
    return NetworkAttempt(
        table,
        lock.timebase,
        Mediator(
            table,
            table_values(table, values),
            without_landlock=all(
                use.isolation == "debug"
                for use in [*lock.instances.values(), *lock.dynamic_instances]
                if use.network
            ),
            trust=testing.trust,
            verify=verify,
            scratch=None if scratch is None else str(scratch),
        ),
        measured=measured,
        recordings=recordings(lock, recording_objects or {}),
        checks=key_checks(table, values),
        request_scrubs=request_scrubs,
    )


@dataclass
class ServedAgain:
    """A run's network served again from that run's own records, as a catch-up serves
    it (S10 10.6 item 1.3): each re-executed call gets the exchanges of the journaled
    execution it repeats, and a request they do not hold is denied and makes the
    re-execution diverge. Nothing goes live. The conformance suite re-executes a
    subject's calls through it (S2 2.13)."""

    network: NetworkAttempt
    exchanges: dict[str, dict[str, list[Entry]]]
    """The entries of each journaled execution, by instance."""
    body: Body

    def serves(self, name: str) -> bool:
        return self.network.serves(name)

    def launch(self, launch: Launch) -> Launch:
        """`launch` with the listeners and CA of its instance's routes."""
        if not self.serves(launch.instance):
            return launch
        return replace(
            launch,
            listeners=self.network.listeners(launch.instance),
            listener_excluded_ports=self.network.pin_ports,
            trust=self.network.ca,
        )

    async def launched(self, name: str, host: object) -> None:
        listeners = getattr(host, "listeners", None)
        if listeners and self.serves(name):
            try:
                await self.network.listen(name, listeners)
            finally:
                for listener in listeners.values():
                    listener.close()

    async def begin(self, name: str, execution: str, journaled: str, t: int) -> None:
        """Open `execution`, served from the exchanges of the `journaled` one."""
        listed = self.exchanges.get(name, {}).get(journaled, [])
        await self.network.begin(
            name, execution, t, Serving("catch_up", Occurrences.of(listed), self.body)
        )

    async def end(self, name: str, execution: str, cause: str) -> str | None:
        """The fence of `execution`: why it diverged from its records, or None."""
        await self.network.end(name, execution, cause)
        fenced = self.network.fenced.pop(execution, None)
        if fenced is not None and fenced.missed:
            return (
                f"{fenced.missed} network request(s) that the records of the journaled"
                " execution do not hold (replay_diverged)"
            )
        return None

    async def shutdown(self) -> None:
        await self.network.shutdown()


async def served_again(
    lock: Lock,
    manifests: Mapping[str, Manifest],
    spec: ScheduleSpec,
    records: Sequence[tuple[str, Mapping[str, object]]],
    objects: ObjectStore,
    values: Mapping[str, str],
    scratch: Path,
    data_pool: Path | DataPool | None,
    packages: Mapping[str, Sequence[int]] | None = None,
    models: Mapping[str, tuple[str, tuple[int, str, Mapping[str, object]] | None]]
    | None = None,
) -> ServedAgain | None:
    """The network of `lock` served from `records`, the `(attempt, run.network
    payload)` records of the run; None for a lock without routes. Started: the caller
    shuts it down."""
    network = network_attempt(
        lock,
        manifests,
        spec,
        values,
        None,
        scratch,
        None,
        packages,
        models,
        check_trust=False,
    )
    if network is None:
        return None

    def body(ref: Mapping[str, object]) -> bytes:
        return objects.get(cited_object_from_ref(ref))

    def put(data: bytes) -> Mapping[str, object]:
        stored = objects.put(data, media_type=BODY_MEDIA_TYPE)
        return {
            "digest": stored.digest,
            "media_type": BODY_MEDIA_TYPE,
            "size": stored.size,
        }

    network.attach(lambda payload, durable: None, put)
    await network.start()
    by_source: dict[str, list[tuple[str, Mapping[str, object]]]] = {}
    for attempt, payload in records:
        by_source.setdefault(str(payload.get("source")), []).append((attempt, payload))
    exchanges = {
        name: per_execution(
            entries(found, body, lambda key: network.ignore.get(key, NO_IGNORE))
        )
        for name, found in by_source.items()
    }
    return ServedAgain(network, exchanges, body)
