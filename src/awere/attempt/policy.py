"""Run-control policy of a 1.0 run: what the controller needs from the lock.

The lock's non-causal settings (S6 6.3-6.4) and each component's declarations
decide failure handling, retries, recording and durability. `policy_from_lock`
reads them from a lock and the instances' manifests. Engineering settings (S6
6.5) are not locked; each attempt journals the ones it used.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field

from awere.base.lock.defaults import DEFAULT_WATCHDOG
from awere.base.lock.manifest import Manifest
from awere.lock.lock import Lock

PRESETS = ("hold", "unattended", "strict")
MAX_RETRIES = 3
"""Retries per call (S10 10.5)."""
HOLD_TIMEOUT = 900.0
"""The `unattended` hold timeout in seconds: 15 minutes (S10 10.4)."""


@dataclass(frozen=True, slots=True)
class InstancePolicy:
    """The failure-relevant declarations of one instance (S2 2.3, S6 6.3.2).

    Attributes:
        retry: `none` or `single_step`, as resolved at planning. The defaults are
            those of an undeclared manifest: not deterministic, so no retry (S2 2.3).
        deterministic: whether the component's behaviour is a function of its
            configuration, state, inputs and timers.
        snapshot: whether it supports capture and restore.
        category: `causal` (planning refuses evaluators in a run).
        unmediated: a lock grant of direct egress (S9). The reference
            implementation does not issue this grant.
        watchdog: wall-clock limits in seconds per call type; None is unbounded.
        component: the (object digest, manifest digest) of the lock.
        config: the instance's locked configuration.
        fidelity: the recording fidelity of each output port (S7 7.6.2).
    """

    retry: str = "none"
    deterministic: bool = False
    snapshot: bool = False
    category: str = "causal"
    unmediated: bool = False
    watchdog: Mapping[str, float | None] = field(
        default_factory=lambda: {
            k: None if v is None else float(v) for k, v in DEFAULT_WATCHDOG.items()
        }
    )
    component: tuple[str, str] = ("", "")
    config: object = None
    fidelity: Mapping[str, str] = field(default_factory=dict)

    def limit(self, call: str) -> float | None:
        return self.watchdog.get(call)


@dataclass(frozen=True, slots=True)
class RunPolicy:
    """The run-level settings that run control applies (S6B B.2 Run level, S10).

    `reality_bound` is a real-time run with a real component: it cannot hold
    (S10 10.4 item 1). That combination arrives with 0.6; the branch is kept.
    """

    instances: Mapping[str, InstancePolicy]
    groups: Mapping[str, InstancePolicy] = field(default_factory=dict)
    failure_preset: str = "hold"
    recording: str = "full"
    durability: str = "consistent_prefix"
    hold_timeout: float = HOLD_TIMEOUT
    reality_bound: bool = False

    def __post_init__(self) -> None:
        if self.failure_preset not in PRESETS:
            raise ValueError(f"unknown failure preset {self.failure_preset!r}")
        if self.recording not in ("full", "digest"):
            raise ValueError(f"unknown recording level {self.recording!r}")

    def of(self, name: str, group: str | None = None) -> InstancePolicy:
        """The policy of an instance, or of a dynamic instance through its group."""
        if name in self.instances:
            return self.instances[name]
        if group is not None and group in self.groups:
            return self.groups[group]
        raise KeyError(name)

    @property
    def full(self) -> bool:
        return self.recording == "full"

    def recording_document(self) -> dict[str, object]:
        return {
            "messages": self.recording,
            "fidelity": {
                name: dict(sorted(policy.fidelity.items()))
                for name, policy in sorted(self.instances.items())
                if policy.fidelity
            },
        }


def _seconds(value: int | None) -> float | None:
    return None if value is None else float(value)


def _instance(
    manifest: Manifest,
    *,
    deterministic: bool,
    retry: str,
    watchdog: Mapping[str, int | None],
    component: tuple[str, str],
    config: object,
    category: str,
) -> InstancePolicy:
    return InstancePolicy(
        retry=retry,
        deterministic=deterministic,
        snapshot=manifest.snapshot,
        category=category,
        watchdog={key: _seconds(value) for key, value in watchdog.items()},
        component=component,
        config=config,
    )


def policy_from_lock(lock: Lock, manifests: Mapping[str, Manifest]) -> RunPolicy:
    """The run-control policy of a lock; `manifests` by manifest digest.

    The retry default of S2 2.3 was resolved at planning. Whether a component is
    `deterministic`, which decides catch-up and retry (S10 10.5, 10.6), is read from
    the lock (S6B B.2).
    """
    instances: dict[str, InstancePolicy] = {}
    for name, instance in lock.instances.items():
        manifest = manifests[instance.component.manifest]
        instances[name] = _instance(
            manifest,
            deterministic=_deterministic(instance.deterministic, manifest),
            retry=instance.retry,
            watchdog=instance.watchdog,
            component=(instance.component.package_digest, instance.component.manifest),
            config=instance.config,
            category=instance.category,
        )
    groups: dict[str, InstancePolicy] = {}
    for group in lock.dynamic_instances:
        manifest = manifests[group.component.manifest]
        deterministic = _deterministic(group.deterministic, manifest)
        groups[group.id] = _instance(
            manifest,
            deterministic=deterministic,
            retry=group.retry,
            watchdog=group.watchdog,
            component=(
                group.component.package_digest,
                group.component.manifest,
            ),
            config=None,
            category=manifest.category,
        )
    return RunPolicy(
        instances=instances,
        groups=groups,
        failure_preset=lock.failure_preset,
        recording=lock.recording_messages,
        durability=lock.durability,
        reality_bound=lock.clock != "logical"
        and any(i.driving == "real" for i in lock.instances.values()),
    )


def _deterministic(recorded: bool | None, manifest: Manifest) -> bool:
    """The lock's `deterministic`, or the manifest's for a lock that lacks it."""
    return manifest.deterministic if recorded is None else recorded


def backoff(base: float, k: int) -> float:
    """The doubling backoff before the k-th retry (S10 10.5): base, 2 base, 4 base."""
    return base * 2 ** (k - 1)
