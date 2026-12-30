"""The commands that prepare and start a run or continuation (S11)."""

from __future__ import annotations

import argparse
import asyncio
import os
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Protocol

import awere.runs as runs
from awere.base.refusal import Notice, Refusal, RefusalClass, Refused
from awere.cli.args import (
    credentials,
    experiment_of,
    key_value,
)
from awere.cli.foreground import foreground, read_commands
from awere.cli.output import (
    EXIT_FAILED,
    EXIT_INTERRUPTED,
    EXIT_SUCCESS,
    Output,
    UsageError,
    change_lines,
    columns,
    short_digest,
)
from awere.experiment import named, operations


def network_choice(options: argparse.Namespace) -> runs.NetworkChoice:
    def pairs(items: list[str], option: str) -> dict[str, str]:
        found: dict[str, str] = {}
        for item in items:
            key, equals, value = item.rpartition("=")
            if not equals or not key:
                raise Refused(
                    Refusal(
                        "option_invalid",
                        f"{option} {item}",
                        "the value is not ROUTE=VALUE",
                        f"give {option} ROUTE=VALUE, for example {option} api.test=live",
                        RefusalClass.ENGINEERING,
                    )
                )
            if key in found:
                raise UsageError(
                    f"{option} selects {key!r} more than once. Select each route once."
                )
            found[key] = value
        return found

    return runs.NetworkChoice(
        pairs(options.source, "--source"),
        getattr(options, "acknowledge_effects", False),
    )


def _selector(argument: str | Path) -> named.Name | Path:
    return named.Name(argument) if isinstance(argument, str) else argument


def _plan_messages(notices: Sequence[Notice]) -> list[str]:
    """Group notices at their first occurrence, retaining each subject."""
    prefixes = {
        "declared_duration_real_time": ("instance", "has", "have"),
        "snapshot_unavailable": ("instance", "declares", "declare"),
        "port_unconnected": ("port", "has", "have"),
    }
    groups: dict[tuple[str, str], list[str]] = {}
    for notice in notices:
        message = notice.message
        if notice.code in prefixes and len(notice.subjects) == 1:
            noun, verb, _ = prefixes[notice.code]
            message = message.removeprefix(f"{noun} {notice.subjects[0]} {verb} ")
        groups.setdefault((notice.code, message), []).extend(notice.subjects)

    lines = []
    for (code, message), subjects in groups.items():
        names = ", ".join(dict.fromkeys(subjects))
        if code in prefixes and subjects:
            noun, verb, plural = prefixes[code]
            if len(set(subjects)) > 1:
                noun += "s"
                verb = plural
            message = f"{noun} {names} {verb} {message}"
        elif code == "known_bad_warn" and subjects:
            message += f" ({names})"
        lines.append(message)
    return lines


def _show_plan(
    report: operations.StartPlan,
    options: argparse.Namespace,
    out: Output,
) -> int:
    lock = report.lock
    _show_keys(
        out,
        lock,
        options.command,
        report.local.options.network_choice,
        acknowledge=False,
    )
    lock_digest = lock.digest
    checkpoint = report.checkpoint
    notices = report.local.planned.notices
    references = () if report.spec is None else report.spec.references
    unchecked = report.local.not_checked()
    if out.json:
        source = {"run_id": options.run} if hasattr(options, "run") else {}
        if checkpoint is not None:
            name, digest = checkpoint
            source.update(checkpoint=name, checkpoint_digest=digest)
        engineering = report.engineering
        settings = engineering.document(lock.timebase)
        if report.spec is not None and report.spec.engineering.delta_min is not None:
            settings["delta_min"] = report.spec.engineering.delta_min
        body: dict[str, object] = {
            "operation": options.command,
            "source": source,
            "changes": report.changes,
            "not_checked": list(unchecked),
            "lock": lock.to_document(),
            "lock_digest": lock_digest,
            "seed": lock.same_instant_order.seed,
            "instances": {
                name: {
                    "component": instance.component.package_digest,
                    "category": instance.category,
                }
                for name, instance in sorted(lock.instances.items())
            },
            "connections": len(lock.connections),
            "engineering": settings,
            "notices": [n.to_document() for n in notices],
            "network": network_document(report),
            "references": [item.document() for item in references],
        }
        out.document("plan", body, None)
        return EXIT_SUCCESS
    lines = []
    if hasattr(options, "run"):
        lines.append(f"source run: {options.run}")
    if checkpoint is not None:
        name, digest = checkpoint
        lines.append(f"checkpoint: {name} ({out.stdout.dim(short_digest(digest))})")
    if report.base_lock is not None:
        configs = {name: use.config for name, use in report.base_lock.instances.items()}
        lines.extend(
            change_lines(
                report.changes,
                configs,
                colour=out.stdout,
                previous=report.base_lock,
                previous_hold_timeout=operations.HOLD_TIMEOUT,
            )
            or ["nothing changes"]
        )
    if options.command in ("run", "rerun"):
        lines.append(
            f"planned: {len(lock.instances)} instances, {len(lock.connections)} connections"
        )
    lines.append(f"lock: {out.stdout.dim(short_digest(lock_digest))}")
    if options.command in ("run", "rerun"):
        lines.append(f"seed: {lock.same_instant_order.seed}")
    lines += [
        f"{out.stdout.status('note:')} {message}" for message in _plan_messages(notices)
    ]
    rows = []
    for item in references:
        key = item.pointer.removeprefix("/components/")
        if (
            isinstance(item.reference, str)
            and item.resolved == f"{key}@{item.reference}"
        ):
            continue
        rows.append((key, item.resolved))
    if rows:
        lines.extend(
            columns([("Input", "Resolved to"), *rows], out.stdout, header=True)
        )
    lines += network_lines(report)
    if unchecked:
        lines.append("not checked: " + "; ".join(unchecked))
    out.document("plan", {}, "\n".join(lines))
    return EXIT_SUCCESS


class _NetworkListing(Protocol):
    @property
    def lock(self) -> runs.Lock | None: ...

    @property
    def network(self) -> tuple[operations.DeclaredName, ...]: ...


def network_document(planned: _NetworkListing) -> list[dict[str, object]]:
    """The list of `network_lines` for the `awere.cli.plan` document; an absent route
    or grant is left out (the document has no null members)."""
    return [
        {
            "use": item.use,
            "name": item.name,
            "optional": item.optional,
            **(
                {}
                if item.route is None
                else {"route": item.route, "target": item.target}
            ),
            "needs": [
                {
                    "need": need.need,
                    **({} if identity is None else {"identity": identity}),
                    "position": dict(need.position),
                    "placeholder": dict(need.placeholder),
                }
                for need, identity in item.needs
            ],
        }
        for item in planned.network
    ]


def network_lines(planned: _NetworkListing) -> list[str]:
    """What each instance and group declares on the network (S9 9.6.2): a line per
    name with its route and target, and a line per need with its grant, position and
    the place of its placeholder."""
    lines = []
    for item in planned.network:
        optional = " (optional)" if item.optional else ""
        if item.route is None:
            bound = "no route"
        else:
            bound = f"route {item.route} to {_target_text(item.target)}"
            if planned.lock is not None:
                routes = planned.lock.network.get("routes", {})
                if isinstance(routes, Mapping):
                    route = routes.get(item.route, {})
                    pin = route.get("pin") if isinstance(route, Mapping) else None
                    if isinstance(pin, Mapping):
                        bound += f" (pin {pin['address']}:{pin['port']})"
        lines.append(f"network {item.use}: {item.name}{optional}, {bound}")
        for need, identity in item.needs:
            ((kind, place),) = need.placeholder.items()
            lines.append(
                f"network {item.use}: {item.name} need {need.need}:"
                f" {'no grant' if identity is None else f'identity {identity}'},"
                f" position {_position_text(need.position)}, placeholder in {kind} {place}"
            )
    return lines


def _target_text(target: object) -> str:
    if isinstance(target, dict) and len(target) == 1:
        ((kind, value),) = target.items()
        return f"{kind} {value}"
    return str(target)


def _position_text(position: Mapping[str, object]) -> str:
    if "header" in position:
        prefix = position.get("prefix")
        return f"header {position['header']}" + (f" after {prefix!r}" if prefix else "")
    ((kind, value),) = position.items()
    return f"{kind} {value}"


def _check_commands(options: argparse.Namespace) -> list[str] | None:
    return None if options.commands is None else read_commands(options.commands)


def _drive(
    starter: Callable[[], Awaitable[runs.Run]], options: argparse.Namespace, out: Output
) -> int:
    commands = _check_commands(options)
    try:
        result = asyncio.run(
            foreground(
                starter,
                commands,
                out,
                operation=options.command,
                experiment=options.experiment,
            )
        )
    except Refused as error:
        warning = getattr(options, "launch_warning", None)
        if warning is not None and error.refusal.code == "credential_unavailable":
            warning()
        raise
    except KeyboardInterrupt:
        out.error(out.stderr.failure("interrupted: the attempt was stopped"))
        return EXIT_INTERRUPTED
    return EXIT_SUCCESS if result.state == "succeeded" else EXIT_FAILED


def _run(options: argparse.Namespace, out: Output) -> int:
    if options.in_memory_input and not isinstance(options.spec, Path):
        raise UsageError("--in-memory-input requires a run-spec file")
    experiment = experiment_of(options)
    source_key = key_value(options.key, "--key")
    if options.plan:
        _check_commands(options)
        report = operations.plan_run(
            experiment,
            _selector(options.spec),
            name=options.name,
            seed=options.seed,
            save=options.save,
            in_memory_input=options.in_memory_input,
            source_key=source_key,
            options=_attempt_options(options, out),
        )
        return _show_plan(report, options, out)
    return _drive(
        lambda: operations.start(
            experiment,
            _selector(options.spec),
            name=options.name,
            seed=options.seed,
            save=options.save,
            notify=out.notice,
            in_memory_input=options.in_memory_input,
            source_key=source_key,
            options=_attempt_options(options, out),
        ),
        options,
        out,
    )


def _sandbox(options: argparse.Namespace) -> runs.SandboxRequest:
    return runs.SandboxRequest(
        options.backend,
        options.allow_environment_mismatch,
        tuple(options.accept_probe_failure),
    )


def _show_keys(
    out: Output,
    lock: runs.Lock,
    operation: str,
    choice: runs.NetworkChoice | None,
    *,
    acknowledge: bool = True,
) -> None:
    # Live callers can use a private pipe to acknowledge the destinations.
    channel = (
        os.environ.pop("_AWERE_LAUNCH_NOTICE_FD", None)
        if out.json and acknowledge
        else None
    )
    ack = int(channel) if channel is not None else None
    try:
        for identifier, host in runs.credential_destinations(lock, operation, choice):
            message = f"key {identifier} → {host}"
            if out.json:
                out.notice(Notice("credential_destination", message))
                if ack is not None and os.read(ack, 1) != b"+":
                    raise UsageError(
                        "caller did not acknowledge the credential destination"
                    )
            else:
                out.error(message)
    finally:
        if ack is not None:
            os.close(ack)


def _attempt_options(options: argparse.Namespace, out: Output) -> runs.AttemptOptions:
    choice = None if options.command == "run" else network_choice(options)

    def check_launch(lock: runs.Lock) -> None:
        options.launch_warning = lambda: _show_keys(out, lock, options.command, choice)

    def before_launch(lock: runs.Lock) -> None:
        options.launch_warning = None
        _show_keys(out, lock, options.command, choice)

    return runs.AttemptOptions(
        credentials=credentials(options.credential),
        check_launch=check_launch,
        before_launch=before_launch,
        sandbox=_sandbox(options),
        views=options.views,
        network_choice=choice,
        allow_no_sandbox=options.allow_no_sandbox,
        allow_path=tuple(options.allow_path),
    )


def _rerun(options: argparse.Namespace, out: Output) -> int:
    experiment = experiment_of(options)
    key = key_value(options.key)
    if options.plan:
        _check_commands(options)
        report = operations.plan_again(
            experiment,
            options.run,
            name=options.name,
            key=key,
            options=_attempt_options(options, out),
        )
        return _show_plan(report, options, out)
    return _drive(
        lambda: operations.again(
            experiment,
            options.run,
            name=options.name,
            key=key,
            options=_attempt_options(options, out),
        ),
        options,
        out,
    )


def _change_input(options: argparse.Namespace) -> Path | named.Name | None:
    argument = options.changes
    if options.in_memory_input and not isinstance(argument, Path):
        raise UsageError("--in-memory-input requires a change-set file with -c")
    return None if argument is None else _selector(argument)


def _restore(options: argparse.Namespace, out: Output) -> int:
    change_input = _change_input(options)
    experiment = experiment_of(options)
    if options.plan:
        _check_commands(options)
        report = operations.plan_restore(
            experiment,
            options.run,
            checkpoint=options.checkpoint,
            change_input=change_input,
            in_memory_input=options.in_memory_input,
            options=_attempt_options(options, out),
        )
        return _show_plan(report, options, out)
    return _drive(
        lambda: operations.restore(
            experiment,
            options.run,
            checkpoint=options.checkpoint,
            change_input=change_input,
            in_memory_input=options.in_memory_input,
            options=_attempt_options(options, out),
        ),
        options,
        out,
    )


def _derive(options: argparse.Namespace, out: Output) -> int:
    change_input = _change_input(options)
    experiment = experiment_of(options)
    key = key_value(options.key)
    if options.plan:
        _check_commands(options)
        report = operations.plan_derive(
            experiment,
            options.run,
            checkpoint=options.checkpoint,
            name=options.name,
            key=key,
            change_input=change_input,
            in_memory_input=options.in_memory_input,
            options=_attempt_options(options, out),
        )
        return _show_plan(report, options, out)
    return _drive(
        lambda: operations.derive(
            experiment,
            options.run,
            checkpoint=options.checkpoint,
            change_input=change_input,
            in_memory_input=options.in_memory_input,
            name=options.name,
            key=key,
            options=_attempt_options(options, out),
        ),
        options,
        out,
    )
