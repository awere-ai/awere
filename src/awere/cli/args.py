"""What several handlers share: the run selector, and the keys, credentials and
experiment from the command line and the environment (S11 11.2, 11.3)."""

from __future__ import annotations

import argparse
import os
import re
from collections.abc import Callable, Iterator, Mapping, Sequence
from pathlib import Path

from awere.base.refusal import Notice, Refusal, RefusalClass, Refused
from awere.base.refusing import refuse
from awere.cli.output import UsageError
from awere.cli.parser import run_id_argument
from awere.experiment.directory import Experiment, Place
from awere.experiment.history import resolve_run as select_run


def experiment_from(path: Path | None) -> Experiment:
    """Use the explicit project or discover the nearest marker above cwd."""
    experiment = experiment_if_any(path)
    if experiment is not None:
        return experiment
    refuse(
        "experiment_not_found",
        "finding the experiment directory",
        "no experiment marker in the current directory or its parents",
        "use `-e DIR` or run inside an experiment directory",
    )


def experiment_if_any(path: Path | None) -> Experiment | None:
    """Use the explicit project, or discover a project if there is one."""
    return Experiment(path) if path is not None else Experiment.discover(Path.cwd())


def resolve_run(
    experiment: Experiment,
    selector: str,
    notify: Callable[[Notice], None] | None = None,
    *,
    place: Place | None = None,
) -> str:
    """Resolve a command-line run selector."""
    try:
        run_id_argument(selector)
    except argparse.ArgumentTypeError as error:
        raise UsageError(str(error)) from None
    return select_run(experiment, selector, notify, place=place)


CREDENTIAL_ID = r"[a-z][a-z0-9-]*"
NEED_NAME = r"[A-Za-z][A-Za-z0-9_-]*"
"""Credential needs follow the Name rule (S6A A.2). See S2 2.13 for scenario bindings."""


def binding(
    value: str, option: str, form: str = "ID=ENV", slot: str = CREDENTIAL_ID
) -> tuple[str, str]:
    """The identifier and environment variable of a local binding."""
    name, separator, variable = value.partition("=")
    if (
        not separator
        or not name
        or re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", variable) is None
        or (option == "--credential" and re.fullmatch(slot, name) is None)
    ):
        raise UsageError(
            f"{option} must be {form if option == '--credential' else 'ENV'}"
        )
    return name, variable


def from_environment(
    variable: str, stopped: str, code: str, option: str, form: str
) -> str:
    value = os.environ.get(variable)
    if value is None:
        raise Refused(
            Refusal(
                code,
                stopped,
                f"the environment variable named by {option} is not set",
                f"use {option} {form} with the name of a set environment variable",
                RefusalClass.ENGINEERING,
            )
        )
    return value


def credential_bindings(values: Sequence[str], *, need: bool = False) -> dict[str, str]:
    """Validate override ids (need names for `component check`) and variable names
    without accessing values."""
    form, slot, what = (
        ("NEED=ENV", NEED_NAME, "need") if need else ("ID=ENV", CREDENTIAL_ID, "id")
    )
    variables: dict[str, str] = {}
    for value in values:
        name, variable = binding(value, "--credential", form, slot)
        if name in variables:
            raise UsageError(
                f"--credential must be {form}, with each {what} bound once"
            )
        variables[name] = variable
    return variables


class _CredentialBindings(Mapping[str, str]):
    """Keep environment names private and resolve only after grant validation."""

    def __init__(self, variables: dict[str, str], form: str = "ID=ENV") -> None:
        self._variables = variables
        self._form = form

    def __iter__(self) -> Iterator[str]:
        return iter(self._variables)

    def __len__(self) -> int:
        return len(self._variables)

    def __getitem__(self, identifier: str) -> str:
        return from_environment(
            self._variables[identifier],
            "binding a credential override",
            "credential_unavailable",
            "--credential",
            f"{identifier}=ENV" if self._form == "ID=ENV" else self._form,
        )


def credentials(
    values: Sequence[str], *, need: bool = False
) -> Mapping[str, str] | None:
    """Resolve overrides after the lock has checked their ids (or the suite their
    needs), before hosts start."""
    variables = credential_bindings(values, need=need)
    form = "NEED=ENV" if need else "ID=ENV"
    return _CredentialBindings(variables, form) if variables else None


def key_value(value: str | None, option: str = "--key") -> str | None:
    """Read the key from the named environment variable."""
    if value is None:
        return None
    if re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise UsageError(
            f"{option} must be ENV: pass an environment variable name, not the key"
        )
    if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", value) is None:
        raise UsageError(f"{option} must be ENV")
    variable = value
    return from_environment(
        variable,
        "reading the export key",
        "key_unavailable",
        option,
        "ENV",
    )


def experiment_of(options: argparse.Namespace) -> Experiment:
    """The experiment of the parsed options."""
    return experiment_from(options.experiment)
