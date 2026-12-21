"""Change sets of restore and derive (S10 10.8, S6 6.4, S7 7.11.6).

| Type | Restore | Derive |
|---|---|---|
| `rebind` | strict: a new version of the same component with unchanged ports, schemas and scheduling declarations | any component the caller planned as compatible |
| `set_config` | refused | allowed |
| `replace_pending` | refused | checked by S4 4.11.3 |
| `inject` | refused | checked by S4 4.11.3; injected from `awere` |
| non-causal settings (S6 6.4) | allowed | allowed |

A derive can pass `set_config` to the component's `restore()`. Every refusal carries stopped/why/fix and its class (S10 10.12). A change set is
recorded in its canonical form (`change_document`): in the origin of a derived
run, and in the attempt record of a restore.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from fractions import Fraction
from typing import cast

from awere.attempt.change_values import (
    CHANGE_SET_FORMAT as CHANGE_SET_FORMAT,
)
from awere.attempt.change_values import (
    CHANGE_SET_VERSION as CHANGE_SET_VERSION,
)
from awere.attempt.change_values import (
    Change as Change,
)
from awere.attempt.change_values import (
    Inject as Inject,
)
from awere.attempt.change_values import (
    Rebind as Rebind,
)
from awere.attempt.change_values import (
    ReplacePending as ReplacePending,
)
from awere.attempt.change_values import (
    SetConfig as SetConfig,
)
from awere.attempt.change_values import (
    Settings as Settings,
)
from awere.attempt.fold import Fold
from awere.attempt.policy import PRESETS, RunPolicy
from awere.base.canonical import JsonValue
from awere.base.duration import format_duration, to_ticks
from awere.base.lock.defaults import WATCHDOG_CALLS, resolve_retry
from awere.base.lock.manifest import Manifest
from awere.base.lock.reading import DeclarationError
from awere.base.lock.selectors import ComponentName, NameIndex
from awere.base.refusal import Notice, Refusal, RefusalClass, Refused
from awere.lock.lock import Lock
from awere.lock.planning import PlanResult, lock_spec, plan
from awere.lock.resolver import (
    CURRENT_SUPPORT,
    FrameworkSupport,
    ResolutionError,
    Resolver,
)
from awere.lock.runspec import ComponentRef, DurationSourceSpec
from awere.lock.runspec import RunSpec as PlanSpec
from awere.schedule.changes import check_injection, place
from awere.schedule.model import ScheduleSpec
from awere.schedule.safetime import sample
from awere.schedule.state import Status


def resolve_rebind_name(ref: ComponentName, index: NameIndex, instance: str) -> str:
    """Resolve an authored rebind before applying compatibility checks."""
    _, digest = index.resolve_component(ref, f"rebind of {instance}")
    return digest


def change_document(changes: Sequence[Change]) -> list[dict[str, JsonValue]]:
    """The canonical list of typed changes in order (S10 10.8.1), as a run records it in the
    `change_set` of its origin and attempt records."""
    return [change.document() for change in changes]


class ChangeError(ValueError):
    """A state change is inadmissible, without presentation or storage effects."""

    def __init__(self, code: str, what: str, earliest: int | None = None) -> None:
        super().__init__(f"{code}: {what}")
        self.code = code
        self.what = what
        self.earliest = earliest


def change_state(
    spec: ScheduleSpec,
    state: Mapping[str, object],
    changes: Sequence[Mapping[str, object]],
    timebase: int,
) -> dict[str, object]:
    """Apply a recorded, defaulted change set, in order (S7 7.11.6).

    Times are seconds rounded up to ticks. Values have already been checked
    against their port schemas. No author code, schema pool or store is needed.
    The source state is never mutated; changes without placement keep it exact.
    """
    return placed_changes(spec, state, changes, timebase)[0]


def placed_changes(
    spec: ScheduleSpec,
    state: Mapping[str, object],
    changes: Sequence[Mapping[str, object]],
    timebase: int,
    check: Callable[[str, str, str, object], object] | None = None,
) -> tuple[dict[str, object], list[dict[str, object]]]:
    """`change_state` and the change documents as a run records them: an `inject`
    without `at` gets the time it was placed at, so that the recorded change set
    states every placement (S7B 7B.7) and a reader repeats it without safe time."""
    recorded = [dict(change) for change in changes]
    if not any(c.get("kind") in {"inject", "replace_pending"} for c in changes):
        return dict(state), recorded
    scratch = Fold.from_state(spec, state, keep=False)
    for change in recorded:
        kind = change["kind"]
        if kind not in {"inject", "replace_pending"}:
            continue
        what = (
            f"injection into {change['instance']}"
            if kind == "inject"
            else f"replace_pending of {change['input']}"
        )
        at = change.get("at")
        time = None if at is None else to_ticks(Fraction(cast(str, at)), timebase).ticks
        if kind == "inject":
            instance = cast(str, change["instance"])
            port = cast(str, change["port"])
            cut = scratch.scheduler.cut_state()
            if instance not in cut.tau:
                raise ChangeError("instance_unknown", instance)
            if scratch.scheduler.status(instance) not in (
                Status.LIVE,
                Status.INITIALIZING,
            ):
                # Ended or removed, also while it still owns parked outputs.
                raise ChangeError("instance_not_live", what)
            if time is None:
                first = check_injection(cut, instance, cut.tau[instance].t_ticks)
                time = (
                    first.earliest_time
                    if not first.admissible
                    else cut.tau[instance].t_ticks
                )
                if time is None:
                    raise ChangeError("change_before_tau", what)
                change["at"] = format_duration(Fraction(time, timebase))
        else:
            found = scratch.scheduler.pending_input(cast(str, change["input"]))
            if found is None:
                raise ChangeError("input_unknown", what)
            instance, port, effective = found
            cut = scratch.scheduler.cut_state()
        position = None
        if time is not None:
            position = place(cut, time)
            effective = sample(cut.view.nodes[instance].sampled, position)
        if spec.end_time is not None and effective.t_ticks >= spec.end_time:
            raise ChangeError("change_after_end", what)
        if check is not None and "value" in change:
            change["value"] = check(what, instance, port, change["value"])
        if kind == "inject":
            assert time is not None and position is not None
            outcome = scratch.inject(instance, port, position, change["value"])
            what = f"{what} at {format_duration(Fraction(time, timebase))} s"
        else:
            outcome = scratch.replace_pending(
                cast(str, change["input"]),
                position=position,
                value=change.get("value"),
                replace_value="value" in change,
            )
        if not outcome.admissible:
            raise ChangeError("change_before_tau", what, outcome.earliest_time)
    return scratch.state(), recorded


def _ports(manifest: Manifest) -> list[tuple[str, str, str, str]]:
    return sorted(
        (p.name, p.direction, f"{p.schema.id}@{p.schema.version}", p.role)
        for p in manifest.ports
    )


def strict_rebind_differences(previous: Manifest, manifest: Manifest) -> list[str]:
    """What a restore rebind may not change (S10 10.8 item 3).

    The 1.0 manifest has no component name; "the same component" is read as the
    same entry. Ports with their schemas, the configuration schema and every
    scheduling declaration must be unchanged.
    """
    found: list[str] = []
    if previous.entry != manifest.entry:
        found.append("entry (another component)")
    if _ports(previous) != _ports(manifest):
        found.append("ports or their schemas")
    if previous.config_schema != manifest.config_schema:
        found.append("configuration schema")
    for name in ("category", "driving", "duration_source", "lookahead"):
        if getattr(previous, name) != getattr(manifest, name):
            found.append(name)
    return found


def _not_on_restore(change: Change, what: str) -> Refusal:
    return Refusal(
        "restore_change_refused",
        f"{what} in a restore",
        "a restore continues the same run, so it may change only non-causal settings "
        "and rebind to a fixed version of the same component (S6 6.4)",
        "derive a new run with this change",
        RefusalClass.VALIDITY,
    )


def _settings_refusals(settings: Settings, lock: Lock) -> list[Refusal]:
    refusals: list[Refusal] = []
    if settings.failure_preset is not None and settings.failure_preset not in PRESETS:
        refusals.append(
            Refusal(
                "setting_unknown",
                f"failure preset {settings.failure_preset!r}",
                "it is not a preset",
                "use hold, unattended or strict",
                RefusalClass.ENGINEERING,
            )
        )
    if settings.recording not in (None, "full", "digest"):
        refusals.append(
            Refusal(
                "setting_unknown",
                f"recording {settings.recording!r}",
                "it is not a recording level",
                "use full or digest",
                RefusalClass.ENGINEERING,
            )
        )
    if settings.durability not in (None, "consistent_prefix", "strict"):
        refusals.append(
            Refusal(
                "setting_unknown",
                f"durability {settings.durability!r}",
                "it is not a durability mode",
                "use consistent-prefix or strict",
                RefusalClass.ENGINEERING,
            )
        )
    for name, value in settings.retry.items():
        if name not in lock.instances or value != "none":
            refusals.append(
                Refusal(
                    "retry_setting_invalid",
                    f"retry {value!r} for {name}",
                    "a retry declaration may only be lowered to none outside planning",
                    "set retry to none, or plan a new lock",
                    RefusalClass.VALIDITY,
                )
            )
    for name in settings.watchdog:
        if name not in lock.instances:
            refusals.append(
                Refusal(
                    "instance_unknown",
                    f"setting for {name}",
                    "the lock has no such instance",
                    "name an instance of the lock",
                    RefusalClass.ENGINEERING,
                )
            )
    timeout = settings.hold_timeout
    if timeout is not None and (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(timeout)
        or timeout <= 0
    ):
        refusals.append(
            _unknown_setting(
                f"hold_timeout {timeout!r}", "a positive number of seconds"
            )
        )
    for name, limits in settings.watchdog.items():
        if not isinstance(limits, Mapping):
            refusals.append(
                _unknown_setting(
                    f"watchdog of {name}: {limits!r}",
                    "a map from call type to seconds",
                )
            )
            continue
        for call, seconds in limits.items():
            if call not in WATCHDOG_CALLS:
                refusals.append(
                    _unknown_setting(
                        f"watchdog {call!r} of {name}",
                        "one of " + ", ".join(WATCHDOG_CALLS),
                    )
                )
            elif seconds is not None and (
                isinstance(seconds, bool) or not isinstance(seconds, int) or seconds < 1
            ):
                refusals.append(
                    _unknown_setting(
                        f"watchdog {call} of {name}: {seconds!r}",
                        "a whole number of seconds, at least 1, or null (unbounded)",
                    )
                )
    return refusals


def _unknown_setting(stopped: str, wanted: str) -> Refusal:
    return Refusal(
        "setting_unknown",
        stopped,
        "it is not a value of this setting",
        f"use {wanted}",
        RefusalClass.ENGINEERING,
    )


def check_restore(changes: Sequence[Change], lock: Lock) -> list[Refusal]:
    """Refusals of a restore change set: only strict rebinds and settings."""
    refusals: list[Refusal] = []
    for change in changes:
        match change:
            case Rebind():
                refusals.extend(_rebind_refusals(change, lock, strict=True))
            case Settings():
                refusals.extend(_settings_refusals(change, lock))
            case SetConfig():
                refusals.append(
                    _not_on_restore(change, f"set_config of {change.instance}")
                )
            case Inject():
                refusals.append(
                    _not_on_restore(change, f"injection into {change.instance}")
                )
            case ReplacePending():
                refusals.append(
                    _not_on_restore(change, f"replace_pending of {change.input_id}")
                )
    return refusals


def _unsafe_rebind(instance: str) -> Refusal:
    return Refusal(
        "rebind_scheduling_incompatible",
        f"rebind of {instance} in a derive",
        "the checkpoint can rely on the previous lookahead, scheduling model and port schemas",
        "preserve the existing ports, driving and duration model and at least the locked lookahead, or start a fresh run",
        RefusalClass.VALIDITY,
    )


def _rebind_refusals(change: Rebind, lock: Lock, *, strict: bool) -> list[Refusal]:
    if change.instance not in lock.instances:
        return [
            Refusal(
                "instance_unknown",
                f"rebind of {change.instance}",
                "the lock has no such instance",
                "name an instance of the lock",
                RefusalClass.ENGINEERING,
            )
        ]
    if not strict:
        old, new = change.previous, change.manifest
        if (
            math.ceil(new.lookahead * lock.timebase)
            < lock.instances[change.instance].lookahead.ticks
            or old.driving != new.driving
            or old.duration_kind != new.duration_kind
            or not set(_ports(old)).issubset(_ports(new))
        ):
            return [_unsafe_rebind(change.instance)]
        return []
    differences = strict_rebind_differences(change.previous, change.manifest)
    if not differences:
        return []
    return [
        Refusal(
            "rebind_not_strict",
            f"rebind of {change.instance} in a restore",
            "a restore may rebind only to a new version of the same component with "
            "unchanged ports, schemas and scheduling declarations; this one changes "
            + ", ".join(differences),
            "derive a new run with this rebind",
            RefusalClass.VALIDITY,
        )
    ]


def check_derive(changes: Sequence[Change], lock: Lock) -> list[Refusal]:
    """Refusals of a derive change set that do not need the checkpoint state.

    Injections and `replace_pending` are checked against the state by the
    derivation (S4 4.11.3).
    """
    refusals: list[Refusal] = []
    for change in changes:
        match change:
            case Rebind():
                refusals.extend(_rebind_refusals(change, lock, strict=False))
            case Settings():
                refusals.extend(_settings_refusals(change, lock))
            case SetConfig() if change.instance not in lock.instances:
                refusals.append(
                    Refusal(
                        "instance_unknown",
                        f"set_config of {change.instance}",
                        "the lock has no such instance",
                        "name an instance of the lock",
                        RefusalClass.ENGINEERING,
                    )
                )
            case _:
                pass
    return refusals


def _previous(lock: Lock, name: str, resolver: Resolver) -> Manifest:
    package_digest = lock.instances[name].component.package_digest
    resolved = resolver.component(ComponentRef(digest=package_digest))
    return Manifest.from_document(cast(JsonValue, resolved.manifest))


def changed_spec(lock: Lock, changes: Sequence[Change], resolver: Resolver) -> PlanSpec:
    """The run spec of `lock` (`lock_spec`) with the lock-level changes applied:
    rebinds, configurations and the settings that the lock holds.

    A rebound instance takes the new manifest's retry default unless the lock
    overrode it (S6 6.3.2), and keeps its concurrency limit.

    Raises:
        ResolutionError: a component of `lock` is not found by `resolver`.
    """
    spec = lock_spec(lock)
    components = dict(spec.components)
    instances = dict(spec.instances)
    options = spec.options
    for change in changes:
        match change:
            case Rebind():
                name = change.instance
                locked = lock.instances[name]
                previous = _previous(lock, name, resolver)
                default = resolve_retry(
                    deterministic=previous.deterministic,
                    declared=previous.retry,
                    requested=None,
                )
                components[change.package_digest] = ComponentRef(
                    digest=change.package_digest
                )
                current = instances[name]
                limit = locked.concurrency_limit
                instances[name] = replace(
                    current,
                    component=change.package_digest,
                    retry=None if locked.retry == default else current.retry,
                    duration_source=None
                    if limit is None
                    else DurationSourceSpec(locked.duration_source, limit),
                )
            case SetConfig():
                instances[change.instance] = replace(
                    instances[change.instance], config=change.config
                )
            case Settings():
                if change.failure_preset is not None:
                    options = replace(options, failure_preset=change.failure_preset)
                if change.recording is not None:
                    options = replace(options, recording_messages=change.recording)
                if change.durability is not None:
                    options = replace(options, durability=change.durability)
                for name, limits in change.watchdog.items():
                    instances[name] = replace(
                        instances[name],
                        watchdog={**instances[name].watchdog, **limits},
                    )
                for name, value in change.retry.items():
                    instances[name] = replace(instances[name], retry=value)
            case _:
                pass
    used = {i.component for i in instances.values()} | {
        p.component for p in spec.dynamic_instances
    }
    return replace(
        spec,
        components={k: v for k, v in components.items() if k in used},
        instances=instances,
        options=options,
    )


def replan(
    lock: Lock,
    changes: Sequence[Change],
    resolver: Resolver,
    support: FrameworkSupport = CURRENT_SUPPORT,
) -> tuple[Lock, tuple[Notice, ...]]:
    """The lock that a change set makes of `lock`, planned with every check of
    S6 6.6, and the planning notices (S10 10.8).

    The timebase and the same-instant seed are the lock's, so the checkpoint's
    state keeps its meaning. A restore or derive runs exactly this lock.

    Raises:
        Refused: planning refused the changed lock (for example a configuration
            that does not conform to its schema, or a rebind to a component
            whose protocol or credential needs do not fit).
    """
    planned = replan_result(lock, changes, resolver, support)
    assert planned.lock is not None
    return planned.lock, planned.notices


def replan_result(
    lock: Lock,
    changes: Sequence[Change],
    resolver: Resolver,
    support: FrameworkSupport = CURRENT_SUPPORT,
) -> PlanResult:
    """Replan a lock and retain the information shown in its plan report."""
    try:
        spec = changed_spec(lock, changes, resolver)
    except ResolutionError as error:
        raise Refused(
            Refusal(
                "component_not_found",
                "use of the run's components",
                str(error),
                "import these exact package versions into the experiment's "
                "component pool: `awere install PACKAGE -e DIR`",
                RefusalClass.ENGINEERING,
            )
        ) from None
    planned = plan(spec, resolver, support=support)
    if planned.lock is None:
        raise Refused(*(_into_set(r, changes) for r in planned.refusals))
    _same_schemas(lock, planned.lock)
    try:
        if Lock.from_document(planned.lock.to_document()) != planned.lock:
            raise DeclarationError("", "the lock does not read back as written")
    except DeclarationError as error:
        raise Refused(
            Refusal(
                "lock_invalid",
                "the lock of the changed run",
                f"it is not a valid lock: {error}",
                "correct the change set",
                RefusalClass.VALIDITY,
            )
        ) from None
    return planned


def _into_set(refusal: Refusal, changes: Sequence[Change]) -> Refusal:
    """A refusal of a configuration at a member that a `set` gave, pointed into that
    `set` (`/changes/INDEX/set/...`, the last change that set the member)."""
    if refusal.code != "config_invalid":
        return refusal
    for index in reversed(range(len(changes))):
        change = changes[index]
        if not isinstance(change, SetConfig):
            continue
        prefix = f"config of instance {change.instance} at "
        if not refusal.stopped.startswith(prefix):
            continue
        if change.set is None:
            return refusal
        member = refusal.stopped.removeprefix(prefix).rstrip("/")
        first = member.split("/")[1] if member else None
        if first is None or first.replace("~1", "/").replace("~0", "~") in change.set:
            pointer = f"/changes/{index}/set{member}"
            return replace(
                refusal,
                stopped=f"set_config of {change.instance} at {pointer}",
                pointer=pointer,
            )
    return refusal


def _same_schemas(base: Lock, planned: Lock) -> None:
    """Restore, derive and rerun resolve each schema of the base lock to the document
    with the base lock's digest (S6 6.2 item 7): the pool they plan from may hold
    another document under the same `(id, version)`."""
    for key in sorted(set(base.schemas) & set(planned.schemas)):
        if base.schemas[key] != planned.schemas[key]:
            fix = (
                "install the release the run was planned with; a changed"
                " document needs a new version. A built-in schema is the document this"
                " release publishes. To continue a run with a different built-in schema,"
                " use the build that planned it"
            )
            raise Refused(
                Refusal(
                    "schema_conflict",
                    f"the schema {key} of the run's lock",
                    f"{key} resolves to {planned.schemas[key]}, and the lock of the run"
                    f" records {base.schemas[key]}",
                    fix,
                    RefusalClass.VALIDITY,
                )
            )


def policy_settings(policy: RunPolicy, changes: Sequence[Change]) -> RunPolicy:
    """The policy with the settings that are not in the lock: `hold_timeout`."""
    for change in changes:
        if isinstance(change, Settings) and change.hold_timeout is not None:
            policy = replace(policy, hold_timeout=change.hold_timeout)
    return policy
